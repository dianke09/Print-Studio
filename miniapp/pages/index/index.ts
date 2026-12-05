import { Companion, confirm, forgetCompanion, getCompanion, normalizeAddress, readPairCode, saveCompanion, validateCode } from '../../services/connection'
import { Asset, Capability, ConversionTask, HubIdentity, PairClaim, PairSession, PrintJob, PrintPreview, Printer, PrinterInventory, PrintSpec, VerifiedSpec } from '../../services/contracts'
import { ChosenFile, fromNetworkFailure, HubError, LocalTransport, messageFrom } from '../../services/transport'
import { fileAccessFailure, WeChatFileError } from '../../services/file-access'
import { importedImage, maxAlbumFiles, maxImportedFiles, validatePickedFile } from '../../services/file-selection'
import { batchImportEvent, BatchSelectionItem } from '../../services/library'
import { privacyPromptActions, privacyPromptData, releasePrivacyPrompt } from '../../services/privacy'

interface PairAttempt extends PairSession {
  baseUrl: string
  hubId: string
  expires: number
}

interface SavedPrint {
  preview: PrintPreview
  sensitive: boolean
  printerId: string
  mediaConfirmation: boolean
  summary: string
  key?: string
  jobId?: string
}

interface ConvertedPdf {
  assetId: string
  mime: 'application/pdf'
  pageCount: number
  warning: string
}

interface PendingConversion {
  taskId: string
  headers?: Record<string, string>
  revision: number
  polling: boolean
}

interface ImportedFile {
  id: number
  file: ChosenFile
  sensitive: boolean
  passwordRequired: boolean
  error?: string
  asset?: Asset
  convertedPdf?: ConvertedPdf
}

interface ImportRow {
  id: number
  name: string
  size: string
  state: string
}

type Duplex = VerifiedSpec['duplex']
type CapabilityState = 'none' | 'loading' | 'verified' | 'unverified' | 'error'

const duplexChoices = [
  { value: 'simplex', label: '单面' },
  { value: 'long', label: '双面 · 长边' },
  { value: 'short', label: '双面 · 短边' },
] as const

const defaultSpec: VerifiedSpec = {
  paper: 'iso_a4_210x297mm',
  mediaType: 'plain',
  tray: 'auto',
  colorMode: 'auto',
  duplex: 'simplex',
  orientation: 'auto',
  scale: 'fit',
  quality: 'normal',
  borderless: false,
}

const fileImportBuild = '文件导入 3'
const environmentLabels = { develop: '开发版', trial: '体验版', release: '正式版' }

const jobStates: Record<string, string> = {
  prepared: '预览已生成',
  queued: '等待提交',
  dispatching: '正在提交',
  submitted: '系统队列已接收',
  printing: '设备报告正在打印',
  completed: '队列已完成（出纸未验证）',
  cancelled: '打印取消已确认',
  cancelrequested: '正在请求取消',
  failed: '打印失败',
  unknown: '结果待确认，请检查 Mac 队列和已出纸张',
  needsattention: '需要检查打印机或 Mac 队列',
}

const printerStates: Record<string, string> = {
  available: '队列可用',
  idle: '队列空闲',
  online: '在线',
  offline: '脱机',
  printing: '设备报告正在打印',
  processing: '队列正在处理',
  paused: '已暂停',
  stopped: '已停止',
  sleeping: '休眠',
  unknown: '状态未知',
}

function printerStatus(printer: Printer): string {
  if (printer.queueStatus === 'stopped' || printer.queueStatus === 'paused') return '队列已暂停'
  if (printer.status === 'offline') return '打印机脱机'
  if (printer.acceptingJobs === false) return '队列不接收任务'
  return printerStates[normalizedState(printer.queueStatus ?? printer.status)] ?? '队列状态未知'
}

function printerInventoryMessage(inventory: PrinterInventory): string {
  switch (inventory.discovery?.state) {
    case 'error':
      return '轻印 Hub 读取 Mac 打印队列失败。请在 Mac 终端运行轻印诊断后重试。'
    case 'unavailable':
      return '当前 Hub 无法使用 macOS 打印队列。请核对轻印连接的是装有打印机的 Mac。'
    case 'empty':
      return 'Mac 暂未返回打印队列。如果系统已经能打印，请查看连接诊断。'
    default:
      return inventory.printers.length ? '' : 'Hub 暂未返回队列。如果 Mac 已经能打印，请升级 Mac 上的轻印 Hub 后刷新。'
  }
}

let companion: Companion | undefined
let session: PairAttempt | undefined
let pairEpoch = 0
let pairPollBusy = false
let pairTimer: ReturnType<typeof setTimeout> | undefined
let jobTimer: ReturnType<typeof setTimeout> | undefined
let conversionTimer: ReturnType<typeof setTimeout> | undefined
let pendingConversion: PendingConversion | undefined
let conversionEpoch = 0
let uploadTask: WechatMiniprogram.UploadTask | undefined
let visible = false
let imports: ImportedFile[] = []
let importId = 0
let importEpoch = 0
let uploadSession: { cancelled: boolean } | undefined
let printerList: Printer[] = []
let combinations: Capability['verifiedCombinations'] = []
let connectedCapVersion = ''
let savedPrint: SavedPrint | undefined

function clearImports(): void {
  importEpoch++
  imports = []
  uploadSession = undefined
  uploadTask?.abort()
  uploadTask = undefined
}

function printableImport(entry: ImportedFile): BatchSelectionItem | undefined {
  const asset = entry.convertedPdf ?? entry.asset
  return asset && asset.pageCount && asset.pageCount > 0
    ? { assetId: asset.assetId, name: entry.asset?.name ?? entry.file.name }
    : undefined
}

function clearPairTimer(): void {
  if (pairTimer !== undefined) clearTimeout(pairTimer)
  pairTimer = undefined
}

function clearJobTimer(): void {
  if (jobTimer !== undefined) clearTimeout(jobTimer)
  jobTimer = undefined
}

function clearConversionTimer(): void {
  if (conversionTimer !== undefined) clearTimeout(conversionTimer)
  conversionTimer = undefined
}

function clearConversion(): void {
  conversionEpoch++
  pendingConversion = undefined
  clearConversionTimer()
}

function requireTransport(): LocalTransport {
  if (!companion) throw new HubError('UNAUTHORIZED', '请先与 Mac 上的轻印 Hub 配对。')
  return new LocalTransport(companion.baseUrl, companion)
}

function draftKey(device: Companion): string {
  return `print-studio.print-draft.v1.${device.hubId}`
}

function saveDraft(value: SavedPrint): void {
  if (companion) wx.setStorageSync(draftKey(companion), value)
  savedPrint = value
}

function uuid(): Promise<string> {
  return new Promise((resolve, reject) => {
    wx.getRandomValues({
      length: 16,
      success: ({ randomValues }) => {
        const bytes = new Uint8Array(randomValues)
        bytes[6] = (bytes[6] & 0x0f) | 0x40
        bytes[8] = (bytes[8] & 0x3f) | 0x80
        const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('')
        resolve(`${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`)
      },
      fail: () => reject(new Error('无法生成本次打印的确认编号。请检查微信基础库。')),
    })
  })
}

function choiceLabel(spec: VerifiedSpec, includeDuplex = true): string {
  const sides = { simplex: '单面', long: '长边双面', short: '短边双面' }
  const colors: Record<string, string> = { auto: '自动', mono: '黑白', color: '彩色' }
  return [
    spec.paper.replace(/^iso_a4_210x297mm$/, 'A4'),
    spec.mediaType === 'plain' ? '普通纸' : spec.mediaType,
    spec.tray === 'auto' ? '自动进纸' : spec.tray,
    colors[spec.colorMode] ?? spec.colorMode,
    ...(includeDuplex ? [sides[spec.duplex]] : []),
    spec.orientation === 'landscape' ? '横向' : spec.orientation === 'portrait' ? '纵向' : '自动方向',
    spec.scale === 'actual' ? '实际尺寸' : '适合纸张',
    spec.quality === 'normal' ? '标准质量' : spec.quality,
    spec.borderless ? '无边距' : '有边距',
  ].join(' / ')
}

function matchingCombination(left: VerifiedSpec, right: VerifiedSpec): boolean {
  return (Object.keys(defaultSpec) as (keyof VerifiedSpec)[]).every((field) => left[field] === right[field])
}

function normalizedState(state: string): string {
  return state.toLowerCase().replace(/[^a-z]/g, '')
}

function readableSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function formatWarnings(warnings: PrintPreview['warnings']): string {
  const descriptions: Record<string, string> = {
    CONTENT_CLIPPED_TO_PRINTABLE_AREA: '超出可打印区域的内容将被裁切。',
    BORDERLESS_DRIVER_EXPANSION: '无边距打印时驱动可能放大图像并裁切边缘。',
    DUPLEX_COPY_SEPARATOR: '逐份双面打印时，份与份之间已补入空白面。',
    PDF_SIGNATURE_MAY_CHANGE: '派生 PDF 可能导致原电子签名失效。',
    FONT_MISSING: 'Mac 缺少部分字体。请核对转换后的排版。',
    TXT_CJK_FONT_SUBSTITUTION: '转换时使用了替代中文字体，请核对 PDF 排版。',
  }
  return warnings.map((warning) => typeof warning === 'string'
    ? (descriptions[warning] ?? warning)
    : (warning.message ?? descriptions[warning.code] ?? warning.code)).join(' ')
}

Page({
  data: {
    ...privacyPromptData,
    connectionStatus: 'unpaired',
    connectionText: '未配对',
    connectionMessage: '',
    hubId: '',
    hubVersion: '',
    connectedAddress: '',
    address: '',
    code: '',
    showManual: false,
    showDiagnostics: false,
    deviceInfo: '',
    networkLabel: '',
    fileImportBuild,
    privacyStatus: '',
    isHttp: false,
    pairingBusy: false,
    showPermissionSettings: false,
    fileName: '',
    fileSize: '',
    importRows: [] as ImportRow[],
    activeImportId: 0,
    pendingImportCount: 0,
    printableImportCount: 0,
    uploadingBatch: false,
    sensitive: false,
    passwordRequired: false,
    password: '',
    asset: null as Asset | null,
    convertedPdf: null as ConvertedPdf | null,
    assetSensitive: false,
    transferMessage: '',
    transferBusy: false,
    selectingFile: false,
    uploading: false,
    uploadProgress: 0,
    conversionCanCancel: false,
    conversionCancelling: false,
    previewPath: '',
    assetPage: 1,
    printers: [] as { id: string; name: string; queueName: string; status: string; verified: boolean; default: boolean }[],
    printerOptions: ['PDF 导出'],
    printerIndex: 0,
    printerLoading: false,
    printerMessage: '',
    printerDiagnostic: '',
    capabilityState: 'none' as CapabilityState,
    setupPrintCommand: '',
    duplex: '' as Duplex | '',
    duplexOptions: [] as (typeof duplexChoices)[number][],
    comboOptions: [] as string[],
    comboIndex: 0,
    printBusy: false,
    ready: null as PrintPreview | null,
    readyImage: '',
    readyPage: 1,
    readyForPrinter: false,
    printWarning: '',
    printSummary: '',
    printMessage: '',
    copies: '1',
    pageRange: 'all',
    pageOrders: ['正序', '逆序'],
    pageOrderIndex: 0,
    nUpOptions: ['每面 1 页', '每面 2 页', '每面 4 页'],
    nUpIndex: 0,
    job: null as PrintJob | null,
    jobLabel: '',
    canCancel: false,
    retrySubmission: false,
    hasPrinter: false,
  },

  ...privacyPromptActions,

  onLoad() {
    try {
      companion = getCompanion()
      const device = wx.getDeviceInfo()
      const app = wx.getAppBaseInfo()
      this.setData({ deviceInfo: `${device.system} · 微信 ${app.version} · 基础库 ${app.SDKVersion}` })
    } catch {
      companion = undefined
      this.setData({ connectionMessage: '无法读取连接设置。请重新配对。' })
    }
  },

  onShow() {
    visible = true
    if (session) void this.pollPair()
    else if (companion) void this.refreshConnection()
    if (pendingConversion) void this.refreshConversion()
  },

  onHide() {
    visible = false
    clearPairTimer()
    clearJobTimer()
    clearConversionTimer()
  },

  onUnload() {
    releasePrivacyPrompt(this)
    visible = false
    pairEpoch++
    session = undefined
    clearPairTimer()
    clearJobTimer()
    clearConversion()
    clearImports()
  },

  editAddress(event: WechatMiniprogram.Input) {
    this.setData({ address: event.detail.value })
  },

  editCode(event: WechatMiniprogram.Input) {
    this.setData({ code: event.detail.value })
  },

  toggleManual() {
    this.setData({ showManual: !this.data.showManual, connectionMessage: '' })
  },

  toggleDiagnostics() {
    const showDiagnostics = !this.data.showDiagnostics
    this.setData({ showDiagnostics })
    if (showDiagnostics) {
      if (typeof wx.getAccountInfoSync === 'function') {
        const environment = environmentLabels[wx.getAccountInfoSync().miniProgram.envVersion]
        if (environment) this.setData({ fileImportBuild: `${fileImportBuild} · ${environment}` })
      }
      if (typeof wx.getPrivacySetting === 'function') {
        this.setData({ privacyStatus: '' })
        wx.getPrivacySetting({
          success: ({ needAuthorization }) => this.setData({ privacyStatus: needAuthorization ? '微信等待本小程序隐私授权' : '微信当前未要求本小程序隐私授权' }),
          fail: () => this.setData({ privacyStatus: '微信暂未返回隐私授权状态' }),
        })
      }
      wx.getNetworkType({
        success: ({ networkType }) => this.setData({ networkLabel: networkType }),
        fail: () => this.setData({ networkLabel: '未知' }),
      })
    }
  },

  openSystemPermissions() {
    wx.openAppAuthorizeSetting({
      fail: () => this.setData({ connectionMessage: '可在手机系统设置中找到微信，检查局域网、照片和相机权限。' }),
    })
  },

  openWechatPermissions() {
    wx.openSetting({})
  },

  openPrivacy() {
    wx.openPrivacyContract({
      fail: () => this.setData({ connectionMessage: '体验版隐私指引需要在小程序后台配置。' }),
    })
  },

  scanPair() {
    if (this.data.pairingBusy || this.data.transferBusy || this.data.printBusy) return
    wx.scanCode({
      onlyFromCamera: true,
      scanType: ['qrCode'],
      success: ({ result }) => {
        try {
          const qr = readPairCode(result)
          this.setData({ address: qr.baseUrl, code: '' })
          void this.startPair(qr.baseUrl, qr.code, qr.hubId)
        } catch (error) {
          const message = error instanceof SyntaxError ? '请扫描 Mac 上的轻印配对二维码。' : messageFrom(error)
          this.setData({ connectionMessage: message })
        }
      },
      fail: (error) => {
        const failure = fromNetworkFailure(error)
        if (failure.code !== 'CANCELLED') {
          this.setData({ connectionMessage: '无法扫码。请检查微信相机权限，或使用手动配对。' })
        }
      },
    })
  },

  manualPair() {
    try {
      void this.startPair(normalizeAddress(this.data.address), validateCode(this.data.code))
    } catch (error) {
      this.setData({ connectionMessage: messageFrom(error) })
    }
  },

  async startPair(baseUrl: string, code: string, knownHubId?: string) {
    if (this.data.pairingBusy || this.data.transferBusy || this.data.printBusy) return
    const attempt = ++pairEpoch
    const isHttp = baseUrl.startsWith('http://')
    this.setData({ pairingBusy: true, connectionMessage: '' })
    if (isHttp && !await confirm(
      '使用可信局域网 HTTP',
      '同一网络上的设备可能读取或篡改传输中的文件和配对凭证。请确认这是你信任的家庭网络，并且你已在 Mac 上开启 HTTP 模式。',
      '同意连接',
    )) {
      if (attempt === pairEpoch) this.finishPair('已取消 HTTP 配对。')
      return
    }

    try {
      const transport = new LocalTransport(baseUrl)
      const hub = await transport.request<HubIdentity>('/health')
      if (attempt !== pairEpoch) return
      if (hub.transport !== (isHttp ? 'http' : 'https') || !/^[a-z\d-]{6,80}$/i.test(hub.hubId)
        || (knownHubId && hub.hubId !== knownHubId)) {
        throw new Error('Hub 身份或连接方式不匹配。请核对 Mac 上的地址或重新扫码。')
      }
      const platform = wx.getDeviceInfo().platform
      const deviceName = platform === 'ios' ? 'iPhone 微信' : platform === 'android' ? 'Android 微信' : '微信小程序'
      const pairing = await transport.request<PairSession>('/pair', { code, deviceName })
      if (attempt !== pairEpoch) return
      const expiresAt = Date.parse(pairing.expiresAt)
      session = {
        ...pairing,
        baseUrl,
        hubId: hub.hubId,
        expires: Number.isFinite(expiresAt) ? expiresAt : Date.now() + 120000,
      }
      this.setData({
        code: '',
        connectionText: '等待 Mac 确认',
        connectionMessage: '请在 Mac 上批准当前设备。批准后此页面会自动完成配对。',
      })
      if (visible) void this.pollPair()
    } catch (error) {
      if (attempt === pairEpoch) this.finishPair(messageFrom(error))
    }
  },

  async pollPair() {
    const current = session
    if (!current || !visible || pairPollBusy) return
    if (Date.now() >= current.expires) {
      this.finishPair('配对时间已到。请在 Mac 上生成新配对码。')
      return
    }
    pairPollBusy = true
    try {
      const transport = new LocalTransport(current.baseUrl)
      const result = await transport.request<PairClaim>(`/pair/${encodeURIComponent(current.sessionId)}/claim`, {
        pollToken: current.pollToken,
      })
      if (session !== current) return
      if (result.state === 'pending') return
      if (result.state === 'rejected') {
        this.finishPair('Mac 拒绝了配对。请核对设备后重新开始。')
        return
      }
      if (result.hubId !== current.hubId || !result.token) {
        throw new Error('配对令牌未成功领取。请重新配对。')
      }
      const device: Companion = {
        baseUrl: current.baseUrl,
        hubId: current.hubId,
        token: result.token,
        httpAccepted: current.baseUrl.startsWith('http://'),
      }
      wx.removeStorageSync(draftKey(device))
      saveCompanion(device)
      companion = device
      this.resetImports()
      printerList = []
      clearConversion()
      this.resetPrint()
      this.finishPair('')
      this.setData({
        showManual: false,
        connectionStatus: 'unpaired',
        asset: null,
        convertedPdf: null,
        previewPath: '',
        fileName: '',
        fileSize: '',
        password: '',
        passwordRequired: false,
        transferMessage: '',
        printerIndex: 0,
        printers: [],
        printerOptions: ['PDF 导出'],
        hasPrinter: false,
        printerLoading: false,
        printerMessage: '',
        printerDiagnostic: '',
        capabilityState: 'none',
        setupPrintCommand: '',
        duplex: '',
        duplexOptions: [],
        comboIndex: 0,
        comboOptions: [],
      })
      await this.refreshConnection()
    } catch (error) {
      if (session !== current) return
      if (error instanceof HubError && ['HUB_OFFLINE', 'NETWORK_TIMEOUT'].includes(error.code)) {
        this.setData({ connectionMessage: '暂时无法联系 Mac。正在等待网络恢复。' })
      } else {
        this.finishPair(messageFrom(error))
      }
    } finally {
      pairPollBusy = false
      if (session && visible) {
        clearPairTimer()
        pairTimer = setTimeout(() => void this.pollPair(), 1500)
      }
    }
  },

  cancelPair() {
    this.finishPair('已取消本次配对。')
  },

  finishPair(message: string) {
    pairEpoch++
    session = undefined
    clearPairTimer()
    const current = companion
    this.setData({
      pairingBusy: false,
      connectionMessage: message,
      connectionText: current ? '待刷新' : '未配对',
    })
  },

  async refreshConnection() {
    const device = companion
    if (!device || this.data.pairingBusy || this.data.connectionStatus === 'checking') return
    const isHttp = device.baseUrl.startsWith('http://')
    this.setData({
      connectionStatus: 'checking',
      connectionText: '正在连接',
      connectedAddress: device.baseUrl,
      hubId: device.hubId,
      isHttp,
      connectionMessage: '',
    })
    try {
      if (isHttp && !device.httpAccepted) throw new Error('请先明确授权使用可信局域网 HTTP。')
      const health = await new LocalTransport(device.baseUrl).request<HubIdentity>('/health')
      if (health.hubId !== device.hubId || health.transport !== (isHttp ? 'http' : 'https')) {
        throw new Error('Mac 地址上的 Hub 身份已变化。请检查地址或重新配对。')
      }
      if (companion !== device) return
      this.setData({
        connectionStatus: 'online',
        connectionText: '已连接',
        hubVersion: health.version,
      })
      await this.refreshPrinters()
      if (companion !== device) return
      if (!savedPrint) {
        savedPrint = wx.getStorageSync<SavedPrint | undefined>(draftKey(device)) || undefined
        if (savedPrint?.preview) {
          this.setData({
            ready: savedPrint.preview,
            readyForPrinter: !!savedPrint.printerId,
            printSummary: savedPrint.summary,
            printWarning: formatWarnings(savedPrint.preview.warnings),
            retrySubmission: !!savedPrint.key && !savedPrint.jobId,
          })
        }
      }
      if (savedPrint?.jobId) void this.refreshJob()
    } catch (error) {
      if (companion !== device) return
      if (error instanceof HubError && error.status === 401) {
        this.forgetDevice('设备授权已失效。请重新配对。')
      } else {
        this.setData({ connectionStatus: 'offline', connectionText: '连接不可用', connectionMessage: messageFrom(error) })
      }
    }
  },

  async refreshPrinters() {
    const device = companion
    if (!device || this.data.connectionStatus !== 'online' || this.data.pairingBusy
      || this.data.printerLoading || this.data.printBusy) return
    const selectedId = printerList[this.data.printerIndex - 1]?.id
    this.setData({ printerLoading: true, printerMessage: '', printerDiagnostic: '' })
    try {
      const inventory = await new LocalTransport(device.baseUrl, device).request<PrinterInventory>('/printers')
      if (companion !== device) return
      const { printers, discovery } = inventory
      printerList = printers
      const selectedIndex = selectedId ? printers.findIndex((printer) => printer.id === selectedId) + 1 : 0
      this.setData({
        hasPrinter: printers.length > 0,
        printers: printers.map((printer) => ({
          id: printer.id,
          name: printer.displayName,
          queueName: printer.queueName ?? '',
          status: printerStatus(printer),
          verified: !!printer.capVersion && printer.capVersion !== 'unverified',
          default: printer.default === true,
        })),
        printerOptions: ['PDF 导出', ...printers.map((printer) => printer.displayName)],
        printerMessage: printerInventoryMessage(inventory),
        printerDiagnostic: discovery?.code ?? '',
      })
      if (selectedIndex > 0) await this.loadCapabilities(selectedIndex, true)
      else if (selectedId) {
        await this.loadCapabilities(0)
        this.setData({ printMessage: '先前选择的打印队列已不可用，已切换为 PDF 导出。' })
      }
    } catch (error) {
      if (companion !== device) return
      if (error instanceof HubError && error.status === 401) {
        this.forgetDevice('设备授权已失效。请重新配对。')
        return
      }
      printerList = []
      await this.loadCapabilities(0)
      this.setData({
        hasPrinter: false,
        printers: [],
        printerOptions: ['PDF 导出'],
        printerMessage: '暂时无法读取 Mac 的打印队列，仍可上传文件和导出 PDF。请刷新打印机重试。',
        printerDiagnostic: error instanceof HubError ? error.code : '',
      })
    } finally {
      if (companion === device) this.setData({ printerLoading: false })
    }
  },

  async disconnect() {
    if (!companion || this.data.transferBusy || this.data.printBusy || this.data.pairingBusy
      || !await confirm('移除此手机的连接', '此手机需要重新配对才能连接。Mac 上的设备授权可在本地管理端撤销。', '移除连接')) return
    this.forgetDevice('已移除本机连接。')
  },

  forgetDevice(message: string) {
    const removed = companion
    if (removed) {
      forgetCompanion(removed.hubId)
      wx.removeStorageSync(draftKey(removed))
    }
    companion = undefined
    printerList = []
    this.resetImports()
    clearConversion()
    this.finishPair(message)
    this.resetPrint()
    this.setData({
      connectionStatus: 'unpaired',
      hubId: '',
      hubVersion: '',
      connectedAddress: '',
      isHttp: false,
      printers: [],
      printerOptions: ['PDF 导出'],
      printerIndex: 0,
      printerLoading: false,
      printerMessage: '',
      printerDiagnostic: '',
      capabilityState: 'none',
      setupPrintCommand: '',
      duplex: '',
      duplexOptions: [],
      comboOptions: [],
      comboIndex: 0,
      hasPrinter: false,
      asset: null,
      convertedPdf: null,
      transferBusy: false,
      conversionCanCancel: false,
      conversionCancelling: false,
      previewPath: '',
      fileName: '',
      fileSize: '',
      password: '',
      passwordRequired: false,
      transferMessage: '',
    })
  },

  selectChatFile() {
    if (this.data.selectingFile || this.data.transferBusy || this.data.printBusy
      || this.data.pairingBusy || this.data.connectionStatus !== 'online') return
    const count = this.importRoom()
    if (!count) return
    const epoch = importEpoch
    this.setData({ transferMessage: '', showPermissionSettings: false, selectingFile: true })
    wx.chooseMessageFile({
      type: 'all',
      count,
      success: ({ tempFiles }) => void this.acceptImports((tempFiles ?? []).slice(0, count).map(async (file, index) =>
        file.type === 'image'
          ? importedImage(file.path, file.size, file.name ?? '', imports.length + index)
          : { path: file.path, name: file.name, size: file.size },
      ), epoch, '微信未返回聊天文件，请重新选择。（CHAT-EMPTY）'),
      fail: (error) => {
        if (epoch !== importEpoch) return
        this.setData({ selectingFile: false })
        this.showFileAccessFailure(error, 'chat')
      },
    })
  },

  selectPhoto() {
    if (this.data.selectingFile || this.data.transferBusy || this.data.printBusy
      || this.data.pairingBusy || this.data.connectionStatus !== 'online') return
    const count = Math.min(this.importRoom(), maxAlbumFiles)
    if (!count) return
    const epoch = importEpoch
    this.setData({ transferMessage: '', showPermissionSettings: false, selectingFile: true })
    wx.chooseMedia({
      count,
      mediaType: ['image'],
      sourceType: ['album', 'camera'],
      sizeType: ['original'],
      success: ({ tempFiles }) => void this.acceptImports((tempFiles ?? []).slice(0, count).map((file, index) =>
        importedImage(file.tempFilePath, file.size, '', imports.length + index),
      ), epoch, '微信未返回照片文件，请重新选择。（MEDIA-EMPTY）'),
      fail: (error) => {
        if (epoch !== importEpoch) return
        this.setData({ selectingFile: false })
        this.showFileAccessFailure(error, 'media')
      },
    })
  },

  showFileAccessFailure(error: WeChatFileError, source: 'chat' | 'media' | 'save') {
    const failure = fileAccessFailure(error, source)
    if (failure) this.setData({ transferMessage: failure.message, showPermissionSettings: failure.permission })
  },

  importRoom() {
    const count = imports.some(({ asset }) => !asset) ? maxImportedFiles - imports.length : maxImportedFiles
    if (count <= 0) this.setData({ transferMessage: '本次已选满 10 项，请先移除文件或完成上传。' })
    return count
  },

  async acceptImports(files: Promise<ChosenFile>[], epoch: number, emptyMessage: string) {
    const results = await Promise.allSettled(files.map(async (pending) => {
      const file = await pending
      validatePickedFile(file)
      return file
    }))
    if (epoch !== importEpoch) return
    this.setData({ selectingFile: false })
    const retained = imports.some(({ asset }) => !asset) ? imports : []
    const seen = new Set(retained.map(({ file }) => file.path))
    const added: ImportedFile[] = []
    const failures: string[] = []
    for (const result of results) {
      if (result.status === 'rejected') {
        failures.push(messageFrom(result.reason))
        continue
      }
      const file = result.value
      if (seen.has(file.path) || retained.length + added.length >= maxImportedFiles) continue
      seen.add(file.path)
      added.push({ id: ++importId, file, sensitive: false, passwordRequired: false })
    }
    if (added.length > 0) {
      imports = [...retained, ...added]
      this.showImport(added[0])
      this.updateImportRows()
    }
    this.setData({
      transferMessage: failures.length
        ? ('有 ' + failures.length + ' 项无法添加。' + failures[0])
        : results.length === 0 ? emptyMessage : added.length ? '' : '这些文件已在列表中。',
    })
  },

  resetImports() {
    clearImports()
    this.showImport(undefined)
    this.updateImportRows()
    this.setData({ selectingFile: false, uploading: false, uploadingBatch: false })
  },

  showImport(entry?: ImportedFile) {
    const file = entry && !entry.asset ? entry.file : undefined
    this.setData({
      activeImportId: entry?.id ?? 0,
      fileName: file?.name ?? '',
      fileSize: file ? readableSize(file.size) : '',
      password: '',
      passwordRequired: !!(file && entry?.passwordRequired),
      sensitive: !!entry?.sensitive,
      asset: entry?.asset ?? null,
      assetSensitive: !!entry?.sensitive,
      convertedPdf: entry?.convertedPdf ?? null,
      assetPage: 1,
      previewPath: '',
      uploadProgress: 0,
    })
  },

  updateImportRows() {
    this.setData({
      importRows: imports.map((entry) => ({
        id: entry.id,
        name: entry.file.name,
        size: readableSize(entry.file.size),
        state: entry.convertedPdf ? '已转换' : entry.asset?.pageCount === 0 ? '待转换'
          : entry.asset ? '已上传' : entry.passwordRequired ? '需要密码'
            : entry.error ? '待重试' : '待上传',
      })),
      pendingImportCount: imports.filter(({ asset }) => !asset).length,
      printableImportCount: imports.filter((entry) => !!printableImport(entry)).length,
    })
  },

  selectImportedFile(event: WechatMiniprogram.CustomEvent) {
    if (this.data.transferBusy || this.data.printBusy || this.data.selectingFile || this.data.pairingBusy) return
    const entry = imports.find(({ id }) => id === Number(event.currentTarget.dataset.id))
    if (!entry || entry.id === this.data.activeImportId) return
    this.showImport(entry)
    this.setData({ transferMessage: entry.error ?? '' })
  },

  removeImportedFile(event: WechatMiniprogram.CustomEvent) {
    if (this.data.transferBusy || this.data.printBusy || this.data.selectingFile || this.data.pairingBusy) return
    const index = imports.findIndex(({ id }) => id === Number(event.currentTarget.dataset.id))
    if (index < 0) return
    const [removed] = imports.splice(index, 1)
    if (removed.id === this.data.activeImportId) {
      this.showImport(imports[Math.min(index, imports.length - 1)])
      this.setData({ transferMessage: '' })
    }
    this.updateImportRows()
  },

  openImportedBatch() {
    if (!companion || this.data.transferBusy || this.data.printBusy || this.data.pairingBusy || this.data.selectingFile
      || this.data.connectionStatus !== 'online') return
    const files = imports.flatMap((entry) => {
      const file = printableImport(entry)
      return file ? [file] : []
    })
    if (files.length < 2) return
    const hubId = companion.hubId
    wx.navigateTo({
      url: '/pages/library/index?fromImport=1',
      success: ({ eventChannel }) => eventChannel.emit(batchImportEvent, { hubId, files }),
      fail: () => this.setData({ transferMessage: '暂时无法打开批量打印。可在「文件与历史」中重新选择已上传的文件。' }),
    })
  },

  markSensitive(event: WechatMiniprogram.SwitchChange) {
    const entry = imports.find(({ id }) => id === this.data.activeImportId)
    if (!entry || entry.asset || entry.passwordRequired || this.data.transferBusy) return
    entry.sensitive = event.detail.value
    this.setData({ sensitive: entry.sensitive })
  },

  editPassword(event: WechatMiniprogram.Input) {
    this.setData({ password: event.detail.value })
  },

  async allowSensitive(sensitive: boolean, action: string): Promise<boolean> {
    if (!this.data.isHttp || !sensitive) return true
    return confirm(
      '敏感文件明文传输',
      `请优先使用可信 HTTPS 或在 Mac 上操作。允许通过当前可信局域网 HTTP 明文${action}此文件，仅针对本次操作。`,
      '本次允许',
    )
  },

  async uploadSelected() {
    const entry = imports.find(({ id }) => id === this.data.activeImportId)
    if (entry && !entry.asset) await this.uploadImports([entry], false)
  },

  async uploadAllSelected() {
    const pending = imports.filter(({ asset }) => !asset)
    if (pending.length > 0) await this.uploadImports(pending, pending.length > 1)
  },

  async uploadImports(entries: ImportedFile[], batch: boolean) {
    const device = companion
    if (!device || this.data.selectingFile || this.data.transferBusy || this.data.pairingBusy
      || this.data.printBusy || this.data.connectionStatus !== 'online') return
    const passwordFor = this.data.activeImportId
    const activePassword = this.data.password
    const current = { cancelled: false }
    uploadSession = current
    const isCurrent = () => uploadSession === current && companion === device
    this.setData({ transferBusy: true, transferMessage: '', uploadingBatch: batch })
    let completed = 0
    let message = ''
    try {
      for (const entry of entries) {
        if (current.cancelled || !isCurrent()) break
        this.showImport(entry)
        const password = entry.id === passwordFor ? activePassword : ''
        if (entry.passwordRequired && !password) {
          message = '请输入此 PDF 的打开密码后继续上传。'
          break
        }
        try {
          const sensitive = entry.sensitive || entry.passwordRequired
          if (!await this.allowSensitive(sensitive, '上传') || !isCurrent()) {
            message = '该文件暂未上传，可稍后继续。'
            break
          }
          if (current.cancelled) break
          this.setData({ uploading: true, uploadProgress: 0 })
          const transfer = requireTransport().upload(
            entry.file,
            { sensitive, cleartextOnce: this.data.isHttp && sensitive },
            (progress) => {
              if (isCurrent()) this.setData({ uploadProgress: progress })
            },
            password,
          )
          uploadTask = transfer.task
          const asset = await transfer.result
          if (!isCurrent()) return
          entry.asset = asset
          entry.sensitive = sensitive
          entry.error = undefined
          completed++
          this.showImport(entry)
          this.updateImportRows()
        } catch (error) {
          if (!isCurrent()) return
          if (current.cancelled || (error instanceof HubError && error.code === 'CANCELLED')) {
            current.cancelled = true
            break
          }
          const passwordError = error instanceof HubError && ['PDF_PASSWORD_REQUIRED', 'PDF_PASSWORD_INVALID'].includes(error.code)
          if (passwordError) {
            entry.passwordRequired = true
            entry.sensitive = true
          }
          entry.error = messageFrom(error)
          message = '上传失败。' + entry.error
          this.showImport(entry)
          this.updateImportRows()
          break
        } finally {
          if (isCurrent()) {
            uploadTask = undefined
            this.setData({ uploading: false })
          }
        }
      }
    } finally {
      if (isCurrent()) {
        uploadSession = undefined
        if (current.cancelled) message = '已停止上传。已完成的文件仍可使用。'
        if (batch && completed) message = '本次已上传 ' + completed + ' 项。' + message
        if (!message && completed) message = '文件已传送至 Mac。'
        this.setData({ transferBusy: false, uploading: false, uploadingBatch: false, transferMessage: message })
      }
    }
    if (!batch && completed && !current.cancelled && companion === device && entries[0].asset?.pageCount === 0) {
      await this.startConversion()
    }
  },

  abortUpload() {
    if (uploadSession) uploadSession.cancelled = true
    uploadTask?.abort()
  },

  async startConversion() {
    const asset = this.data.asset
    if (!asset || asset.pageCount !== 0 || this.data.convertedPdf || this.data.transferBusy
      || this.data.pairingBusy || this.data.connectionStatus !== 'online') return
    const epoch = ++conversionEpoch
    const sensitive = this.data.assetSensitive
    const headers = sensitive && this.data.isHttp ? { 'X-PrintStudio-Allow-Cleartext': 'once' } : undefined
    this.setData({ transferBusy: true, transferMessage: '准备转换为 PDF…' })
    try {
      const allowed = await this.allowSensitive(sensitive, '转换')
      if (epoch !== conversionEpoch) return
      if (!allowed) {
        this.setData({ transferMessage: '文件已上传，可稍后转换。' })
        return
      }
      const task = await requireTransport().request<ConversionTask>('/conversions', { assetId: asset.assetId }, headers)
      if (epoch !== conversionEpoch) return
      pendingConversion = { taskId: task.taskId, headers, revision: 0, polling: false }
      this.setConversionTask(task)
      this.scheduleConversionRefresh()
    } catch (error) {
      if (epoch === conversionEpoch) this.setData({ transferMessage: messageFrom(error) })
    } finally {
      if (epoch === conversionEpoch && !pendingConversion) this.setData({ transferBusy: false })
    }
  },

  scheduleConversionRefresh() {
    clearConversionTimer()
    if (visible && pendingConversion && !this.data.conversionCancelling) {
      conversionTimer = setTimeout(() => void this.refreshConversion(), 1800)
    }
  },

  async refreshConversion() {
    const current = pendingConversion
    if (!visible || !current || current.polling || this.data.conversionCancelling) return
    clearConversionTimer()
    current.polling = true
    const { revision } = current
    try {
      const path = `/tasks/${encodeURIComponent(current.taskId)}`
      const task = await requireTransport().request<ConversionTask>(path, undefined, current.headers)
      if (pendingConversion === current && current.revision === revision) this.setConversionTask(task)
    } catch (error) {
      if (pendingConversion !== current || current.revision !== revision) return
      if (error instanceof HubError && error.status === 401) {
        this.forgetDevice('设备授权已失效。请重新配对。')
      } else if (error instanceof HubError && error.status >= 400 && error.status < 500 && error.status !== 429) {
        this.finishConversion(messageFrom(error))
      } else {
        this.setData({ transferMessage: `暂时无法查询转换进度。将自动重试。 ${messageFrom(error)}` })
      }
    } finally {
      current.polling = false
      if (pendingConversion === current) this.scheduleConversionRefresh()
    }
  },

  setConversionTask(task: ConversionTask) {
    if (task.state === 'Queued' || task.state === 'Running') {
      this.setData({
        conversionCanCancel: !task.cancelRequested,
        transferMessage: task.cancelRequested ? '正在取消转换…'
          : task.state === 'Queued' ? '等待 Mac 转换为 PDF…' : 'Mac 正在转换为 PDF…',
      })
      return
    }
    if (task.state === 'Succeeded' && task.pdfAssetId && task.pageCount && task.pageCount > 0) {
      const convertedPdf: ConvertedPdf = {
        assetId: task.pdfAssetId,
        mime: 'application/pdf',
        pageCount: task.pageCount,
        warning: formatWarnings(task.warnings ?? []),
      }
      const entry = imports.find(({ asset }) => asset && asset.assetId === this.data.asset?.assetId)
      if (entry) entry.convertedPdf = convertedPdf
      this.setData({
        convertedPdf,
        assetPage: 1,
      })
      this.updateImportRows()
      this.finishConversion('转换完成。可预览或下载 PDF。')
    } else {
      this.finishConversion(task.state === 'Cancelled' ? '已取消转换。'
        : task.error?.message ?? '无法取得转换结果。请重试转换。')
    }
  },

  finishConversion(message: string) {
    clearConversion()
    this.setData({ transferBusy: false, conversionCanCancel: false, conversionCancelling: false, transferMessage: message })
  },

  async cancelConversion() {
    const current = pendingConversion
    if (!current || !this.data.conversionCanCancel || this.data.conversionCancelling) return
    this.setData({ conversionCancelling: true })
    clearConversionTimer()
    try {
      if (current.headers && !await confirm(
        '敏感文件明文传输',
        '本次取消请求将通过当前可信局域网 HTTP 明文发送。',
        '本次允许',
      )) return
      if (pendingConversion !== current) return
      current.revision++
      const path = `/tasks/${encodeURIComponent(current.taskId)}/cancel`
      const task = await requireTransport().request<ConversionTask>(path, {}, current.headers)
      if (pendingConversion === current) this.setConversionTask(task)
    } catch (error) {
      if (pendingConversion === current) this.setData({ transferMessage: messageFrom(error) })
    } finally {
      if (pendingConversion === current) {
        this.setData({ conversionCancelling: false })
        this.scheduleConversionRefresh()
      }
    }
  },

  async openAsset() {
    const asset = this.data.convertedPdf ?? this.data.asset
    if (!asset || asset.pageCount === 0 || this.data.transferBusy) return
    if (asset.mime === 'application/pdf' && (asset.pageCount ?? 0) > 0) {
      await this.loadAssetPage(this.data.assetPage)
      return
    }
    await this.downloadSelectedAsset()
  },

  async downloadSelectedAsset() {
    const asset = this.data.convertedPdf ?? this.data.asset
    if (!asset || asset.pageCount === 0) return
    await this.downloadAsset('/download', this.data.assetSensitive, '下载', (filePath) => {
      if (asset.mime === 'application/pdf') {
        wx.openDocument({
          filePath,
          fileType: 'pdf',
          showMenu: true,
          fail: () => this.setData({ transferMessage: '文件已下载。微信暂时无法打开此 PDF。' }),
        })
      } else {
        wx.previewImage({ current: filePath, urls: [filePath] })
      }
    }, asset.assetId)
  },

  previousPage() {
    void this.loadAssetPage(this.data.assetPage - 1)
  },

  nextPage() {
    void this.loadAssetPage(this.data.assetPage + 1)
  },

  async loadAssetPage(page: number) {
    const asset = this.data.convertedPdf ?? this.data.asset
    if (!asset || page < 1 || page > (asset.pageCount ?? 1)) return
    await this.downloadAsset(`/pages/${page}?size=preview`, this.data.assetSensitive, '预览', (filePath) => {
      this.setData({ previewPath: filePath, assetPage: page, transferMessage: '' })
    }, asset.assetId)
  },

  viewPageImage() {
    const path = this.data.previewPath
    if (path) wx.previewImage({ current: path, urls: [path] })
  },

  async savePhoto() {
    const asset = this.data.asset
    if (!asset || !asset.mime.startsWith('image/')) return
    await this.downloadAsset('/download', this.data.assetSensitive, '下载', (filePath) => {
      wx.saveImageToPhotosAlbum({
        filePath,
        success: () => this.setData({ transferMessage: '图片已保存到相册。', showPermissionSettings: false }),
        fail: (error) => this.showFileAccessFailure(error, 'save'),
      })
    }, asset.assetId)
  },

  async downloadAsset(suffix: string, sensitive: boolean, action: string, callback: (path: string) => void, assetId: string) {
    const device = companion
    if (this.data.transferBusy || this.data.connectionStatus !== 'online') return
    this.setData({ transferBusy: true, transferMessage: '' })
    try {
      if (!await this.allowSensitive(sensitive, action) || companion !== device) return
      const path = await requireTransport().download(
        `/assets/${encodeURIComponent(assetId)}${suffix}`,
        { cleartextOnce: sensitive && this.data.isHttp },
      )
      if (companion === device) callback(path)
    } catch (error) {
      this.setData({ transferMessage: messageFrom(error) })
    } finally {
      this.setData({ transferBusy: false })
    }
  },

  async selectPrinter(event: WechatMiniprogram.PickerChange) {
    if (this.data.printerLoading || this.data.printBusy) return
    await this.loadCapabilities(Number(event.detail.value))
  },

  async loadCapabilities(index: number, preserveSelection = false) {
    const device = companion
    const printer = printerList[index - 1]
    const reviewing = preserveSelection && this.data.duplexOptions.length > 0
    const previous = reviewing ? this.selectedCombination()?.spec : undefined
    const previousDuplex = reviewing ? this.data.duplex : ''
    connectedCapVersion = ''
    combinations = []
    this.setData({
      printerIndex: index, capabilityState: printer ? 'loading' : 'none', setupPrintCommand: '',
      duplex: '', duplexOptions: [], comboIndex: 0, comboOptions: [], printMessage: '',
    })
    if (!printer) return
    this.setData({ printBusy: true })
    try {
      const capability = await requireTransport().request<Capability>(
        '/printers/' + encodeURIComponent(printer.id) + '/capabilities',
      )
      if (device !== companion || index !== this.data.printerIndex) return
      if (capability.capVersion === 'unverified' || capability.verifiedCombinations.length === 0) {
        const queue = printer.queueName ?? ''
        this.setData({
          capabilityState: 'unverified',
          setupPrintCommand: /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/.test(queue) ? './deploy/ctl setup-a4 --queue ' + queue : '',
        })
        return
      }
      connectedCapVersion = capability.capVersion
      combinations = capability.verifiedCombinations
      const options = duplexChoices.filter(({ value }) => combinations.some(({ spec }) => spec.duplex === value))
      if (options.length === 0) throw new Error('Mac 没有返回可用的单双面选项，请刷新打印机。')
      const duplex = reviewing
        ? (options.some(({ value }) => value === previousDuplex) ? previousDuplex : '')
        : options[0].value
      this.setData({ capabilityState: 'verified', duplexOptions: options })
      this.setDuplexSelection(duplex, previous, !reviewing)
      if (reviewing && !duplex) {
        this.setData({ printMessage: '先前使用的单双面方式已变化。请选择当前可用的方式。' })
      } else if (reviewing && this.data.comboIndex === 0) {
        this.setData({ printMessage: '请从当前实测组合中重新选择。' })
      }
    } catch (error) {
      if (device === companion && index === this.data.printerIndex) {
        this.setData({ capabilityState: 'error', printMessage: messageFrom(error) })
      }
    } finally {
      if (device === companion && index === this.data.printerIndex) this.setData({ printBusy: false })
    }
  },

  selectedCombination() {
    return combinations.filter(({ spec }) => spec.duplex === this.data.duplex)[this.data.comboIndex - 1]
  },

  setDuplexSelection(duplex: Duplex | '', preferred?: VerifiedSpec, defaultFirst = true) {
    const filtered = combinations.filter(({ spec }) => spec.duplex === duplex)
    const preferredIndex = preferred ? filtered.findIndex(({ spec }) => matchingCombination(spec, preferred)) : -1
    this.setData({
      duplex,
      comboOptions: filtered.length > 0 ? ['选择实测组合', ...filtered.map(({ spec }) => choiceLabel(spec, false))] : [],
      comboIndex: preferredIndex >= 0 ? preferredIndex + 1 : Number(defaultFirst && filtered.length > 0),
    })
  },

  selectDuplex(event: WechatMiniprogram.CustomEvent) {
    if (this.data.printBusy || this.data.pairingBusy || this.data.printerLoading) return
    const option = this.data.duplexOptions.find(({ value }) => value === event.currentTarget.dataset.duplex)
    if (!option || this.data.duplex === option.value) return
    const previous = this.selectedCombination()?.spec
    this.setDuplexSelection(option.value, previous ? { ...previous, duplex: option.value } : undefined, !previous)
    this.setData({ printMessage: '' })
  },

  selectCombination(event: WechatMiniprogram.PickerChange) {
    if (this.data.printBusy || this.data.pairingBusy || this.data.printerLoading) return
    this.setData({ comboIndex: Number(event.detail.value), printMessage: '' })
  },

  editCopies(event: WechatMiniprogram.Input) {
    this.setData({ copies: event.detail.value })
  },

  editPageRange(event: WechatMiniprogram.Input) {
    this.setData({ pageRange: event.detail.value })
  },

  selectOrder(event: WechatMiniprogram.PickerChange) {
    this.setData({ pageOrderIndex: Number(event.detail.value) })
  },

  selectNUp(event: WechatMiniprogram.PickerChange) {
    this.setData({ nUpIndex: Number(event.detail.value) })
  },

  async producePreview() {
    await this.buildPreview(false)
  },

  async previewAsPdf() {
    if (this.data.printerIndex > 0 && this.data.capabilityState === 'unverified') {
      await this.buildPreview(true)
    }
  },

  async buildPreview(pdfOnly: boolean) {
    const asset = this.data.convertedPdf ?? this.data.asset
    if (!asset || asset.pageCount === 0 || this.data.printBusy || this.data.transferBusy || savedPrint
      || this.data.pairingBusy || (this.data.printerLoading && this.data.printerIndex > 0)) return
    const printer = pdfOnly ? undefined : printerList[this.data.printerIndex - 1]
    const combination = this.selectedCombination()
    const sensitive = this.data.assetSensitive
    const copies = Number(this.data.copies)
    if (!pdfOnly && this.data.printerIndex > 0
      && (!printer || !combination || this.data.capabilityState !== 'verified' || !connectedCapVersion)) {
      this.setData({ printMessage: '请使用实测通过的打印组合或选择 PDF 导出。' })
      return
    }
    if (!Number.isInteger(copies) || copies < 1 || copies > 99) {
      this.setData({ printMessage: '份数应为 1 至 99。' })
      return
    }
    const spec: PrintSpec = {
      ...(printer ? combination.spec : defaultSpec),
      ...(printer ? { printerId: printer.id } : {}),
      copies,
      collate: true,
      pageRange: this.data.pageRange.trim(),
      pageOrder: this.data.pageOrderIndex === 0 ? 'asc' : 'desc',
      nUp: ([1, 2, 4] as const)[this.data.nUpIndex],
      marginMm: [5, 5, 5, 5],
    }
    this.setData({ printBusy: true, printMessage: '' })
    try {
      if (!await this.allowSensitive(sensitive, '准备并预览')) return
      const ready = await requireTransport().request<PrintPreview>('/print-previews', {
        assetId: asset.assetId,
        ...(printer ? { capVersion: connectedCapVersion } : {}),
        spec,
      }, sensitive && this.data.isHttp ? { 'X-PrintStudio-Allow-Cleartext': 'once' } : undefined, 60000)
      const photoPaper = /photo|index-4x6|5x7/i.test(spec.paper)
      const summary = printer ? `${printer.displayName} · ${choiceLabel(spec)}` : `PDF 导出 · ${choiceLabel(spec)}`
      saveDraft({
        preview: ready,
        sensitive,
        printerId: printer?.id ?? '',
        mediaConfirmation: photoPaper || spec.mediaType !== 'plain' || spec.tray !== 'auto',
        summary,
      })
      this.setData({
        ready,
        printWarning: formatWarnings(ready.warnings),
        printSummary: summary,
        readyImage: '',
        readyPage: 1,
        readyForPrinter: !!printer,
      })
      await this.loadReadyPage(1, true)
    } catch (error) {
      this.setData({ printMessage: messageFrom(error) })
    } finally {
      this.setData({ printBusy: false })
    }
  },

  showReadyImage() {
    void this.loadReadyPage(this.data.readyPage)
  },

  previousReadyPage() {
    void this.loadReadyPage(this.data.readyPage - 1)
  },

  nextReadyPage() {
    void this.loadReadyPage(this.data.readyPage + 1)
  },

  async loadReadyPage(page: number, fromPreparation = false) {
    const ready = savedPrint
    if (!ready || page < 1 || page > ready.preview.readyPageCount || (this.data.printBusy && !fromPreparation)) return
    this.setData({ printBusy: true })
    try {
      if (!fromPreparation && !await this.allowSensitive(ready.sensitive, '预览')) return
      const image = await requireTransport().download(
        `/assets/${encodeURIComponent(ready.preview.readyAssetId)}/pages/${page}?size=preview`,
        { cleartextOnce: ready.sensitive && this.data.isHttp },
      )
      if (savedPrint === ready) this.setData({ readyImage: image, readyPage: page, printMessage: '' })
    } catch (error) {
      this.setData({ printMessage: messageFrom(error) })
    } finally {
      this.setData({ printBusy: false })
    }
  },

  viewReadyImage() {
    const image = this.data.readyImage
    if (image) wx.previewImage({ current: image, urls: [image] })
  },

  async saveReadyPdf() {
    const ready = savedPrint
    if (!ready || this.data.printBusy) return
    this.setData({ printBusy: true, printMessage: '' })
    try {
      if (!await this.allowSensitive(ready.sensitive, '下载')) return
      const filePath = await requireTransport().download(
        `/assets/${encodeURIComponent(ready.preview.readyAssetId)}/download`,
        { cleartextOnce: ready.sensitive && this.data.isHttp },
      )
      wx.openDocument({
        filePath,
        showMenu: true,
        fileType: 'pdf',
        fail: () => this.setData({ printMessage: 'PDF 已下载。微信暂时无法打开文件。' }),
      })
    } catch (error) {
      this.setData({ printMessage: messageFrom(error) })
    } finally {
      this.setData({ printBusy: false })
    }
  },

  async submitPrint() {
    const ready = savedPrint
    if (!ready?.printerId || ready.jobId || this.data.printBusy) return
    if (!this.data.readyImage && !ready.key) {
      this.setData({ printMessage: '请查看首张打印就绪预览，核对版式后再确认。' })
      return
    }
    this.setData({ printBusy: true, printMessage: '' })
    try {
      if (!ready.key) {
        const content = ready.mediaConfirmation
          ? `预计用纸 ${ready.preview.totalSheets} 张。请核对 Mac 队列，确认已装入对应纸型和介质。`
          : `预计用纸 ${ready.preview.totalSheets} 张。确认后将发往 Mac 打印队列。`
        if (!await confirm('确认送往打印机', content, '确认打印')) return
      }
      const key = ready.key ?? await uuid()
      saveDraft({ ...ready, key })
      const job = await requireTransport().request<PrintJob>('/print-jobs', {
        previewId: ready.preview.previewId,
        mediaConfirmed: ready.mediaConfirmation,
      }, { 'Idempotency-Key': key })
      saveDraft({ ...ready, key, jobId: job.jobId })
      this.setData({ retrySubmission: false })
      this.setJob(job)
    } catch (error) {
      this.setData({
        printMessage: messageFrom(error),
        retrySubmission: !!savedPrint?.key && !savedPrint.jobId,
      })
    } finally {
      this.setData({ printBusy: false })
    }
  },

  async refreshJob() {
    const currentJobId = savedPrint?.jobId
    if (!currentJobId || !visible || this.data.connectionStatus !== 'online') return
    clearJobTimer()
    try {
      const job = await requireTransport().request<PrintJob>(`/print-jobs/${encodeURIComponent(currentJobId)}`)
      if (savedPrint?.jobId === currentJobId) this.setJob(job)
    } catch (error) {
      this.setData({ printMessage: messageFrom(error) })
    }
  },

  setJob(job: PrintJob) {
    const state = normalizedState(job.state)
    const canCancel = !job.cancelRequested && ['queued', 'submitted', 'printing', 'needsattention'].includes(state)
    const isActive = ['queued', 'dispatching', 'submitted', 'printing', 'cancelrequested', 'needsattention'].includes(state)
    const jobLabel = isActive && job.cancelRequested ? '正在请求取消' : (jobStates[state] ?? '状态未知，待 Mac 确认')
    this.setData({ job, jobLabel, canCancel })
    clearJobTimer()
    if (visible && isActive) {
      jobTimer = setTimeout(() => void this.refreshJob(), state === 'needsattention' ? 5000 : 1800)
    }
  },

  async cancelJob() {
    const jobId = savedPrint?.jobId
    if (!jobId || !this.data.canCancel || this.data.printBusy) return
    this.setData({ printBusy: true, printMessage: '' })
    try {
      const job = await requireTransport().request<PrintJob>(`/print-jobs/${encodeURIComponent(jobId)}/cancel`, {})
      if (savedPrint?.jobId === jobId) this.setJob(job)
    } catch (error) {
      this.setData({ printMessage: messageFrom(error) })
    } finally {
      this.setData({ printBusy: false })
    }
  },

  async clearPreview() {
    if (this.data.printBusy) return
    const state = normalizedState(this.data.job?.state ?? '')
    const incomplete = savedPrint?.key && !['completed', 'cancelled', 'failed'].includes(state)
    if (incomplete && !await confirm(
      '开始新验证',
      '离开前请在 Mac 上确认已有打印任务的结果。开始新验证会清除此手机上的当前任务查询入口。',
      '清除继续',
    )) return
    if (companion) wx.removeStorageSync(draftKey(companion))
    this.resetPrint()
  },

  resetPrint() {
    clearJobTimer()
    savedPrint = undefined
    this.setData({
      ready: null,
      readyImage: '',
      readyPage: 1,
      readyForPrinter: false,
      printWarning: '',
      printSummary: '',
      printMessage: '',
      job: null,
      jobLabel: '',
      canCancel: false,
      retrySubmission: false,
    })
  },
})

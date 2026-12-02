import { Companion, confirm, forgetCompanion, getCompanion, normalizeAddress, readPairCode, saveCompanion, validateCode } from '../../services/connection'
import { Asset, Capability, ConversionTask, HubIdentity, PairClaim, PairSession, PrintJob, PrintPreview, Printer, PrintSpec, VerifiedSpec } from '../../services/contracts'
import { ChosenFile, fromNetworkFailure, HubError, LocalTransport, messageFrom } from '../../services/transport'
import { fileAccessFailure, WeChatFileError } from '../../services/file-access'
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

const fileImportBuild = '文件导入 2'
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
  paused: '已暂停',
  stopped: '已停止',
  sleeping: '休眠',
  unknown: '状态未知',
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
let chosen: ChosenFile | undefined
let printerList: Printer[] = []
let combinations: Capability['verifiedCombinations'] = []
let connectedCapVersion = ''
let savedPrint: SavedPrint | undefined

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

function choiceLabel(spec: VerifiedSpec): string {
  const sides = { simplex: '单面', long: '长边双面', short: '短边双面' }
  const colors: Record<string, string> = { auto: '自动', mono: '黑白', color: '彩色' }
  return [
    spec.paper.replace(/^iso_a4_210x297mm$/, 'A4'),
    spec.mediaType === 'plain' ? '普通纸' : spec.mediaType,
    spec.tray === 'auto' ? '自动进纸' : spec.tray,
    colors[spec.colorMode] ?? spec.colorMode,
    sides[spec.duplex],
    spec.orientation === 'landscape' ? '横向' : spec.orientation === 'portrait' ? '纵向' : '自动方向',
    spec.scale === 'actual' ? '实际尺寸' : '适合纸张',
    spec.quality === 'normal' ? '标准质量' : spec.quality,
    spec.borderless ? '无边距' : '有边距',
  ].join(' / ')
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
    printers: [] as { id: string; name: string; status: string; verified: boolean }[],
    printerOptions: ['PDF 导出'],
    printerIndex: 0,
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
    uploadTask?.abort()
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
      chosen = undefined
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
      const transport = new LocalTransport(device.baseUrl, device)
      const { printers } = await transport.request<{ printers: Printer[] }>('/printers')
      if (companion !== device) return
      const selectedId = printerList[this.data.printerIndex - 1]?.id
      const selectedIndex = selectedId ? printers.findIndex((printer) => printer.id === selectedId) + 1 : 0
      printerList = printers
      this.setData({
        connectionStatus: 'online',
        connectionText: '已连接',
        hubVersion: health.version,
        hasPrinter: printers.length > 0,
        printers: printers.map((printer) => ({
          id: printer.id,
          name: printer.displayName,
          status: printerStates[normalizedState(printer.status)] ?? '状态未知',
          verified: printer.capVersion !== 'unverified',
        })),
        printerOptions: ['PDF 导出', ...printers.map((printer) => printer.displayName)],
      })
      if (selectedIndex > 0) {
        await this.loadCapabilities(selectedIndex, true)
      } else if (selectedId) {
        await this.loadCapabilities(0)
        this.setData({ printMessage: '先前选择的打印队列已不可用。请重新选择输出目标。' })
      }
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
    chosen = undefined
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
    if (this.data.selectingFile || this.data.transferBusy || this.data.pairingBusy || this.data.connectionStatus !== 'online') return
    this.setData({ transferMessage: '', showPermissionSettings: false, selectingFile: true })
    wx.chooseMessageFile({
      type: 'all',
      count: 1,
      success: ({ tempFiles }) => {
        const file = tempFiles?.[0]
        if (file?.path) this.setChosen({ path: file.path, name: file.name, size: file.size })
        else this.setData({ transferMessage: '微信未返回聊天文件，请重新选择。（CHAT-EMPTY）' })
      },
      fail: (error) => this.showFileAccessFailure(error, 'chat'),
      complete: () => this.setData({ selectingFile: false }),
    })
  },

  selectPhoto() {
    if (this.data.selectingFile || this.data.transferBusy || this.data.pairingBusy || this.data.connectionStatus !== 'online') return
    this.setData({ transferMessage: '', showPermissionSettings: false, selectingFile: true })
    wx.chooseMedia({
      count: 1,
      mediaType: ['image'],
      sourceType: ['album', 'camera'],
      sizeType: ['original'],
      success: ({ tempFiles }) => {
        const file = tempFiles?.[0]
        if (!file?.tempFilePath) {
          this.setData({ transferMessage: '微信未返回照片文件，请重新选择。（MEDIA-EMPTY）' })
          return
        }
        const suffix = /\.([a-z0-9]+)$/i.exec(file.tempFilePath)?.[1].toLowerCase()
        this.setChosen({
          path: file.tempFilePath,
          name: suffix ? `照片.${suffix}` : '照片.jpg',
          size: file.size,
        })
      },
      fail: (error) => this.showFileAccessFailure(error, 'media'),
      complete: () => this.setData({ selectingFile: false }),
    })
  },

  showFileAccessFailure(error: WeChatFileError, source: 'chat' | 'media' | 'save') {
    const failure = fileAccessFailure(error, source)
    if (failure) this.setData({ transferMessage: failure.message, showPermissionSettings: failure.permission })
  },

  setChosen(file: ChosenFile) {
    chosen = undefined
    this.setData({ fileName: '', fileSize: '', password: '', passwordRequired: false })
    if (!/\.(pdf|jpe?g|png|webp|docx?|xlsx?|pptx?|txt)$/i.test(file.name)) {
      this.setData({ transferMessage: '请选择 PDF、Word、Excel、PPT、TXT、JPG、PNG 或 WebP 文件。' })
      return
    }
    const limitMiB = /\.txt$/i.test(file.name) ? 8 : 50
    if (file.size > limitMiB * 1024 * 1024) {
      this.setData({ transferMessage: `文件超过 ${limitMiB} MiB，请选择较小的文件。` })
      return
    }
    chosen = file
    this.setData({ fileName: file.name, fileSize: readableSize(file.size), sensitive: false, transferMessage: '', uploadProgress: 0 })
  },

  markSensitive(event: WechatMiniprogram.SwitchChange) {
    this.setData({ sensitive: event.detail.value })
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
    const file = chosen
    if (!file || this.data.selectingFile || this.data.transferBusy || this.data.pairingBusy || this.data.connectionStatus !== 'online') return
    const password = this.data.password
    const sensitive = this.data.sensitive || this.data.passwordRequired
    if (this.data.passwordRequired && !password) {
      this.setData({ transferMessage: '请输入本次转换使用的 PDF 密码。' })
      return
    }
    const device = companion
    let needsConversion = false
    this.setData({ transferBusy: true, transferMessage: '', uploadProgress: 0, password: '' })
    try {
      if (!await this.allowSensitive(sensitive, '上传') || companion !== device) return
      this.setData({ uploading: true })
      const transfer = requireTransport().upload(
        file,
        { sensitive, cleartextOnce: this.data.isHttp && sensitive },
        (progress) => this.setData({ uploadProgress: progress }),
        password,
      )
      uploadTask = transfer.task
      const asset = await transfer.result
      if (companion !== device) return
      chosen = undefined
      needsConversion = asset.pageCount === 0
      this.setData({
        fileName: '',
        fileSize: '',
        sensitive: false,
        passwordRequired: false,
        asset,
        convertedPdf: null,
        assetSensitive: sensitive,
        assetPage: 1,
        previewPath: '',
        transferMessage: '文件已传送至 Mac。',
      })
    } catch (error) {
      const passwordError = error instanceof HubError && ['PDF_PASSWORD_REQUIRED', 'PDF_PASSWORD_INVALID'].includes(error.code)
      this.setData({
        transferMessage: `上传失败。${messageFrom(error)}`,
        ...(passwordError ? { passwordRequired: true, sensitive: true } : {}),
      })
    } finally {
      uploadTask = undefined
      this.setData({ transferBusy: false, uploading: false })
    }
    if (needsConversion) await this.startConversion()
  },

  abortUpload() {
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
      this.setData({
        convertedPdf: {
          assetId: task.pdfAssetId,
          mime: 'application/pdf',
          pageCount: task.pageCount,
          warning: formatWarnings(task.warnings ?? []),
        },
        assetPage: 1,
      })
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
    await this.loadCapabilities(Number(event.detail.value))
  },

  async loadCapabilities(index: number, preserveSelection = false) {
    const device = companion
    const printer = printerList[index - 1]
    const previous = preserveSelection ? combinations[this.data.comboIndex]?.spec : undefined
    connectedCapVersion = ''
    combinations = []
    this.setData({ printerIndex: index, comboIndex: 0, comboOptions: [], printMessage: '' })
    if (!printer) return
    this.setData({ printBusy: true })
    try {
      const capability = await requireTransport().request<Capability>(
        `/printers/${encodeURIComponent(printer.id)}/capabilities`,
      )
      if (device !== companion || index !== this.data.printerIndex) return
      connectedCapVersion = capability.capVersion
      combinations = capability.verifiedCombinations
      const previousIndex = previous
        ? combinations.findIndex(({ spec }) => choiceLabel(spec) === choiceLabel(previous))
        : 0
      this.setData({
        comboOptions: combinations.map(({ spec }) => choiceLabel(spec)),
        comboIndex: previousIndex,
      })
      if (!combinations.length) {
        this.setData({ printMessage: '此队列尚无实测通过的组合。可选择 PDF 导出，或在 Mac 上完成 AirPrint 实测。' })
      } else if (previousIndex < 0) {
        this.setData({ printMessage: '先前使用的打印组合已变化。请重新选择。' })
      }
    } catch (error) {
      this.setData({ printMessage: messageFrom(error) })
    } finally {
      this.setData({ printBusy: false })
    }
  },

  selectCombination(event: WechatMiniprogram.PickerChange) {
    this.setData({ comboIndex: Number(event.detail.value) })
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
    const asset = this.data.convertedPdf ?? this.data.asset
    if (!asset || asset.pageCount === 0 || this.data.printBusy || savedPrint) return
    const printer = printerList[this.data.printerIndex - 1]
    const combination = combinations[this.data.comboIndex]
    const sensitive = this.data.assetSensitive
    const copies = Number(this.data.copies)
    if (printer && !combination) {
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

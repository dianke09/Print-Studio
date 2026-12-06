import { checkCompanion, Companion, confirm, forgetCompanion, getCompanion } from '../../services/connection'
import { Asset, Capability, ConversionTask, PrintJob, PrintPreview, Printer, PrinterInventory, PrintSpec, VerifiedSpec } from '../../services/contracts'
import { ChosenFile, HubError, LocalTransport, messageFrom } from '../../services/transport'
import { fileAccessFailure, WeChatFileError } from '../../services/file-access'
import { importedImage, maxAlbumFiles, maxImportedFiles, validatePickedFile } from '../../services/file-selection'
import { batchImportEvent, BatchSelectionItem } from '../../services/library'
import { privacyPromptActions, privacyPromptData, releasePrivacyPrompt } from '../../services/privacy'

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
type Orientation = VerifiedSpec['orientation']
type PrimarySettings = Pick<VerifiedSpec, 'paper' | 'duplex' | 'orientation' | 'colorMode'>
type CapabilityState = 'none' | 'loading' | 'ready' | 'unavailable' | 'upgrade' | 'error'

const duplexChoices = [
  { value: 'simplex', label: '单面' },
  { value: 'long', label: '长边双面' },
  { value: 'short', label: '短边双面' },
] as const

const orientationChoices = [
  { value: 'portrait', label: '纵向' },
  { value: 'landscape', label: '横向' },
  { value: 'auto', label: '自动' },
] as const

const colorChoices = [
  { value: 'auto', label: '自动' },
  { value: 'mono', label: '黑白' },
  { value: 'color', label: '彩色' },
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

const preferredPrintSpec: VerifiedSpec = { ...defaultSpec, orientation: 'portrait' }
const pdfCombinations = orientationChoices.map(({ value }) => ({
  spec: { ...defaultSpec, orientation: value },
  options: {},
}))

const emptyPrintControls = {
  paperLabels: [] as string[],
  paperIndex: -1,
  duplex: '' as Duplex | '',
  duplexOptions: [] as (typeof duplexChoices)[number][],
  orientation: '' as Orientation | '',
  orientationOptions: [] as (typeof orientationChoices)[number][],
  colorMode: '',
  colorOptions: [] as (typeof colorChoices)[number][],
  comboOptions: [] as string[],
  comboIndex: 0,
  comboSummary: '',
}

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

const qualityLabels: Record<string, string> = { draft: '草稿质量', normal: '标准质量', high: '高质量' }
const trayLabels: Record<string, string> = { auto: '自动进纸', manual: '手动进纸' }
const scaleLabels: Record<string, string> = { fit: '适合纸张', actual: '实际尺寸', custom: '自定缩放' }
const paperLabels: Record<string, string> = {
  iso_a4_210x297mm: 'A4',
  iso_a5_148x210mm: 'A5',
  iso_a6_105x148mm: 'A6',
  jis_b5_182x257mm: 'B5（JIS）',
  jis_b6_128x182mm: 'B6（JIS）',
  'na_letter_8.5x11in': 'Letter',
  'na_index-4x6_4x6in': '4R（4 × 6 英寸）',
  'om_photo-4r_102x152mm': '4R（102 × 152 毫米）',
  na_5x7_5x7in: '5R',
  'oe_photo-l_3.5x5in': 'Photo-L',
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
      return '暂时无法读取 Mac 的打印队列。请在 Mac 确认系统能看到打印机，再刷新。'
    case 'unavailable':
      return '当前 Hub 无法使用 macOS 打印队列。请核对轻印连接的是装有打印机的 Mac。'
    case 'empty':
      return 'Mac 暂未返回打印队列。请在 Mac 的「打印机与扫描仪」中添加打印机后刷新。'
    default:
      return inventory.printers.length ? '' : 'Hub 暂未返回队列。如果 Mac 已经能打印，请升级 Mac 上的轻印 Hub 后刷新。'
  }
}

function hasPrintSettings(printer: Printer): boolean {
  return !!printer.capVersion && printer.capVersion !== 'unverified'
}

function canChoosePrinter(printer: Printer): boolean {
  return printer.acceptingJobs !== false && printer.status !== 'offline'
    && printer.queueStatus !== 'stopped' && printer.queueStatus !== 'paused'
}

function defaultPrinterIndex(printers: Printer[]): number {
  const available = printers.filter(canChoosePrinter)
  const ready = available.filter(hasPrintSettings)
  const candidates = ready.length ? ready : available
  const printer = candidates.find(({ default: preferred }) => preferred) ?? candidates[0]
  return printer ? printers.indexOf(printer) + 1 : 0
}

let companion: Companion | undefined
let checkingConnection: Companion | undefined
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
let preferredPrinterId: string | undefined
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

function printerPreferenceKey(device: Companion): string {
  return 'print-studio.print-printer.v1.' + device.hubId
}

function printerPreference(device: Companion): string | undefined {
  if (preferredPrinterId !== undefined) return preferredPrinterId
  try {
    const stored = wx.getStorageSync<{ printerId?: unknown } | undefined>(printerPreferenceKey(device))
    return typeof stored?.printerId === 'string' ? stored.printerId : undefined
  } catch {
    return undefined
  }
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

function mediaLabel(spec: VerifiedSpec): string {
  return spec.mediaType === 'plain' ? '普通纸' : spec.mediaType === 'recycled' ? '再生纸' : spec.mediaType
}

function advancedLabel(spec: VerifiedSpec): string {
  return [
    mediaLabel(spec),
    trayLabels[spec.tray] ?? spec.tray,
    qualityLabels[spec.quality] ?? spec.quality,
    scaleLabels[spec.scale] ?? spec.scale,
    spec.borderless ? '无边距' : '有边距',
  ].join(' · ')
}

function matchingCombination(left: VerifiedSpec, right: VerifiedSpec): boolean {
  return (Object.keys(defaultSpec) as (keyof VerifiedSpec)[]).every((field) => left[field] === right[field])
}

const primaryFields = ['paper', 'duplex', 'orientation', 'colorMode'] as const

function matchingPrimary(left: PrimarySettings, right: PrimarySettings): boolean {
  return primaryFields.every((field) => left[field] === right[field])
}

function closestPrimary(options: typeof combinations, desired: PrimarySettings): VerifiedSpec | undefined {
  const count = (spec: VerifiedSpec, target: PrimarySettings) =>
    primaryFields.filter((field) => spec[field] === target[field]).length
  const rank = (spec: VerifiedSpec) =>
    10 * count(spec, desired) + 2 * count(spec, preferredPrintSpec) + Number(spec.orientation === 'auto')
  const sorted = [...options].sort((a, b) => rank(b.spec) - rank(a.spec))
  return sorted[0]?.spec
}

function availablePapers(): string[] {
  return [...new Set(combinations.map(({ spec }) => spec.paper))]
}

function nonDefaultDetails(spec: VerifiedSpec): string[] {
  const details: string[] = []
  if (spec.tray !== 'auto') details.push(trayLabels[spec.tray] ?? spec.tray)
  if (spec.scale !== 'fit') details.push(scaleLabels[spec.scale] ?? spec.scale)
  if (spec.borderless) details.push('无边距')
  return details
}

function advancedSummary(spec: VerifiedSpec): string {
  return [mediaLabel(spec), qualityLabels[spec.quality] ?? spec.quality, ...nonDefaultDetails(spec)].join(' · ')
}

function compactCombo(spec: VerifiedSpec): string {
  const orientation = spec.orientation === 'auto' ? '自动方向' : orientationChoices.find(({ value }) => value === spec.orientation)?.label
  const details = [`${paperLabels[spec.paper] ?? spec.paper} ${mediaLabel(spec)}`, orientation]
  if (spec.colorMode !== 'auto') details.push(colorChoices.find(({ value }) => value === spec.colorMode)?.label ?? spec.colorMode)
  if (spec.quality !== 'normal') details.push(qualityLabels[spec.quality] ?? spec.quality)
  details.push(...nonDefaultDetails(spec))
  return details.join(' · ')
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
    connectionMessage: '',
    isHttp: false,
    stage: 'import' as 'import' | 'print',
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
    printers: [] as { id: string; name: string; status: string; default: boolean }[],
    printerOptions: ['PDF 导出'],
    printerIndex: 0,
    printerLoading: false,
    printerMessage: '',
    printerDiagnostic: '',
    capabilityState: 'none' as CapabilityState,
    ...emptyPrintControls,
    showLayout: false,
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

  onShow() {
    visible = true
    try {
      const current = getCompanion()
      if (current?.hubId !== companion?.hubId || current?.baseUrl !== companion?.baseUrl
        || current?.token !== companion?.token || current?.httpAccepted !== companion?.httpAccepted) {
        companion = current
        this.resetDeviceState()
      }
      if (companion) void this.refreshConnection()
    } catch {
      companion = undefined
      this.resetDeviceState('无法读取连接设置，请重新配对。')
    }
  },

  onHide() {
    visible = false
    clearJobTimer()
    clearConversionTimer()
  },

  onUnload() {
    releasePrivacyPrompt(this)
    visible = false
    companion = undefined
    savedPrint = undefined
    printerList = []
    combinations = []
    connectedCapVersion = ''
    preferredPrinterId = undefined
    clearJobTimer()
    clearConversion()
    clearImports()
  },

  showImportStage() { this.switchStage('import') },

  showPrintStage() { this.switchStage('print') },

  switchStage(stage: 'import' | 'print') {
    if (this.data.transferBusy || this.data.selectingFile || this.data.printBusy || this.data.stage === stage) return
    this.setData({ stage })
    wx.pageScrollTo({ scrollTop: 0, duration: 0 })
  },

  openWechatPermissions() {
    wx.openSetting({})
  },

  async refreshConnection() {
    const device = companion
    if (!device || checkingConnection === device) return
    checkingConnection = device
    this.setData({
      connectionStatus: 'checking',
      isHttp: device.baseUrl.startsWith('http://'),
      connectionMessage: '',
    })
    try {
      await checkCompanion(device)
      if (companion !== device) return
      this.setData({ connectionStatus: 'online' })
      if (!savedPrint) {
        savedPrint = wx.getStorageSync<SavedPrint | undefined>(draftKey(device)) || undefined
        if (savedPrint?.preview) {
          this.setData({
            stage: 'print',
            ready: savedPrint.preview,
            readyForPrinter: !!savedPrint.printerId,
            printSummary: savedPrint.summary,
            printWarning: formatWarnings(savedPrint.preview.warnings),
            retrySubmission: !!savedPrint.key && !savedPrint.jobId,
          })
        }
      }
      await this.refreshPrinters()
      if (companion !== device) return
      if (savedPrint?.jobId) void this.refreshJob()
      if (pendingConversion) void this.refreshConversion()
    } catch (error) {
      if (companion !== device) return
      if (error instanceof HubError && error.status === 401) {
        this.forgetDevice('设备授权已失效。请重新配对。')
      } else {
        this.setData({ connectionStatus: 'offline', connectionMessage: messageFrom(error) })
      }
    } finally {
      if (checkingConnection === device) checkingConnection = undefined
    }
  },

  async refreshPrinters() {
    const device = companion
    if (!device || this.data.connectionStatus !== 'online'
      || this.data.printerLoading || this.data.printBusy) return
    const selectedId = printerList[this.data.printerIndex - 1]?.id
    this.setData({ printerLoading: true, printerMessage: '', printerDiagnostic: '' })
    try {
      const inventory = await new LocalTransport(device.baseUrl, device).request<PrinterInventory>('/printers')
      if (companion !== device) return
      const { printers, discovery } = inventory
      printerList = printers
      const preferredId = savedPrint?.printerId ?? printerPreference(device)
      const preferredIndex = preferredId
        ? printers.findIndex((printer) => printer.id === preferredId && (savedPrint || canChoosePrinter(printer))) + 1
        : 0
      let selectedIndex = 0
      if (selectedId) {
        selectedIndex = printers.findIndex((printer) => printer.id === selectedId) + 1
      } else if (preferredId !== '') {
        selectedIndex = preferredIndex || (savedPrint ? 0 : defaultPrinterIndex(printers))
      }
      this.setData({
        hasPrinter: printers.length > 0,
        printers: printers.map((printer) => ({
          id: printer.id,
          name: printer.displayName,
          status: printerStatus(printer),
          default: printer.default === true,
        })),
        printerOptions: ['PDF 导出', ...printers.map((printer) => printer.displayName)],
        printerMessage: printerInventoryMessage(inventory),
        printerDiagnostic: discovery?.code ?? '',
      })
      if (selectedIndex > 0) await this.loadCapabilities(selectedIndex, !!selectedId)
      else if (selectedId) {
        await this.loadCapabilities(0)
        if (companion === device) this.setData({ printMessage: '先前选择的打印队列已不可用，已切换为 PDF 导出。' })
      } else await this.loadCapabilities(0, true)
    } catch (error) {
      if (companion !== device) return
      if (error instanceof HubError && error.status === 401) {
        this.forgetDevice('设备授权已失效。请重新配对。')
        return
      }
      printerList = []
      await this.loadCapabilities(0)
      if (companion !== device) return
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

  forgetDevice(message: string) {
    const removed = companion
    if (removed) {
      forgetCompanion(removed.hubId)
      wx.removeStorageSync(draftKey(removed))
    }
    companion = undefined
    this.resetDeviceState(message)
  },

  resetDeviceState(message = '') {
    printerList = []
    combinations = []
    connectedCapVersion = ''
    preferredPrinterId = undefined
    this.resetImports()
    clearConversion()
    this.resetPrint()
    this.setData({
      connectionStatus: 'unpaired',
      connectionMessage: message,
      stage: 'import',
      isHttp: false,
      printers: [],
      printerOptions: ['PDF 导出'],
      printerIndex: 0,
      printerLoading: false,
      printerMessage: '',
      printerDiagnostic: '',
      capabilityState: 'none',
      ...emptyPrintControls,
      showLayout: false,
      hasPrinter: false,
      asset: null,
      convertedPdf: null,
      transferBusy: false,
      printBusy: false,
      showPermissionSettings: false,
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
      || this.data.connectionStatus !== 'online') return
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
      || this.data.connectionStatus !== 'online') return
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
    if (this.data.transferBusy || this.data.printBusy || this.data.selectingFile) return
    const entry = imports.find(({ id }) => id === Number(event.currentTarget.dataset.id))
    if (!entry || entry.id === this.data.activeImportId) return
    this.showImport(entry)
    this.setData({ transferMessage: entry.error ?? '' })
  },

  removeImportedFile(event: WechatMiniprogram.CustomEvent) {
    if (this.data.transferBusy || this.data.printBusy || this.data.selectingFile) return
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
    if (!companion || this.data.transferBusy || this.data.printBusy || this.data.selectingFile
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
    if (!device || this.data.selectingFile || this.data.transferBusy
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
      || this.data.connectionStatus !== 'online') return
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
    if (!device || this.data.transferBusy || this.data.connectionStatus !== 'online') return
    this.setData({ transferBusy: true, transferMessage: '' })
    try {
      if (!await this.allowSensitive(sensitive, action) || companion !== device) return
      const path = await requireTransport().download(
        `/assets/${encodeURIComponent(assetId)}${suffix}`,
        { cleartextOnce: sensitive && this.data.isHttp },
      )
      if (companion === device) callback(path)
    } catch (error) {
      if (companion === device) this.setData({ transferMessage: messageFrom(error) })
    } finally {
      if (companion === device) this.setData({ transferBusy: false })
    }
  },

  async selectPrinter(event: WechatMiniprogram.PickerChange) {
    const device = companion
    const index = Number(event.detail.value)
    if (!device || this.data.printerLoading || this.data.printBusy
      || !Number.isInteger(index) || index < 0 || index > printerList.length) return
    const printerId = printerList[index - 1]?.id ?? ''
    preferredPrinterId = printerId
    try {
      wx.setStorageSync(printerPreferenceKey(device), { printerId })
    } catch {
      // Keep the selection in this screen even if local storage is unavailable.
    }
    await this.loadCapabilities(index)
  },

  async loadCapabilities(index: number, preserveSelection = false) {
    const device = companion
    const printer = printerList[index - 1]
    const previous = preserveSelection ? this.selectedCombination()?.spec : undefined
    const previousPrimary = preserveSelection ? this.primarySettings() : undefined
    connectedCapVersion = ''
    combinations = printer ? [] : pdfCombinations
    this.setData({
      printerIndex: index, capabilityState: printer ? 'loading' : 'none',
      ...emptyPrintControls, printMessage: '',
    })
    if (!printer) {
      this.setPrintControls(previousPrimary ?? defaultSpec, previous)
      return
    }
    this.setData({ printBusy: true })
    try {
      const capability: Capability = printer.verifiedCombinations === undefined
        ? await requireTransport().request<Capability>('/printers/' + encodeURIComponent(printer.id) + '/capabilities')
        : { ...printer, verifiedCombinations: printer.verifiedCombinations }
      if (device !== companion || index !== this.data.printerIndex) return
      const available = [...capability.verifiedCombinations, ...(capability.automaticCombinations ?? [])]
      if (!capability.capVersion || capability.capVersion === 'unverified' || available.length === 0) {
        this.setData({
          capabilityState: capability.automaticCombinations === undefined ? 'upgrade' : 'unavailable',
        })
        return
      }
      connectedCapVersion = capability.capVersion
      combinations = available
      this.setData({ capabilityState: 'ready' })
      this.setPrintControls(previousPrimary ?? preferredPrintSpec, previous, !previousPrimary)
      if (previousPrimary && !this.data.comboIndex) {
        this.setData({ printMessage: '队列选项已变化，请确认当前打印设置。' })
      }
    } catch (error) {
      if (device === companion && index === this.data.printerIndex) {
        this.setData({ capabilityState: 'error', printMessage: messageFrom(error) })
      }
    } finally {
      if (device === companion && index === this.data.printerIndex) this.setData({ printBusy: false })
    }
  },

  primarySettings(): PrimarySettings | undefined {
    const { colorMode, duplex, orientation, paperIndex } = this.data
    const paper = availablePapers()[paperIndex]
    if (paper && duplex && orientation && colorMode) return { paper, duplex, orientation, colorMode }
    return undefined
  },

  selectedCombination() {
    const current = this.primarySettings()
    return current && combinations.filter(({ spec }) => matchingPrimary(spec, current))[this.data.comboIndex - 1]
  },

  setPrintControls(desired: PrimarySettings, preferred?: VerifiedSpec, chooseDefault = true) {
    const choice = closestPrimary(combinations, desired)
    if (!choice) return
    const papers = availablePapers()
    const forPaper = combinations.filter(({ spec }) => spec.paper === choice.paper)
    const filtered = forPaper.filter(({ spec }) => matchingPrimary(spec, choice))
    let index = preferred ? filtered.findIndex(({ spec }) => matchingCombination(spec, preferred)) : -1
    if (index < 0 && chooseDefault) {
      index = filtered.findIndex(({ spec }) => spec.mediaType === 'plain' && spec.quality === 'normal'
        && spec.tray === 'auto' && spec.scale === 'fit' && !spec.borderless)
      if (index < 0) index = 0
    }
    const selected = filtered[index]?.spec
    this.setData({
      paperLabels: papers.map((paper) => paperLabels[paper] ?? paper),
      paperIndex: papers.indexOf(choice.paper),
      duplex: choice.duplex,
      duplexOptions: duplexChoices.filter(({ value }) => forPaper.some(({ spec }) => spec.duplex === value)),
      orientation: choice.orientation,
      orientationOptions: orientationChoices.filter(({ value }) => forPaper.some(({ spec }) => spec.orientation === value)),
      colorMode: choice.colorMode,
      colorOptions: colorChoices.filter(({ value }) => forPaper.some(({ spec }) => spec.colorMode === value)),
      comboOptions: ['选择介质与质量', ...filtered.map(({ spec }) => advancedLabel(spec))],
      comboIndex: index + 1,
      comboSummary: selected ? advancedSummary(selected) : '',
    })
  },

  selectPrintSetting(field: keyof PrimarySettings, value: string) {
    if (this.data.printBusy || this.data.printerLoading) return
    const current = this.primarySettings()
    if (!current || current[field] === value) return
    const candidates = combinations.filter(({ spec }) => spec[field] === value
      && (field === 'paper' || spec.paper === current.paper))
    const desired = { ...current, [field]: value }
    const choice = closestPrimary(candidates, desired)
    if (!choice) return
    const previous = this.selectedCombination()?.spec
    const preferred = previous && {
      ...previous, paper: choice.paper, duplex: choice.duplex,
      orientation: choice.orientation, colorMode: choice.colorMode,
    }
    this.setPrintControls(choice, preferred)
    const adjusted = primaryFields.some((key) => key !== field && current[key] !== choice[key])
    this.setData({ printMessage: adjusted ? '其他选项已按当前纸张和队列能力调整，请核对。' : '' })
  },

  selectPaper(event: WechatMiniprogram.PickerChange) {
    const paper = availablePapers()[Number(event.detail.value)]
    if (paper) this.selectPrintSetting('paper', paper)
  },

  selectDuplex(event: WechatMiniprogram.CustomEvent) {
    this.selectPrintSetting('duplex', event.currentTarget.dataset.duplex)
  },

  selectOrientation(event: WechatMiniprogram.CustomEvent) {
    this.selectPrintSetting('orientation', event.currentTarget.dataset.orientation)
  },

  selectColor(event: WechatMiniprogram.CustomEvent) {
    this.selectPrintSetting('colorMode', event.currentTarget.dataset.color)
  },

  selectCombination(event: WechatMiniprogram.PickerChange) {
    if (this.data.printBusy || this.data.printerLoading) return
    const index = Number(event.detail.value)
    if (!Number.isInteger(index) || index < 0 || index >= this.data.comboOptions.length) return
    this.setData({ comboIndex: index, printMessage: '' })
    const selected = this.selectedCombination()?.spec
    this.setData({ comboSummary: selected ? advancedSummary(selected) : '' })
  },

  toggleLayout() {
    this.setData({ showLayout: !this.data.showLayout })
  },

  useAllPages() {
    this.setData({ pageRange: 'all' })
  },

  useCustomPages() {
    if (this.data.pageRange === 'all') this.setData({ pageRange: '' })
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
    const state = this.data.capabilityState
    if (this.data.printerIndex > 0 && (state === 'unavailable' || state === 'upgrade')) {
      await this.buildPreview(true)
    }
  },

  async buildPreview(pdfOnly: boolean) {
    const device = companion
    const asset = this.data.convertedPdf ?? this.data.asset
    if (!device || this.data.connectionStatus !== 'online'
      || !asset || asset.pageCount === 0 || this.data.printBusy || this.data.transferBusy || savedPrint
      || (this.data.printerLoading && this.data.printerIndex > 0)) return
    const printer = pdfOnly ? undefined : printerList[this.data.printerIndex - 1]
    const combination = this.selectedCombination()
    const sensitive = this.data.assetSensitive
    const copies = Number(this.data.copies)
    if (!pdfOnly && this.data.printerIndex > 0
      && (!printer || !combination || this.data.capabilityState !== 'ready' || !connectedCapVersion)) {
      this.setData({ printMessage: '请选择可用的打印设置，或选择 PDF 导出。' })
      return
    }
    if (!Number.isInteger(copies) || copies < 1 || copies > 99) {
      this.setData({ printMessage: '份数应为 1 至 99。' })
      return
    }
    const pageRange = this.data.pageRange.trim()
    if (!pageRange) {
      this.setData({ printMessage: '请输入要打印的页码，或选择全部页。' })
      return
    }
    const spec: PrintSpec = {
      ...(!pdfOnly && combination ? combination.spec : defaultSpec),
      ...(printer ? { printerId: printer.id } : {}),
      copies,
      collate: true,
      pageRange,
      pageOrder: this.data.pageOrderIndex === 0 ? 'asc' : 'desc',
      nUp: ([1, 2, 4] as const)[this.data.nUpIndex],
      marginMm: [5, 5, 5, 5],
    }
    this.setData({ printBusy: true, printMessage: '' })
    try {
      if (!await this.allowSensitive(sensitive, '准备并预览') || companion !== device) return
      const ready = await requireTransport().request<PrintPreview>('/print-previews', {
        assetId: asset.assetId,
        ...(printer ? { capVersion: connectedCapVersion } : {}),
        spec,
      }, sensitive && this.data.isHttp ? { 'X-PrintStudio-Allow-Cleartext': 'once' } : undefined, 60000)
      if (companion !== device) return
      const photoPaper = /photo|index-4x6|5x7/i.test(spec.paper)
      const sideLabel = duplexChoices.find(({ value }) => value === spec.duplex)?.label ?? '单面'
      const summary = [printer?.displayName ?? 'PDF 导出', compactCombo(spec), sideLabel].join(' · ')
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
      if (companion === device) this.setData({ printMessage: messageFrom(error) })
    } finally {
      if (companion === device) this.setData({ printBusy: false })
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
    const device = companion
    const ready = savedPrint
    if (!device || !ready || page < 1 || page > ready.preview.readyPageCount || (this.data.printBusy && !fromPreparation)) return
    this.setData({ printBusy: true })
    try {
      if (!fromPreparation && !await this.allowSensitive(ready.sensitive, '预览')) return
      if (companion !== device || savedPrint !== ready) return
      const image = await requireTransport().download(
        `/assets/${encodeURIComponent(ready.preview.readyAssetId)}/pages/${page}?size=preview`,
        { cleartextOnce: ready.sensitive && this.data.isHttp },
      )
      if (companion === device && savedPrint === ready) this.setData({ readyImage: image, readyPage: page, printMessage: '' })
    } catch (error) {
      if (companion === device) this.setData({ printMessage: messageFrom(error) })
    } finally {
      if (companion === device) this.setData({ printBusy: false })
    }
  },

  viewReadyImage() {
    const image = this.data.readyImage
    if (image) wx.previewImage({ current: image, urls: [image] })
  },

  async saveReadyPdf() {
    const device = companion
    const ready = savedPrint
    if (!device || !ready || this.data.printBusy) return
    this.setData({ printBusy: true, printMessage: '' })
    try {
      if (!await this.allowSensitive(ready.sensitive, '下载')) return
      if (companion !== device || savedPrint !== ready) return
      const filePath = await requireTransport().download(
        `/assets/${encodeURIComponent(ready.preview.readyAssetId)}/download`,
        { cleartextOnce: ready.sensitive && this.data.isHttp },
      )
      if (companion !== device || savedPrint !== ready) return
      wx.openDocument({
        filePath,
        showMenu: true,
        fileType: 'pdf',
        fail: () => {
          if (companion === device) this.setData({ printMessage: 'PDF 已下载。微信暂时无法打开文件。' })
        },
      })
    } catch (error) {
      if (companion === device) this.setData({ printMessage: messageFrom(error) })
    } finally {
      if (companion === device) this.setData({ printBusy: false })
    }
  },

  async submitPrint() {
    const device = companion
    const ready = savedPrint
    if (!device || !ready?.printerId || ready.jobId || this.data.printBusy) return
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
      if (companion !== device || savedPrint !== ready) return
      const confirmed = { ...ready, key }
      saveDraft(confirmed)
      const job = await requireTransport().request<PrintJob>('/print-jobs', {
        previewId: ready.preview.previewId,
        mediaConfirmed: ready.mediaConfirmation,
      }, { 'Idempotency-Key': key })
      if (companion !== device || savedPrint !== confirmed) return
      saveDraft({ ...confirmed, jobId: job.jobId })
      this.setData({ retrySubmission: false })
      this.setJob(job)
    } catch (error) {
      if (companion !== device) return
      this.setData({
        printMessage: messageFrom(error),
        retrySubmission: !!savedPrint?.key && !savedPrint.jobId,
      })
    } finally {
      if (companion === device) this.setData({ printBusy: false })
    }
  },

  async refreshJob() {
    const device = companion
    const currentJobId = savedPrint?.jobId
    if (!device || !currentJobId || !visible || this.data.connectionStatus !== 'online') return
    clearJobTimer()
    try {
      const job = await requireTransport().request<PrintJob>(`/print-jobs/${encodeURIComponent(currentJobId)}`)
      if (companion === device && savedPrint?.jobId === currentJobId) this.setJob(job)
    } catch (error) {
      if (companion === device && savedPrint?.jobId === currentJobId) this.setData({ printMessage: messageFrom(error) })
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
    const device = companion
    const jobId = savedPrint?.jobId
    if (!device || !jobId || !this.data.canCancel || this.data.printBusy) return
    this.setData({ printBusy: true, printMessage: '' })
    try {
      const job = await requireTransport().request<PrintJob>(`/print-jobs/${encodeURIComponent(jobId)}/cancel`, {})
      if (companion === device && savedPrint?.jobId === jobId) this.setJob(job)
    } catch (error) {
      if (companion === device) this.setData({ printMessage: messageFrom(error) })
    } finally {
      if (companion === device) this.setData({ printBusy: false })
    }
  },

  async clearPreview() {
    if (this.data.printBusy) return
    const device = companion
    const ready = savedPrint
    if (!device || !ready) return
    const state = normalizedState(this.data.job?.state ?? '')
    const incomplete = ready.key && !['completed', 'cancelled', 'failed'].includes(state)
    if (incomplete && !await confirm(
      '开始新验证',
      '离开前请在 Mac 上确认已有打印任务的结果。开始新验证会清除此手机上的当前任务查询入口。',
      '清除继续',
    )) return
    if (companion !== device || savedPrint !== ready || this.data.printBusy) return
    wx.removeStorageSync(draftKey(device))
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

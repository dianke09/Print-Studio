import { Companion, confirm, getCompanion } from '../../services/connection'
import { ConversionTask } from '../../services/contracts'
import { ChosenFile, HubError, LocalTransport, messageFrom } from '../../services/transport'
import { fileAccessFailure } from '../../services/file-access'
import { privacyPromptActions, privacyPromptData, releasePrivacyPrompt } from '../../services/privacy'

type Source = 'scan' | 'pdf' | 'images'
type Corner = [number, number]
type Quad = [Corner, Corner, Corner, Corner]
type Rotation = 0 | 90 | 180 | 270
type ScanFilter = 'color' | 'gray' | 'bw' | 'shadow'
type ToolOperation = 'scan' | 'pdf'

interface ToolFile extends ChosenFile {
  id: number
  assetId?: string
  pageCount?: number
  corners?: Quad
  rotation?: Rotation
  filterIndex?: number
}

interface EdgeResult {
  corners: Quad
  detected: boolean
  warnings: string[]
}

interface ToolAsset {
  assetId: string
  mime: string
  pageCount: number
  bytes: number
  widthPx?: number
  heightPx?: number
}

interface ToolResult {
  assetId: string
  mime: string
  pageCount: number
  warnings: string[]
  assets: ToolAsset[]
}

interface ToolTask {
  taskId: string
  state: ConversionTask['state']
  operation: ToolOperation
  cancelRequested: boolean
  result?: ToolResult
  error?: ConversionTask['error']
}

interface ActiveTask {
  id: string
  headers?: Record<string, string>
  request?: object
}

interface ToolSession {
  device: Companion
  transport: LocalTransport
  files: Record<Source, ToolFile[]>
  nextId: number
  visible: boolean
  active?: ActiveTask
  timer?: ReturnType<typeof setTimeout>
  upload?: WechatMiniprogram.UploadTask
  temporaryFiles: Set<string>
}

const fileLimit = 10
const maxFileSize = 50 * 1024 * 1024
const httpGrant = { 'X-PrintStudio-Allow-Cleartext': 'once' }
const filters: ScanFilter[] = ['color', 'gray', 'bw', 'shadow']
const papers = ['auto', 'a4', 'letter'] as const
const resolutions = [150, 200, 300]
const toolModes = {
  scan: { title: '拍照扫描', caption: '校正照片中的纸张，生成扫描 PDF。' },
  pdf: { title: 'PDF 工具', caption: '合并、拆分、压缩或转换文件。' },
}
const actions = [
  { id: 'merge', label: '合并 PDF' },
  { id: 'extract', label: '提取指定页' },
  { id: 'split', label: '按页分组拆分' },
  { id: 'organize', label: '重排、删除或旋转页面' },
  { id: 'images-to-pdf', label: '图片转 PDF' },
  { id: 'pdf-to-image', label: 'PDF 转图片' },
  { id: 'compress', label: '压缩 PDF' },
] as const
const warningMessages: Record<string, string> = {
  PDF_SIGNATURE_MAY_CHANGE: '派生 PDF 可能导致原电子签名失效。',
  PDF_COMPRESSION_NO_GAIN: '压缩后体积没有减小，建议保留原件。',
  PDF_COMPRESSION_LOSSLESS_ONLY: '已尝试无损压缩，未重新编码页面图像。',
  SCAN_EDGES_NOT_FOUND: '部分照片未找到可靠边缘，已使用全图。',
  SCAN_LOW_RESOLUTION: '部分扫描页的原图分辨率低于指定 DPI。',
}
let session: ToolSession | undefined

function isToolMode(value: unknown): value is ToolOperation {
  return value === 'scan' || value === 'pdf'
}

function fullPage(): Quad { return [[0, 0], [1, 0], [1, 1], [0, 1]] }

function clearTimer(current: ToolSession) {
  if (current.timer !== undefined) clearTimeout(current.timer)
  current.timer = undefined
}

function isHttp(current: ToolSession): boolean {
  return current.device.baseUrl.startsWith('http://')
}

function authorize(current: ToolSession, operation: string): Promise<boolean> {
  if (!isHttp(current)) return Promise.resolve(true)
  if (!current.device.httpAccepted) return Promise.reject(new Error('请返回首页，重新确认可信局域网连接。'))
  return confirm(
    '敏感文档明文传输',
    operation + ' 请优先使用可信 HTTPS。是否允许本次通过可信家庭网络 HTTP 明文传输？',
    '本次允许',
  )
}

function pageNumber(value: string): number {
  const page = Number(value)
  if (!/^[1-9]\d{0,2}$/.test(value) || page > 300) throw new Error('请填写 1 至 300 的页码。')
  return page
}

function pageSelection(value: string): string {
  if (value.trim().toLowerCase() === 'all') return 'all'
  const seen = new Set<number>()
  const ranges = value.trim().split(/[,，]\s*/).map((interval) => {
    const [start, end, extra] = interval.split('-').map((part) => part.trim())
    const first = pageNumber(start)
    const last = end === undefined ? first : pageNumber(end)
    if (extra !== undefined || last < first) throw new Error('页码范围有误，例如 1-3,5。')
    for (let page = first; page <= last; page++) {
      if (seen.has(page)) throw new Error('页码范围中有重复页。')
      seen.add(page)
    }
    return first === last ? String(first) : first + '-' + last
  })
  return ranges.join(',')
}

function orderedPages(value: string): { page: number; rotation: number }[] {
  const order = value.trim().split(/[,，]\s*/).map((part) => {
    const [page, degrees = '0', extra] = part.trim().split('@')
    if (extra !== undefined || !['0', '90', '180', '270'].includes(degrees)) {
      throw new Error('旋转角度请选择 0、90、180 或 270，例如 3,1@90,2。')
    }
    return { page: pageNumber(page), rotation: Number(degrees) }
  })
  if (new Set(order.map((item) => item.page)).size !== order.length) throw new Error('页面顺序中有重复页。')
  return order
}

function numberField(value: string, label: string, minimum: number, maximum: number, integer = false): number {
  const number = Number(value)
  if (!value.trim() || !Number.isFinite(number) || number < minimum || number > maximum || (integer && !Number.isInteger(number))) {
    throw new Error(label + '须为 ' + minimum + ' 至 ' + maximum + '的' + (integer ? '整数。' : '数字。'))
  }
  return number
}

Page({
  data: {
    ...privacyPromptData,
    connected: false,
    mode: 'scan' as ToolOperation,
    dedicatedMode: false,
    pageTitle: '扫描与 PDF',
    pageCaption: '把纸质文件扫描成 PDF，或合并、拆分和转换已有文件。',
    actionIndex: 0,
    actionLabels: actions.map((action) => action.label),
    action: 'merge' as typeof actions[number]['id'],
    source: 'scan' as Source,
    files: [] as ToolFile[],
    maxFiles: fileLimit,
    guide: null as ToolFile | null,
    guideCorner: 0,
    guideShape: '',
    cornerLabels: ['左上', '右上', '右下', '左下'],
    filterLabels: ['原色', '灰度', '黑白', '去阴影'],
    paperLabels: ['跟随原图', 'A4', 'Letter'],
    paperIndex: 0,
    dpiLabels: ['150 DPI', '200 DPI', '300 DPI'],
    dpiIndex: 1,
    formatLabels: ['PNG', 'JPG'],
    formatIndex: 0,
    resizeLabels: ['适合（完整保留）', '填充（裁切）'],
    resizeIndex: 0,
    margin: '3',
    quality: '80',
    pdfDpi: '',
    pages: '',
    groups: '',
    pageOrder: '',
    status: '',
    progress: -1,
    busy: false,
    taskLabel: '',
    cancelable: false,
    cancelling: false,
    resultAssets: [] as ToolAsset[],
    warnings: '',
    previewPath: '',
    previewId: '',
    previewPage: 1,
    previewCount: 0,
  },

  ...privacyPromptActions,

  onLoad(query?: Record<string, string | undefined>) {
    const requestedMode = query?.mode
    if (isToolMode(requestedMode)) {
      const { title, caption } = toolModes[requestedMode]
      this.setData({
        mode: requestedMode,
        source: requestedMode,
        dedicatedMode: true,
        pageTitle: title,
        pageCaption: caption,
      })
      wx.setNavigationBarTitle({ title })
    }
    try {
      const device = getCompanion()
      if (!device) {
        this.setData({ status: '请返回首页连接并配对 Mac。' })
        return
      }
      session = {
        device,
        transport: new LocalTransport(device.baseUrl, device),
        files: { scan: [], pdf: [], images: [] },
        nextId: 0,
        visible: false,
        temporaryFiles: new Set(),
      }
      this.setData({ connected: true })
    } catch (error) {
      this.setData({ status: messageFrom(error) })
    }
  },

  onShow() {
    if (!session) return
    session.visible = true
    if (session.active) void this.poll()
  },

  onHide() {
    if (!session) return
    session.visible = false
    clearTimer(session)
  },

  onUnload() {
    releasePrivacyPrompt(this)
    const current = session
    session = undefined
    if (!current) return
    clearTimer(current)
    current.upload?.abort()
    if (current.temporaryFiles.size) {
      const files = wx.getFileSystemManager()
      for (const path of current.temporaryFiles) files.unlink({ filePath: path })
    }
  },

  chooseMode(event: WechatMiniprogram.TouchEvent) {
    if (this.data.busy || this.data.dedicatedMode) return
    const mode = event.currentTarget.dataset.mode
    if (!isToolMode(mode) || mode === this.data.mode) return
    this.setData({ mode, status: '' })
    this.showSource(mode === 'scan' ? 'scan' : this.data.action === 'images-to-pdf' ? 'images' : 'pdf')
  },

  selectAction(event: WechatMiniprogram.PickerChange) {
    const actionIndex = Number(event.detail.value)
    const { id: action } = actions[actionIndex]
    this.setData({ actionIndex, action, status: '' })
    this.showSource(action === 'images-to-pdf' ? 'images' : 'pdf')
  },

  showSource(source: Source) {
    this.setData({ source, files: session?.files[source] ?? [], guide: null })
  },

  chooseImages() {
    const current = session
    if (!current || this.data.busy || this.data.files.length >= fileLimit) return
    const selectedSource = this.data.source
    wx.chooseMedia({
      count: Math.min(9, fileLimit - this.data.files.length),
      mediaType: ['image'],
      sourceType: ['album', 'camera'],
      sizeType: ['original'],
      success: ({ tempFiles }) => {
        if (session !== current || this.data.source !== selectedSource) return
        this.addFiles(tempFiles.map((file, i) => {
          const extension = /\.([a-z0-9]+)$/i.exec(file.tempFilePath)?.[1] ?? 'jpg'
          return { path: file.tempFilePath, name: '图片-' + (this.data.files.length + i + 1) + '.' + extension, size: file.size }
        }))
      },
      fail: (error) => this.pickerError(error, 'media'),
    })
  },

  choosePdfs() {
    const current = session
    if (!current || this.data.busy || this.data.files.length >= fileLimit) return
    wx.chooseMessageFile({
      count: fileLimit - this.data.files.length,
      type: 'file',
      extension: ['pdf'],
      success: ({ tempFiles }) => {
        if (session === current && this.data.source === 'pdf') this.addFiles(tempFiles)
      },
      fail: (error) => this.pickerError(error, 'chat'),
    })
  },

  pickerError(error: { errMsg: string }, source: 'chat' | 'media' | 'save') {
    const failure = fileAccessFailure(error, source)
    if (failure) this.setData({ status: failure.message })
  },

  addFiles(selected: ChosenFile[]) {
    if (!session || this.data.busy) return
    const accepted = this.data.source === 'pdf' ? /\.pdf$/i : /\.(?:jpe?g|png|webp)$/i
    const files = [...this.data.files]
    for (const file of selected) {
      if (files.length === fileLimit) break
      if (accepted.test(file.name) && file.size > 0 && file.size <= maxFileSize) {
        files.push({ ...file, id: ++session.nextId })
      }
    }
    const skipped = files.length - this.data.files.length < selected.length
    this.setFiles(files)
    this.setData({ status: skipped ? '已略过不支持的格式、空文件或超过 50 MB 的文件。' : '' })
  },

  setFiles(files: ToolFile[]) {
    if (session) session.files[this.data.source] = files
    const guide = files.find((file) => file.id === this.data.guide?.id) ?? null
    this.setData({ files, guide })
    if (guide) this.showGuide(guide)
  },

  changeFile(event: WechatMiniprogram.TouchEvent) {
    if (this.data.busy) return
    const index = Number(event.currentTarget.dataset.index)
    const direction = String(event.currentTarget.dataset.direction)
    const files = [...this.data.files]
    if (!files[index]) return
    if (direction === 'remove') {
      files.splice(index, 1)
    } else {
      const position = index + (direction === 'up' ? -1 : 1)
      if (position < 0 || position >= files.length) return
      const [file] = files.splice(index, 1)
      files.splice(position, 0, file)
    }
    this.setFiles(files)
  },

  openGuide(event: WechatMiniprogram.TouchEvent) {
    if (this.data.busy) return
    const file = this.data.files[Number(event.currentTarget.dataset.index)]
    if (file) {
      this.setData({ guideCorner: 0 })
      this.showGuide(file)
    }
  },

  closeGuide() { this.setData({ guide: null }) },

  showGuide(file: ToolFile) {
    const corners = file.corners ?? fullPage()
    const guideShape = corners.map(([x, y]) => (x * 100) + '% ' + (y * 100) + '%').join(', ')
    this.setData({ guide: { ...file, corners }, guideShape })
  },

  chooseCorner(event: WechatMiniprogram.PickerChange) {
    this.setData({ guideCorner: Number(event.detail.value) })
  },

  editCorner(event: WechatMiniprogram.SliderChange) {
    const guide = this.data.guide
    if (!guide?.corners) return
    const corners = guide.corners.map((corner) => [...corner]) as Quad
    corners[this.data.guideCorner][Number(event.currentTarget.dataset.axis)] = event.detail.value / 100
    this.updateFile(guide.id, { corners })
  },

  resetCorners() {
    if (this.data.guide) this.updateFile(this.data.guide.id, { corners: fullPage() })
  },

  rotateGuide() {
    const guide = this.data.guide
    if (guide) this.updateFile(guide.id, { rotation: (((guide.rotation ?? 0) + 90) % 360) as Rotation })
  },

  chooseFilter(event: WechatMiniprogram.PickerChange) {
    if (this.data.guide) this.updateFile(this.data.guide.id, { filterIndex: Number(event.detail.value) })
  },

  updateFile(id: number, fields: Partial<ToolFile>) {
    this.setFiles(this.data.files.map((file) => file.id === id ? { ...file, ...fields } : file))
  },

  editText(event: WechatMiniprogram.Input) {
    this.setData({ [event.currentTarget.dataset.field]: event.detail.value })
  },

  chooseOption(event: WechatMiniprogram.PickerChange) {
    this.setData({ [event.currentTarget.dataset.field]: Number(event.detail.value) })
  },

  async uploadFiles(current: ToolSession, files: ToolFile[]): Promise<ToolFile[]> {
    if (files.every((file) => file.assetId)) return files
    if (!await authorize(current, '上传所选文件到 Mac。') || session !== current) {
      throw new HubError('CANCELLED', '已停止上传。')
    }
    const uploaded: ToolFile[] = []
    for (const file of files) {
      if (file.assetId) {
        uploaded.push(file)
        continue
      }
      this.setData({ taskLabel: '正在上传 ' + (uploaded.length + 1) + ' / ' + files.length, progress: 0 })
      const upload = current.transport.upload(file, { sensitive: true, cleartextOnce: isHttp(current) }, (progress) => {
        if (session === current) this.setData({ progress })
      })
      current.upload = upload.task
      const asset = await upload.result
      if (session !== current) throw new HubError('CANCELLED', '已停止上传。')
      current.upload = undefined
      const result = { ...file, assetId: asset.assetId, pageCount: asset.pageCount }
      uploaded.push(result)
      this.updateFile(file.id, result)
    }
    this.setData({ taskLabel: '', progress: -1 })
    return uploaded
  },

  async detectEdges() {
    const current = session
    const guide = this.data.files.find((file) => file.id === this.data.guide?.id)
    if (!current || !guide || this.data.busy) return
    this.setData({ busy: true, status: '' })
    try {
      const [file] = await this.uploadFiles(current, [guide])
      if (!await authorize(current, '在 Mac 上检测扫描边缘。') || session !== current) return
      this.setData({ taskLabel: '正在检测边缘…' })
      const edges = await current.transport.request<EdgeResult>('/scan/edges', { assetId: file.assetId },
        isHttp(current) ? httpGrant : undefined, 30000)
      if (session !== current) return
      this.updateFile(file.id, { corners: edges.corners })
      this.setData({ status: edges.detected ? '已找到边缘。请核对四角。' : '未找到可靠边缘，已保留全图。可以手动调整四角。' })
    } catch (error) {
      if (session === current) {
        if (error instanceof HubError && [404, 410].includes(error.status)) {
          this.updateFile(guide.id, { assetId: undefined, pageCount: undefined })
        }
        this.setData({ status: messageFrom(error) })
      }
    } finally {
      current.upload = undefined
      if (session === current) this.setData({ busy: false, taskLabel: '', progress: -1 })
    }
  },

  async inspectPages() {
    const current = session
    if (!current || this.data.busy || this.data.source !== 'pdf' || !this.data.files.length) return
    this.setData({ busy: true, status: '' })
    try {
      await this.uploadFiles(current, this.data.files)
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      current.upload = undefined
      if (session === current) this.setData({ busy: false, taskLabel: '', progress: -1 })
    }
  },

  pdfOptions(): WechatMiniprogram.IAnyObject {
    const { action, pages, groups, pageOrder, paperIndex, resizeIndex, margin, pdfDpi, formatIndex, quality } = this.data
    if (action === 'extract') return { pages: pageSelection(pages || 'all') }
    if (action === 'split') {
      if (!groups.trim()) throw new Error('请填写每组页码，例如 1-2; 3-4。')
      const ranges = groups.split(/[;；]/)
      if (ranges.length > 20) throw new Error('最多拆分为 20 组。')
      return { groups: ranges.map(pageSelection) }
    }
    if (action === 'organize') return { pageOrder: orderedPages(pageOrder) }
    if (action === 'images-to-pdf') return {
      paper: papers[paperIndex],
      resizeMode: resizeIndex === 0 ? 'fit' : 'fill',
      marginMm: numberField(margin, '边距', 0, 50),
    }
    if (action === 'pdf-to-image') return {
      ...(pages.trim() ? { pages: pageSelection(pages) } : {}),
      ...(pdfDpi.trim() ? { dpi: numberField(pdfDpi, 'DPI', 36, 600, true) } : {}),
      ...(formatIndex === 1 && quality.trim() ? { quality: numberField(quality, 'JPG 质量', 1, 95, true) } : {}),
      format: formatIndex === 0 ? 'png' : 'jpeg',
    }
    if (action === 'compress') return {
      ...(pdfDpi.trim() ? { dpi: numberField(pdfDpi, 'DPI', 36, 600, true) } : {}),
      ...(quality.trim() ? { quality: numberField(quality, '压缩质量', 1, 95, true) } : {}),
    }
    return {}
  },

  async submitTool() {
    const current = session
    const { mode, action, files, paperIndex, dpiIndex } = this.data
    if (!current || this.data.busy || !files.length) return
    this.setData({ busy: true, status: '' })
    try {
      let pdf = {}
      if (mode === 'pdf') {
        if (action === 'merge' && files.length < 2) throw new Error('请至少选择两个 PDF。')
        if (!['merge', 'images-to-pdf'].includes(action) && files.length !== 1) {
          throw new Error('此操作需要一个 PDF，请移除其余文件。')
        }
        pdf = this.pdfOptions()
      }
      const uploaded = await this.uploadFiles(current, files)
      if (!await authorize(current, mode === 'scan' ? '生成扫描 PDF 并查询进度。' : '执行 PDF 操作并查询进度。')
        || session !== current) return
      const payload = mode === 'scan' ? {
        pages: uploaded.map((file) => ({
          assetId: file.assetId,
          ...(file.corners ? { corners: file.corners } : {}),
          rotation: file.rotation ?? 0,
          filter: filters[file.filterIndex ?? 0],
        })),
        paper: papers[paperIndex],
        dpi: resolutions[dpiIndex],
      } : { action, assetIds: uploaded.map((file) => file.assetId), ...pdf }
      const headers = isHttp(current) ? httpGrant : undefined
      const task = await current.transport.request<ToolTask>(mode === 'scan' ? '/scan/photos' : '/pdf/operations', payload, headers)
      if (session !== current) return
      current.active = { id: task.taskId, headers }
      this.setData({ previewPath: '', resultAssets: [], warnings: '' })
      this.updateTask(task)
      this.schedulePoll()
    } catch (error) {
      if (session === current) {
        if (error instanceof HubError && [404, 410].includes(error.status)) {
          this.setFiles(this.data.files.map((file) => ({ ...file, assetId: undefined, pageCount: undefined })))
        }
        this.setData({ status: messageFrom(error) })
      }
    } finally {
      current.upload = undefined
      if (session === current && !current.active) this.setData({ busy: false, taskLabel: '', progress: -1 })
    }
  },

  abortUpload() { session?.upload?.abort() },

  schedulePoll() {
    const current = session
    if (!current) return
    clearTimer(current)
    if (current.visible && current.active && !this.data.cancelling) current.timer = setTimeout(() => void this.poll(), 1800)
  },

  async poll() {
    const current = session
    const active = current?.active
    if (!current?.visible || !active || active.request || this.data.cancelling) return
    clearTimer(current)
    const request = {}
    active.request = request
    try {
      const task = await current.transport.request<ToolTask>('/tasks/' + encodeURIComponent(active.id), undefined, active.headers)
      if (session === current && current.active === active && active.request === request) this.updateTask(task)
    } catch (error) {
      if (session !== current || current.active !== active || active.request !== request) return
      if (error instanceof HubError && error.status >= 400 && error.status < 500 && error.status !== 429) this.finishTask(messageFrom(error))
      else this.setData({ taskLabel: '暂时无法查询进度，将自动重试。' })
    } finally {
      if (active.request === request) active.request = undefined
      if (session === current && current.active === active) this.schedulePoll()
    }
  },

  async cancel() {
    const current = session
    const active = current?.active
    if (!current || !active || !this.data.cancelable || this.data.cancelling) return
    this.setData({ cancelling: true })
    clearTimer(current)
    try {
      if (!await authorize(current, '提交取消请求。') || session !== current || current.active !== active) return
      active.request = undefined
      const task = await current.transport.request<ToolTask>('/tasks/' + encodeURIComponent(active.id) + '/cancel', {}, active.headers)
      if (session === current && current.active === active) this.updateTask(task)
    } catch (error) {
      if (session === current && current.active === active) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current && current.active === active) {
        this.setData({ cancelling: false })
        this.schedulePoll()
      }
    }
  },

  updateTask(task: ToolTask) {
    if (task.state === 'Queued' || task.state === 'Running') {
      const taskLabel = task.cancelRequested ? '正在取消…' : task.state === 'Queued' ? '正在等待 Mac…' : 'Mac 正在处理文件…'
      this.setData({ taskLabel, cancelable: !task.cancelRequested })
    } else if (task.state === 'Succeeded' && task.result) {
      this.setData({
        resultAssets: task.result.assets.map((asset) => ({ ...asset, sizeLabel: Math.ceil(asset.bytes / 1024) + ' KB' })),
        warnings: (task.result.warnings ?? []).map((warning) => warningMessages[warning] ?? warning).join(' '),
      })
      this.finishTask('处理完成。可以查看或导出结果。')
    } else {
      this.finishTask(task.state === 'Cancelled' ? '任务已取消。' : task.error?.message ?? '操作未完成，请重试。')
    }
  },

  finishTask(status: string) {
    if (session) {
      clearTimer(session)
      session.active = undefined
    }
    this.setData({ status, taskLabel: '', busy: false, cancelable: false, cancelling: false })
  },

  dismissStatus() { this.setData({ status: '' }) },

  async fetchResult(asset: ToolAsset, action: 'preview' | 'export', page = 1) {
    const current = session
    if (!current || this.data.busy) return
    this.setData({ busy: true, status: '' })
    try {
      const pdf = asset.mime === 'application/pdf'
      if (!await authorize(current, action === 'preview' ? '下载预览。' : '导出文件。') || session !== current) return
      const suffix = pdf && action === 'preview' ? '/pages/' + page + '?size=preview' : '/download'
      const path = await current.transport.download('/assets/' + encodeURIComponent(asset.assetId) + suffix,
        { cleartextOnce: isHttp(current) })
      if (session !== current) {
        wx.getFileSystemManager().unlink({ filePath: path })
        return
      }
      current.temporaryFiles.add(path)
      if (action === 'preview') {
        this.setData({ previewPath: path, previewId: asset.assetId, previewPage: page, previewCount: pdf ? asset.pageCount : 0 })
      } else if (pdf) {
        wx.openDocument({ filePath: path, fileType: 'pdf', showMenu: true,
          fail: () => { if (session === current) this.setData({ status: '微信无法打开此 PDF。' }) } })
      } else {
        wx.saveImageToPhotosAlbum({ filePath: path,
          success: () => { if (session === current) this.setData({ status: '图片已保存到相册。' }) },
          fail: (error) => { if (session === current) this.pickerError(error, 'save') } })
      }
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  openResult(event: WechatMiniprogram.TouchEvent) {
    const asset = this.data.resultAssets[Number(event.currentTarget.dataset.index)]
    if (!asset) return
    const action = event.currentTarget.dataset.action === 'export' ? 'export' : 'preview'
    void this.fetchResult(asset, action)
  },

  turnPreview(event: WechatMiniprogram.TouchEvent) {
    const asset = this.data.resultAssets.find((output) => output.assetId === this.data.previewId)
    const page = this.data.previewPage + Number(event.currentTarget.dataset.step)
    if (asset && page >= 1 && page <= asset.pageCount) void this.fetchResult(asset, 'preview', page)
  },

  zoomPreview() {
    const path = this.data.previewPath
    if (path) wx.previewImage({ current: path, urls: [path] })
  },
})

import { Companion, confirm, getCompanion } from '../../services/connection'
import { PrintCombination, PrintJob, PrintSpec, Printer, VerifiedSpec } from '../../services/contracts'
import { BatchImport, batchImportEvent, BatchPreview, BatchSelectionItem, HistoryItem, LibraryItem, LibraryPage, LibraryView, pagePath, ReprintPreview } from '../../services/library'
import { HubError, LocalTransport, messageFrom } from '../../services/transport'

interface ConfirmationItem {
  previewId: string
  mediaConfirmed: boolean
}

interface PrintIntent {
  batch: boolean
  items: ConfirmationItem[]
  printerId: string
  totalSheets: number
  key: string
}

type BatchPrinter = Printer & { printCombinations: PrintCombination[] }

interface LibrarySession {
  device: Companion
  transport: LocalTransport
  temporaryFiles: Set<string>
  filters: { q: string; category: string }
  pendingPrint?: PrintIntent
}

const views: { id: LibraryView; label: string }[] = [
  { id: 'recent', label: '最近' },
  { id: 'favorites', label: '收藏' },
  { id: 'works', label: '作品' },
  { id: 'history', label: '打印历史' },
]
const historyLabels: Record<string, string> = {
  queued: '等待提交',
  dispatching: '正在提交',
  submitted: '系统队列已接收',
  printing: '设备报告正在打印',
  completed: '队列已完成（出纸未验证）',
  cancelled: '打印取消已确认',
  failed: '打印失败',
  unknown: '结果待确认，请检查 Mac 队列',
  needsattention: '需要检查打印机或 Mac 队列',
}
const documentTypes: Record<string, 'pdf' | 'doc' | 'docx' | 'ppt' | 'pptx' | 'xls' | 'xlsx'> = {
  'application/pdf': 'pdf',
  'application/msword': 'doc',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
  'application/vnd.ms-powerpoint': 'ppt',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
  'application/vnd.ms-excel': 'xls',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
}
const previewWarnings: Record<string, string> = {
  CONTENT_CLIPPED_TO_PRINTABLE_AREA: '超出可打印区域的内容将被裁切。',
  BORDERLESS_DRIVER_EXPANSION: '无边距打印可能放大图像并裁切边缘。',
  DUPLEX_COPY_SEPARATOR: '双面打印份间已加入空白面。',
  PDF_SIGNATURE_MAY_CHANGE: '派生 PDF 可能影响电子签名。',
}
const maxTextPreview = 1024 * 1024
const cleartextHeaders = { 'X-PrintStudio-Allow-Cleartext': 'once' }
const exportSpec: VerifiedSpec = {
  paper: 'iso_a4_210x297mm', mediaType: 'plain', tray: 'auto', colorMode: 'auto',
  duplex: 'simplex', orientation: 'auto', scale: 'fit', quality: 'normal', borderless: false,
}

let session: LibrarySession | undefined

function isHttp(current: LibrarySession): boolean {
  return current.device.baseUrl.startsWith('http://')
}

function checkTransport(current: LibrarySession): void {
  if (isHttp(current) && !current.device.httpAccepted) {
    throw new HubError('INSECURE_TRANSPORT', '请在连接页面重新确认可信局域网连接。')
  }
}

function authorize(current: LibrarySession, action: string): Promise<boolean> {
  checkTransport(current)
  return isHttp(current)
    ? confirm('文件信息明文传输', action + '涉及文件或打印记录。是否允许本次通过可信家庭网络 HTTP 明文传输？', '本次允许')
    : Promise.resolve(true)
}

function headers(current: LibrarySession): Record<string, string> {
  return isHttp(current) ? cleartextHeaders : {}
}

function printStorageKey(current: LibrarySession): string {
  return 'print-studio.reprint.v1.' + current.device.hubId
}

function newPrintKey(): Promise<string> {
  return new Promise((resolve, reject) => {
    wx.getRandomValues({
      length: 16,
      success: ({ randomValues }) => {
        const bytes = new Uint8Array(randomValues)
        bytes[6] = (bytes[6] & 0x0f) | 0x40
        bytes[8] = (bytes[8] & 0x3f) | 0x80
        const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('')
        resolve([hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-'))
      },
      fail: () => reject(new Error('无法生成本次打印的确认编号。')),
    })
  })
}

function friendlySize(bytes: number): string {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + ' KB'
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB'
}

function localDate(value?: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return ''
  const pad = (number: number) => String(number).padStart(2, '0')
  return [date.getFullYear(), pad(date.getMonth() + 1), pad(date.getDate())].join('-')
    + ' ' + [pad(date.getHours()), pad(date.getMinutes())].join(':')
}

function fileRow(item: LibraryItem) {
  const format = item.mime === 'text/plain' ? 'TXT' : documentTypes[item.mime]?.toUpperCase()
    ?? (item.mime.startsWith('image/') ? item.mime.slice(6).toUpperCase() : '文件')
  const expires = localDate(item.expiresAt)
  return {
    ...item,
    details: [format, item.pageCount ? item.pageCount + ' 页' : '', friendlySize(item.bytes), item.category].filter(Boolean).join(' · '),
    retention: item.favorite ? '长期保留' : expires ? '临时保留至 ' + expires : '',
  }
}

function historyRow(item: HistoryItem) {
  const state = item.state.toLowerCase().replace(/[^a-z]/g, '')
  return {
    ...item,
    title: item.fileName || '打印任务',
    stateText: item.cancelRequested && !['cancelled', 'completed', 'failed'].includes(state)
      ? '已请求取消'
      : historyLabels[state] ?? '状态待 Mac 确认',
    timeText: localDate(item.createdAt),
    mayReprint: item.canReprint !== false && ['completed', 'cancelled', 'failed'].includes(state),
  }
}

function visibleText(path: string): Promise<string> {
  return new Promise((resolve, reject) => wx.getFileSystemManager().readFile({
    filePath: path, encoding: 'utf8',
    success: ({ data }) => resolve(String(data).slice(0, maxTextPreview)),
    fail: () => reject(new Error('微信暂时无法读取文本。')),
  }))
}

function openDocument(path: string, fileType: typeof documentTypes[string]): Promise<void> {
  return new Promise((resolve, reject) => wx.openDocument({
    filePath: path, fileType, showMenu: true,
    success: () => resolve(),
    fail: () => reject(new Error('文件已下载，微信暂时无法打开。')),
  }))
}

function pickedId(event: WechatMiniprogram.CustomEvent): string {
  return String(event.currentTarget.dataset.id ?? '')
}

function combinationLabel(spec: VerifiedSpec): string {
  return [
    spec.paper.replace(/^iso_a4_210x297mm$/, 'A4'),
    spec.mediaType === 'plain' ? '普通纸' : spec.mediaType,
    spec.tray === 'auto' ? '自动进纸' : spec.tray,
    ({ auto: '自动色彩', color: '彩色', mono: '黑白' } as Record<string, string>)[spec.colorMode] ?? spec.colorMode,
    { simplex: '单面', long: '长边双面', short: '短边双面' }[spec.duplex],
    { auto: '自动方向', landscape: '横向', portrait: '纵向' }[spec.orientation],
    spec.scale === 'actual' ? '实际尺寸' : '适合纸张',
    spec.quality === 'normal' ? '标准质量' : spec.quality,
    spec.borderless ? '无边距' : '有边距',
  ].join(' · ')
}

function formatPreviewWarnings(preview: ReprintPreview | BatchPreview): string {
  return preview.warnings.map((value) => typeof value === 'string'
    ? previewWarnings[value] ?? value
    : value.message ?? previewWarnings[value.code] ?? value.code).join(' ')
}

Page({
  data: {
    views,
    view: 'recent' as LibraryView,
    connected: false,
    loaded: false,
    busy: false,
    status: '',
    query: '',
    category: '',
    items: [] as ReturnType<typeof fileRow>[],
    history: [] as ReturnType<typeof historyRow>[],
    nextCursor: '',
    editId: '',
    editName: '',
    editCategory: '',
    rawText: '',
    rawTextTitle: '',
    preview: null as ReprintPreview | null,
    previewImage: '',
    previewPage: 1,
    previewWarning: '',
    pendingPrint: false,
    pendingBatch: false,
    batchMode: false,
    batchSelection: [] as BatchSelectionItem[],
    batchSelectedIds: {} as Record<string, boolean>,
    batchPrinters: [] as BatchPrinter[],
    batchPrinterLabels: ['PDF 导出'],
    batchPrinterIndex: 0,
    batchCombinationLabels: [] as string[],
    batchCombinationIndex: 0,
    batchPreviews: [] as (BatchPreview & { warning: string; viewed: boolean })[],
    batchTotalSheets: 0,
    batchCanSubmit: false,
  },

  onLoad(query?: Record<string, string | undefined>) {
    const fromImport = query?.fromImport === '1'
    const view = views.find((option) => option.id === query?.view)?.id ?? 'recent'
    this.setData({ view: fromImport ? 'recent' : view })
    this.connectLibrary(fromImport)
  },

  onShow() {
    if (!this.data.connected) this.connectLibrary(false)
  },

  connectLibrary(fromImport: boolean) {
    try {
      const device = getCompanion()
      if (!device) {
        this.setData({ status: '配对轻印 Hub 后，即可查看文件和打印历史。' })
        return
      }
      const current: LibrarySession = {
        device, transport: new LocalTransport(device.baseUrl, device), temporaryFiles: new Set<string>(),
        filters: { q: '', category: '' },
      }
      const pending = wx.getStorageSync<PrintIntent | undefined>(printStorageKey(current))
      if (pending?.key && pending.items?.length) current.pendingPrint = pending
      session = current
      this.setData({
        connected: true, status: '', pendingPrint: !!current.pendingPrint, pendingBatch: !!current.pendingPrint?.batch,
      })
      this.getOpenerEventChannel?.()?.once?.(batchImportEvent, (batch: BatchImport) => {
        if (session !== current || batch.hubId !== device.hubId) return
        if (current.pendingPrint) {
          this.setData({ status: '请先处理上一次打印提交，再从文件列表发起新的批量打印。' })
          return
        }
        const files = new Map(batch.files.map((file) => [file.assetId, file]))
        if (files.size < 2 || files.size > 10) return
        this.setData({ batchMode: true })
        this.setBatchSelection([...files.values()])
        void this.refreshBatchPrinters()
      })
      if (!fromImport && !isHttp(current)) void this.loadPage(false)
    } catch (error) {
      this.setData({ status: messageFrom(error) })
    }
  },

  onUnload() {
    const current = session
    session = undefined
    if (!current) return
    const files = wx.getFileSystemManager()
    for (const path of current.temporaryFiles) files.unlink({ filePath: path })
  },

  goConnect() {
    wx.navigateTo({
      url: '/pages/connect/index',
      fail: () => this.setData({ status: '无法打开连接页面，请重试。' }),
    })
  },

  chooseView(event: WechatMiniprogram.CustomEvent) {
    if (this.data.busy) return
    const id = pickedId(event)
    const selected = views.find((view) => view.id === id)
    if (!selected || selected.id === this.data.view) return
    this.setData({
      view: selected.id, loaded: false, nextCursor: '', items: [], history: [], editId: '', rawTextTitle: '', rawText: '',
    })
    void this.loadPage(false)
  },

  editQuery(event: WechatMiniprogram.Input) { this.setData({ query: event.detail.value }) },
  editCategoryFilter(event: WechatMiniprogram.Input) { this.setData({ category: event.detail.value }) },
  search() { void this.loadPage(false) },
  more() { if (this.data.nextCursor) void this.loadPage(true) },
  closeText() { this.setData({ rawTextTitle: '', rawText: '' }) },

  async loadPage(append: boolean) {
    const current = session
    if (!current || this.data.busy) return
    const { view, query, category, nextCursor } = this.data
    this.setData({ busy: true, status: '' })
    try {
      if (!await authorize(current, view === 'history' ? '读取打印历史' : '读取文件列表') || session !== current) return
      const filters = append ? current.filters : { q: query.trim(), category: category.trim() }
      await this.fetchPage(current, view, filters.q, filters.category, append ? nextCursor : '')
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  async fetchPage(current: LibrarySession, view: LibraryView, q: string, category: string, cursor: string) {
    if (view === 'history') {
      const path = pagePath('/print-jobs', { limit: 20, cursor })
      const page = await current.transport.request<LibraryPage<HistoryItem>>(path, undefined, headers(current))
      if (session !== current) return
      this.setData({
        loaded: true, nextCursor: page.nextCursor ?? '',
        history: [...(cursor ? this.data.history : []), ...page.items.map(historyRow)],
      })
      return
    }
    const path = pagePath('/library', { mode: view, q, category, limit: 20, cursor })
    const page = await current.transport.request<LibraryPage<LibraryItem>>(path, undefined, headers(current))
    if (session !== current) return
    current.filters = { q, category }
    this.setData({
      loaded: true, nextCursor: page.nextCursor ?? '',
      items: [...(cursor ? this.data.items : []), ...page.items.map(fileRow)],
    })
  },

  beginEdit(event: WechatMiniprogram.CustomEvent) {
    if (this.data.busy) return
    const item = this.data.items.find(({ assetId }) => assetId === pickedId(event))
    if (item) this.setData({ editId: item.assetId, editName: item.name, editCategory: item.category ?? '', status: '' })
  },
  cancelEdit() { this.setData({ editId: '', editName: '', editCategory: '' }) },
  editAssetName(event: WechatMiniprogram.Input) { this.setData({ editName: event.detail.value }) },
  editAssetCategory(event: WechatMiniprogram.Input) { this.setData({ editCategory: event.detail.value }) },

  async saveEdits() {
    const { editId, editName, editCategory } = this.data
    const name = editName.trim()
    if (!editId) return
    if (!name) {
      this.setData({ status: '请输入文件名称。' })
      return
    }
    await this.changeFile('保存文件信息', async (current) => {
      const updated = await current.transport.request<LibraryItem>(
        '/assets/' + encodeURIComponent(editId), { name, category: editCategory.trim() },
        headers(current), 12000, 'PUT',
      )
      if (session === current) {
        this.applyFileUpdate(updated)
        this.cancelEdit()
        this.setData({ status: '文件信息已保存。' })
      }
    })
  },

  async toggleFavorite(event: WechatMiniprogram.CustomEvent) {
    const item = this.data.items.find(({ assetId }) => assetId === pickedId(event))
    if (!item) return
    const favorite = !item.favorite
    await this.changeFile(favorite ? '收藏文件' : '取消收藏', async (current) => {
      const message = favorite ? '收藏会让此文件长期保留在 Mac 上。' : '取消后，此文件恢复自动清理。'
      if (!await confirm(favorite ? '长期保留此文件' : '取消收藏', message, favorite ? '收藏' : '取消收藏')
        || session !== current) return
      const updated = await current.transport.request<LibraryItem>(
        '/favorites', { assetId: item.assetId, favorite }, headers(current),
      )
      if (session === current) {
        this.applyFileUpdate(updated)
        this.setData({ status: favorite ? '已收藏并长期保留。' : '已取消收藏。' })
      }
    })
  },

  applyFileUpdate(item: LibraryItem) {
    const query = session?.filters.q.toLowerCase() ?? ''
    const category = session?.filters.category.toLowerCase() ?? ''
    const itemCategory = item.category?.toLowerCase() ?? ''
    const remove = (this.data.view === 'favorites' && !item.favorite)
      || (!!category && category !== itemCategory)
      || (!!query && !item.name.toLowerCase().includes(query) && !itemCategory.includes(query))
    const items = this.data.items.flatMap((old) => old.assetId !== item.assetId ? [old] : remove ? [] : [fileRow(item)])
    this.setData({ items })
  },

  async deleteFile(event: WechatMiniprogram.CustomEvent) {
    const item = this.data.items.find(({ assetId }) => assetId === pickedId(event))
    if (!item) return
    await this.changeFile('删除文件', async (current) => {
      if (!await confirm('从 Mac 删除文件', '删除「' + item.name + '」后无法从轻印恢复。', '删除') || session !== current) return
      await current.transport.request(
        '/assets/' + encodeURIComponent(item.assetId), undefined, headers(current), 12000, 'DELETE',
      )
      if (session === current) {
        this.setData({ items: this.data.items.filter(({ assetId }) => assetId !== item.assetId), status: '文件已删除。' })
        if (item.assetId === this.data.editId) this.cancelEdit()
        if (this.data.batchSelectedIds[item.assetId]) {
          this.setBatchSelection(this.data.batchSelection.filter(({ assetId }) => assetId !== item.assetId))
        }
      }
    })
  },

  async changeFile(action: string, perform: (current: LibrarySession) => Promise<void>) {
    const current = session
    if (!current || this.data.busy) return
    this.setData({ busy: true, status: '' })
    try {
      if (await authorize(current, action) && session === current) await perform(current)
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  async openFile(event: WechatMiniprogram.CustomEvent) {
    const item = this.data.items.find(({ assetId }) => assetId === pickedId(event))
    if (!item) return
    await this.changeFile('打开文件', async (current) => {
      if (item.mime === 'text/plain' && item.bytes > maxTextPreview) {
        throw new Error('此 TXT 超过可预览的 1 MB。请在 Mac 上查看源文件。')
      }
      const path = await this.download(current, item.assetId, '/download')
      if (!path) return
      if (item.mime.startsWith('image/')) {
        wx.previewImage({ urls: [path], current: path })
      } else if (item.mime === 'text/plain') {
        const rawText = await visibleText(path)
        if (session === current) this.setData({ rawText, rawTextTitle: item.name })
      } else if (documentTypes[item.mime]) {
        await openDocument(path, documentTypes[item.mime])
      } else {
        throw new Error('微信无法打开此格式。请在 Mac 上查看源文件。')
      }
    })
  },

  async download(current: LibrarySession, assetId: string, suffix: string) {
    const path = await current.transport.download('/assets/' + encodeURIComponent(assetId) + suffix, {
      cleartextOnce: isHttp(current),
    })
    if (session !== current) {
      wx.getFileSystemManager().unlink({ filePath: path })
      return undefined
    }
    current.temporaryFiles.add(path)
    return path
  },

  async prepareReprint(event: WechatMiniprogram.CustomEvent) {
    const job = this.data.history.find(({ jobId }) => jobId === pickedId(event))
    if (!job?.mayReprint || session?.pendingPrint) return
    await this.changeFile('生成重打预览', async (current) => {
      const preview = await current.transport.request<ReprintPreview>(
        '/print-jobs/' + encodeURIComponent(job.jobId) + '/reprint', {}, headers(current), 60000,
      )
      if (session !== current) return
      this.setData({ preview, previewImage: '', previewPage: 1, previewWarning: formatPreviewWarnings(preview) })
      await this.loadPreviewImage(current, preview, 1)
    })
  },

  closePreview() {
    if (!this.data.busy) this.setData({ preview: null, previewImage: '', previewPage: 1, previewWarning: '' })
  },
  previousPreview() { void this.previewPageAt(this.data.previewPage - 1) },
  nextPreview() { void this.previewPageAt(this.data.previewPage + 1) },
  retryPreview() { void this.previewPageAt(this.data.previewPage) },
  enlargePreview() {
    const path = this.data.previewImage
    if (path) wx.previewImage({ current: path, urls: [path] })
  },

  async previewPageAt(page: number) {
    const preview = this.data.preview
    if (!preview || page < 1 || page > preview.readyPageCount) return
    await this.changeFile('查看重打预览', (current) => this.loadPreviewImage(current, preview, page))
  },

  async loadPreviewImage(current: LibrarySession, preview: ReprintPreview, page: number) {
    const path = await this.download(current, preview.readyAssetId, '/pages/' + page + '?size=preview')
    if (!path || this.data.preview?.previewId !== preview.previewId) return
    const oldPath = this.data.previewImage
    this.setData({ previewImage: path, previewPage: page })
    if (oldPath && oldPath !== path) {
      wx.getFileSystemManager().unlink({ filePath: oldPath })
      current.temporaryFiles.delete(oldPath)
    }
  },

  async submitReprint() {
    const preview = this.data.preview
    if (!preview || !this.data.previewImage) return
    await this.confirmPrint({
      batch: false, items: [{ previewId: preview.previewId, mediaConfirmed: preview.mediaConfirmationRequired }],
      printerId: preview.printerId, totalSheets: preview.totalSheets,
    })
  },

  async retryConfirmedPrint() {
    if (session?.pendingPrint) await this.confirmPrint(session.pendingPrint)
  },

  async confirmPrint(order: Omit<PrintIntent, 'key'>) {
    const current = session
    if (!current || this.data.busy) return
    const pending = current.pendingPrint
    const intent = pending ?? order
    const action = intent.batch ? '批量打印' : '重打'
    this.setData({ busy: true, status: '' })
    try {
      checkTransport(current)
      const notice = [
        '打印机 ' + intent.printerId + '，预计用纸 ' + intent.totalSheets + ' 张。',
        intent.items.some(({ mediaConfirmed }) => mediaConfirmed) ? '请确认已装入正确纸型和介质。' : '',
        pending ? '将用同一确认编号查询或重试提交。' : '确认后将提交到 Mac 打印队列。',
        isHttp(current) ? '本次允许通过可信家庭网络 HTTP 明文传输。' : '',
      ].join('')
      if (!await confirm(pending ? '重试同一次提交' : '确认' + action, notice, pending ? '重试' : '确认提交')
        || session !== current) return
      const saved: PrintIntent = pending ?? { ...order, key: await newPrintKey() }
      if (session !== current) return
      wx.setStorageSync(printStorageKey(current), saved)
      current.pendingPrint = saved
      this.setData({ pendingPrint: true, pendingBatch: saved.batch })
      const requestHeaders = { ...headers(current), 'Idempotency-Key': saved.key }
      const jobs = saved.batch
        ? (await current.transport.request<{ jobs: PrintJob[] }>('/print-batches', { items: saved.items }, requestHeaders)).jobs
        : [await current.transport.request<PrintJob>('/print-jobs', saved.items[0], requestHeaders)]
      this.clearPendingPrint(current)
      if (session === current) {
        const newJobs = jobs.map(historyRow)
        const ids = new Set(jobs.map(({ jobId }) => jobId))
        this.setData({
          preview: null, previewPage: 1, previewWarning: '', previewImage: '', batchPreviews: [], batchCanSubmit: false,
          history: [...newJobs, ...this.data.history.filter(({ jobId }) => !ids.has(jobId))],
          status: saved.batch ? '批量提交已创建 ' + jobs.length + ' 个任务。' : '重打任务已创建。' + newJobs[0].stateText,
        })
      }
    } catch (error) {
      if (session !== current) return
      if (error instanceof HubError && error.code === 'PREVIEW_EXPIRED' && current.pendingPrint) {
        this.clearPendingPrint(current)
        this.setData({ preview: null, previewImage: '', previewPage: 1, previewWarning: '', batchPreviews: [], batchCanSubmit: false })
      }
      this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  clearPendingPrint(current: LibrarySession) {
    wx.removeStorageSync(printStorageKey(current))
    current.pendingPrint = undefined
    if (session === current) this.setData({ pendingPrint: false, pendingBatch: false })
  },

  toggleBatch() {
    if (this.data.busy || session?.pendingPrint) return
    const batchMode = !this.data.batchMode
    this.setData({ batchMode })
    if (batchMode) void this.refreshBatchPrinters()
    else this.setBatchSelection([])
  },

  async refreshBatchPrinters() {
    await this.changeFile('读取可用打印机', async (current) => {
      const { printers } = await current.transport.request<{ printers: Printer[] }>('/printers', undefined, headers(current))
      if (session !== current) return
      const batchPrinters = printers.map((printer) => ({
        ...printer, printCombinations: [...(printer.verifiedCombinations ?? []), ...(printer.automaticCombinations ?? [])].filter(({ spec }) =>
          !['photo-l', 'oe_photo-l_3.5x5in'].includes(spec.paper.toLowerCase())),
      })).filter(({ capVersion, printCombinations }) => !!capVersion && capVersion !== 'unverified' && printCombinations.length > 0)
      this.setData({ batchPrinters, batchPrinterLabels: ['PDF 导出', ...batchPrinters.map(({ displayName }) => displayName)] })
      this.setBatchPrinter(0)
    })
  },

  chooseBatchPrinter(event: WechatMiniprogram.PickerChange) { this.setBatchPrinter(Number(event.detail.value)) },

  setBatchPrinter(index: number) {
    this.setData({
      batchPrinterIndex: index, batchCombinationIndex: 0,
      batchCombinationLabels: this.data.batchPrinters[index - 1]?.printCombinations.map(({ spec }) => combinationLabel(spec)) ?? [],
      batchPreviews: [], batchCanSubmit: false,
    })
  },

  chooseBatchCombination(event: WechatMiniprogram.PickerChange) {
    this.setData({ batchCombinationIndex: Number(event.detail.value), batchPreviews: [], batchCanSubmit: false })
  },

  selectBatchFile(event: WechatMiniprogram.CustomEvent) {
    if (this.data.busy || session?.pendingPrint) return
    const id = pickedId(event)
    const { batchSelection } = this.data
    if (this.data.batchSelectedIds[id]) {
      this.setBatchSelection(batchSelection.filter(({ assetId }) => assetId !== id))
      return
    }
    const item = this.data.items.find(({ assetId }) => assetId === id)
    if (item?.pageCount && ['application/pdf', 'image/jpeg', 'image/png', 'image/webp'].includes(item.mime)) {
      if (batchSelection.length >= 10) {
        this.setData({ status: '每批最多选择 10 个文件。' })
        return
      }
      this.setBatchSelection([...batchSelection, item])
    }
  },

  moveBatchFile(event: WechatMiniprogram.CustomEvent) {
    if (this.data.busy || session?.pendingPrint) return
    const selection = [...this.data.batchSelection]
    const index = selection.findIndex(({ assetId }) => assetId === pickedId(event))
    const target = index + Number(event.currentTarget.dataset.step)
    if (index < 0 || target < 0 || target >= selection.length) return
    const [item] = selection.splice(index, 1)
    selection.splice(target, 0, item)
    this.setBatchSelection(selection)
  },

  dropBatchFile(event: WechatMiniprogram.CustomEvent) {
    if (!this.data.busy && !session?.pendingPrint) {
      this.setBatchSelection(this.data.batchSelection.filter(({ assetId }) => assetId !== pickedId(event)))
    }
  },

  setBatchSelection(selection: BatchSelectionItem[]) {
    this.setData({
      batchSelection: selection, batchSelectedIds: Object.fromEntries(selection.map(({ assetId }) => [assetId, true])),
      batchPreviews: [], batchCanSubmit: false,
    })
  },

  async prepareBatch() {
    const { batchSelection, batchPrinters, batchPrinterIndex, batchCombinationIndex } = this.data
    if (batchSelection.length < 2 || session?.pendingPrint) return
    const printer = batchPrinters[batchPrinterIndex - 1]
    const combination = printer?.printCombinations[batchCombinationIndex]?.spec
    if (printer && !combination) return
    const spec: PrintSpec = {
      ...(combination ?? exportSpec), ...(printer ? { printerId: printer.id } : {}),
      copies: 1, collate: true, pageRange: 'all', pageOrder: 'asc', nUp: 1, marginMm: [5, 5, 5, 5],
    }
    await this.changeFile('生成批量预览', async (current) => {
      const { previews } = await current.transport.request<{ previews: BatchPreview[] }>('/print-batches/previews', {
        assetIds: batchSelection.map(({ assetId }) => assetId), spec, ...(printer ? { capVersion: printer.capVersion } : {}),
      }, headers(current), 90000)
      if (session !== current) return
      this.setData({
        batchPreviews: previews.map((preview) => ({ ...preview, viewed: false, warning: formatPreviewWarnings(preview) })),
        batchTotalSheets: previews.reduce((total, preview) => total + preview.totalSheets, 0),
        batchCanSubmit: false,
      })
    })
  },

  async openBatchPreview(event: WechatMiniprogram.CustomEvent) {
    const preview = this.data.batchPreviews.find(({ previewId }) => previewId === pickedId(event))
    if (!preview) return
    await this.changeFile('查看批量 PDF', async (current) => {
      const path = await this.download(current, preview.readyAssetId, '/download')
      if (!path) return
      await openDocument(path, 'pdf')
      if (session !== current) return
      const previews = this.data.batchPreviews.map((record) =>
        record.previewId === preview.previewId ? { ...record, viewed: true } : record)
      this.setData({ batchPreviews: previews, batchCanSubmit: previews.length > 1 && previews.every(({ viewed, printerId }) => viewed && !!printerId) })
    })
  },

  async submitBatch() {
    const { batchPreviews, batchCanSubmit, batchTotalSheets } = this.data
    const printerId = batchPreviews[0]?.printerId
    if (!batchCanSubmit || !printerId || session?.pendingPrint) return
    await this.confirmPrint({
      batch: true, items: batchPreviews.map(({ previewId, mediaConfirmationRequired }) =>
        ({ previewId, mediaConfirmed: mediaConfirmationRequired })),
      printerId, totalSheets: batchTotalSheets,
    })
  },
})

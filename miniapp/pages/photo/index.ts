import { Companion, confirm, getCompanion } from '../../services/connection'
import { PhotoAdjustment, PhotoOperation, PhotoOutput, PhotoPaper, PhotoPreset, PhotoPresets, PhotoRecipe, PhotoResult, PhotoTask } from '../../services/photo'
import { ChosenFile, HubError, LocalTransport, messageFrom } from '../../services/transport'
import { fileAccessFailure } from '../../services/file-access'
import { privacyPromptActions, privacyPromptData, releasePrivacyPrompt } from '../../services/privacy'

interface ActiveTask {
  id: string
  headers?: Record<string, string>
  request?: object
}

interface SelectedPhoto extends ChosenFile {
  id: number
  canvasWidth: number
  assetId?: string
  draft?: PhotoDraft
}

interface PhotoSession {
  device: Companion
  transport: LocalTransport
  visible: boolean
  photos: SelectedPhoto[]
  nextPhotoId: number
  defaultPaperIndex: number
  source?: SelectedPhoto
  active?: ActiveTask
  timer?: ReturnType<typeof setTimeout>
  upload?: WechatMiniprogram.UploadTask
  temporaryFiles: Set<string>
}

const photoLimit = 10
const maxPhotoSize = 50 * 1024 * 1024
const photoExtension = /\.(jpe?g|png|webp)$/i
const cleartextHeaders = { 'X-PrintStudio-Allow-Cleartext': 'once' }
const units = ['mm', 'px'] as const
const formats = ['jpeg', 'png'] as const
const resizeModes = ['fit', 'fill', 'stretch'] as const
const orientations = ['auto', 'portrait', 'landscape'] as const
const actions: Record<PhotoOperation, string> = { render: '生成照片', layout: '生成相纸排版', matting: '提取人像蒙版' }
const finished: Record<PhotoOperation, string> = {
  render: '照片已生成。可以预览、保存或排版。',
  layout: '排版已生成。请核对纸型和裁切线。',
  matting: '人像蒙版已生成。开启蒙版并选底色后，生成照片即可换底。',
}
const warnings: Record<string, string> = {
  PHOTO_LOW_DPI: '有效分辨率较低，请检查成品清晰度或缩小打印尺寸。',
  LOW_EFFECTIVE_DPI: '原图已放大，请检查成品清晰度。',
  PHOTO_CUT_MARKS_TOO_CLOSE: '边距或间距不足，部分裁切线无法放置。',
  MATTING_LOW_SEPARATION: '人像和背景的区分度较低，请检查边缘或换用另一张照片。',
}
const backgrounds = [
  { label: '默认', value: '' },
  { label: '白色', value: '#FFFFFF' },
  { label: '蓝色', value: '#438EDB' },
  { label: '红色', value: '#D9001B' },
  { label: '浅蓝', value: '#B2D8F3' },
  { label: '灰色', value: '#D8D8D8' },
  { label: '自定义', value: 'custom' },
]
const adjustmentNames: { field: PhotoAdjustment; label: string }[] = [
  { field: 'brightness', label: '亮度' },
  { field: 'contrast', label: '对比度' },
  { field: 'saturation', label: '饱和度' },
  { field: 'sharpness', label: '锐度' },
]
const neutralAdjustments = { brightness: 100, contrast: 100, saturation: 100, sharpness: 100 }
const fullCrop = [0, 0, 100, 100]

function newPhotoDraft(paperIndex: number) {
  return {
    crop: [...fullCrop],
    showCrop: false,
    rotation: 0,
    flip: false,
    showAdjustments: false,
    adjustment: { ...neutralAdjustments },
    presetIndex: 0,
    paperIndex,
    maskAssetId: '',
    useMask: false,
    maskWarnings: '',
    backgroundIndex: 0,
    customBackground: '#FFFFFF',
    output: { width: '25', height: '35', dpi: '300', maxKB: '' },
    unitIndex: 0,
    formatIndex: 0,
    resizeIndex: 0,
    renderResult: null as PhotoResult | null,
    renderInfo: '',
    renderWarnings: '',
    renderPreview: '',
    renderNeedsUpdate: false,
    layout: { width: '25', height: '35', count: '4', top: '3', right: '3', bottom: '3', left: '3', gap: '2' },
    orientationIndex: 0,
    rotatePhotos: true,
    cutMarks: true,
    layoutResult: null as PhotoResult | null,
    layoutInfo: '',
    layoutWarnings: '',
    layoutPreview: '',
  }
}

type PhotoDraft = ReturnType<typeof newPhotoDraft>

const draftFields = Object.keys(newPhotoDraft(0)) as (keyof PhotoDraft)[]

function copyPhotoDraft(data: PhotoDraft): PhotoDraft {
  const draft = Object.fromEntries(draftFields.map((key) => [key, data[key]])) as PhotoDraft
  return {
    ...draft,
    crop: [...draft.crop],
    adjustment: { ...draft.adjustment },
    output: { ...draft.output },
    layout: { ...draft.layout },
  }
}

function readPhoto(file: ChosenFile): Promise<Omit<SelectedPhoto, 'id'> | undefined> {
  if (!Number.isFinite(file.size) || file.size <= 0 || file.size > maxPhotoSize) return Promise.resolve(undefined)
  return new Promise((resolve) => {
    wx.getImageInfo({
      src: file.path,
      success: ({ width, height, type, orientation }) => {
        const reported = type?.toLowerCase() || photoExtension.exec(file.name || file.path)?.[1].toLowerCase()
        if (!reported || !/^(jpe?g|png|webp)$/.test(reported) || !Number.isFinite(width + height) || width <= 0 || height <= 0) {
          resolve(undefined)
          return
        }
        const extension = reported === 'jpeg' ? 'jpg' : reported
        const supplied = photoExtension.exec(file.name)?.[1].toLowerCase()
        const name = supplied === extension || (supplied === 'jpeg' && extension === 'jpg')
          ? file.name : (file.name.replace(/\.[^./\\]+$/, '') || '照片') + '.' + extension
        const aspect = /^(left|right)/.test(orientation) ? height / width : width / height
        resolve({
          ...file,
          name,
          canvasWidth: Math.max(160, Math.min(560, Math.round(500 * aspect))),
        })
      },
      fail: () => resolve(undefined),
    })
  })
}

let session: PhotoSession | undefined

function clearTimer(current: PhotoSession): void {
  if (current.timer !== undefined) clearTimeout(current.timer)
  current.timer = undefined
}

function onHttp(current: PhotoSession): boolean {
  return current.device.baseUrl.startsWith('http://')
}

function authorize(current: PhotoSession, action: string): Promise<boolean> {
  if (!onHttp(current)) return Promise.resolve(true)
  if (!current.device.httpAccepted) {
    return Promise.reject(new HubError('INSECURE_TRANSPORT', '请返回首页，重新确认可信局域网连接。'))
  }
  return confirm(
    '敏感照片明文传输',
    action + ' 请优先使用可信 HTTPS。是否允许本次通过可信家庭网络 HTTP 明文传输？',
    '本次允许',
  )
}

function numberField(value: string, label: string, min: number, max: number, integer = false): number {
  const number = Number(value)
  if (!value.trim() || !Number.isFinite(number) || number < min || number > max || (integer && !Number.isInteger(number))) {
    throw new Error(label + '须为 ' + min + ' 至 ' + max + ' 之间的' + (integer ? '整数。' : '数字。'))
  }
  return number
}

function resultWarnings(result: PhotoResult): string {
  return result.warnings.map((code) => warnings[code] ?? code).join(' ')
}

Page({
  data: {
    ...privacyPromptData,
    ...newPhotoDraft(0),
    connected: false,
    loadingPresets: false,
    presetsLoaded: false,
    status: '',
    busy: false,
    uploadProgress: -1,
    taskCanCancel: false,
    taskCancelBusy: false,
    taskLabel: '',
    photoLimit,
    photoQueue: [] as Pick<SelectedPhoto, 'id' | 'path' | 'name'>[],
    activePhotoId: 0,
    localPhotoPath: '',
    localPhotoName: '',
    canvasWidth: 480,
    adjustmentNames,
    presets: [] as PhotoPreset[],
    presetLabels: ['自定义'],
    paperSizes: [] as PhotoPaper[],
    paperLabels: [] as string[],
    mattingAvailable: false,
    backgrounds,
    unitLabels: ['毫米（mm）', '像素（px）'],
    formatLabels: ['JPG', 'PNG'],
    resizeLabels: ['适合（完整保留）', '填充（裁切）', '拉伸（改变比例）'],
    outputEstimate: '',
    orientationLabels: ['自动', '纵向', '横向'],
  },

  ...privacyPromptActions,

  onLoad() {
    try {
      const device = getCompanion()
      if (!device) {
        this.setData({ status: '请先返回首页连接并配对 Mac。' })
        return
      }
      session = {
        device,
        transport: new LocalTransport(device.baseUrl, device),
        visible: false,
        photos: [],
        nextPhotoId: 0,
        defaultPaperIndex: 0,
        temporaryFiles: new Set<string>(),
      }
      this.setData({ connected: true })
      this.updateEstimate()
      void this.loadPresets()
    } catch (error) {
      this.setData({ status: messageFrom(error) })
    }
  },

  onShow() {
    if (!session) return
    session.visible = true
    if (session.active) void this.pollTask()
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
    const files = wx.getFileSystemManager()
    for (const path of current.temporaryFiles) files.unlink({ filePath: path })
  },

  async loadPresets() {
    const current = session
    if (!current || this.data.loadingPresets) return
    this.setData({ loadingPresets: true, status: '' })
    try {
      const result = await current.transport.request<PhotoPresets>('/photo/presets')
      if (session !== current) return
      current.defaultPaperIndex = Math.max(0, result.paperSizes.findIndex((paper) => paper.id === '4r-inch'))
      this.setData({
        presets: result.presets,
        presetLabels: ['自定义', ...result.presets.map((preset) => preset.label + ' · ' + preset.widthMm + ' × ' + preset.heightMm + ' mm')],
        paperSizes: result.paperSizes,
        paperLabels: result.paperSizes.map((paper) => paper.label + ' · ' + paper.widthMm + ' × ' + paper.heightMm + ' mm'),
        paperIndex: current.defaultPaperIndex,
        mattingAvailable: result.mattingAvailable,
        presetsLoaded: true,
      })
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ loadingPresets: false })
    }
  },

  dismissStatus() { this.setData({ status: '' }) },

  choosePhoto() { this.choosePhotos('media') },

  chooseChatPhoto() { this.choosePhotos('chat') },

  choosePhotos(source: 'media' | 'chat') {
    const current = session
    if (!current || this.data.busy) return
    const remaining = photoLimit - current.photos.length
    if (remaining <= 0) return
    this.setData({ busy: true, status: '' })
    const success = (files: ChosenFile[]) => {
      if (session === current) void this.addPhotos(current, files)
    }
    const fail = (error: { errMsg: string }) => {
      if (session !== current) return
      this.showPickerError(error, source)
      this.setData({ busy: false })
    }
    if (source === 'chat') {
      wx.chooseMessageFile({ count: remaining, type: 'image', success: ({ tempFiles }) => success(tempFiles), fail })
    } else {
      wx.chooseMedia({
        count: Math.min(9, remaining),
        mediaType: ['image'],
        sourceType: ['album', 'camera'],
        sizeType: ['original'],
        success: ({ tempFiles }) => success(tempFiles.map((file) => ({ path: file.tempFilePath, name: '', size: file.size }))),
        fail,
      })
    }
  },

  showPickerError(error: { errMsg: string }, source: 'chat' | 'media' | 'save') {
    const failure = fileAccessFailure(error, source)
    if (failure) this.setData({ status: failure.message })
  },

  async addPhotos(current: PhotoSession, selected: ChosenFile[]) {
    try {
      const photos = [...current.photos]
      for (const file of selected) {
        if (photos.length >= photoLimit) break
        if (photos.some((photo) => photo.path === file.path)) continue
        const photo = await readPhoto(file)
        if (session !== current) return
        if (photo) photos.push({ ...photo, id: ++current.nextPhotoId })
      }
      const count = photos.length - current.photos.length
      current.photos = photos
      this.showPhotoQueue(current)
      if (!current.source && photos[0]) this.showPhoto(current, photos[0])
      if (count < selected.length) {
        const skipped = '已略过重复、无法读取、格式不支持或超过 50 MB 的照片。'
        this.setData({ status: count ? '已添加 ' + count + ' 张。' + skipped : skipped })
      }
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  showPhotoQueue(current: PhotoSession) {
    this.setData({ photoQueue: current.photos.map(({ id, path, name }) => ({ id, path, name })) })
  },

  showPhoto(current: PhotoSession, next?: SelectedPhoto) {
    const previous = current.source
    if (previous === next) return
    if (previous && current.photos.includes(previous)) previous.draft = copyPhotoDraft(this.data)
    current.source = next
    this.setData({
      ...(next?.draft ? copyPhotoDraft(next.draft) : newPhotoDraft(current.defaultPaperIndex)),
      activePhotoId: next?.id ?? 0,
      localPhotoPath: next?.path ?? '',
      localPhotoName: next?.name ?? '',
      canvasWidth: next?.canvasWidth ?? 480,
      status: '',
    })
    this.updateEstimate()
  },

  switchPhoto(event: WechatMiniprogram.TouchEvent) {
    const current = session
    if (!current || this.data.busy) return
    const next = current.photos.find((photo) => photo.id === Number(event.currentTarget.dataset.id))
    if (next) this.showPhoto(current, next)
  },

  async removePhoto() {
    const current = session
    const photo = current?.source
    if (!current || !photo || this.data.busy) return
    const accepted = await confirm('移除此照片？', '该照片的编辑设置会从本次工作台移除。', '移除')
    if (!accepted || session !== current || current.source !== photo || this.data.busy) return
    for (const path of [this.data.renderPreview, this.data.layoutPreview]) {
      if (current.temporaryFiles.delete(path)) wx.getFileSystemManager().unlink({ filePath: path })
    }
    const index = current.photos.indexOf(photo)
    current.photos.splice(index, 1)
    this.showPhotoQueue(current)
    this.showPhoto(current, current.photos[Math.min(index, current.photos.length - 1)])
  },

  choosePreset(event: WechatMiniprogram.PickerChange) {
    const presetIndex = Number(event.detail.value)
    const preset = this.data.presets[presetIndex - 1]
    this.setData({ presetIndex })
    if (!preset) return
    this.setData({
      unitIndex: 0,
      'output.width': String(preset.widthMm),
      'output.height': String(preset.heightMm),
      'output.dpi': String(preset.dpi),
      resizeIndex: 1,
    })
    this.outputChanged()
  },

  chooseUnit(event: WechatMiniprogram.PickerChange) {
    const unitIndex = Number(event.detail.value)
    if (unitIndex === this.data.unitIndex) return
    const { width, height, dpi } = this.data.output
    const convert = (value: string) => {
      const dimension = unitIndex === 1 ? Number(value) * Number(dpi) / 25.4 : Number(value) * 25.4 / Number(dpi)
      if (!Number.isFinite(dimension) || dimension <= 0) return ''
      return String(unitIndex === 1 ? Math.round(dimension) : Math.round(dimension * 1000) / 1000)
    }
    this.setData({ unitIndex, presetIndex: 0, 'output.width': convert(width), 'output.height': convert(height) })
    this.outputChanged()
  },

  editOutput(event: WechatMiniprogram.Input) {
    const field = event.currentTarget.dataset.field
    this.setData({ ['output.' + field]: event.detail.value, ...(field === 'maxKB' ? {} : { presetIndex: 0 }) })
    this.outputChanged()
  },

  chooseFormat(event: WechatMiniprogram.PickerChange) {
    this.setData({ formatIndex: Number(event.detail.value) })
    this.outputChanged()
  },

  chooseResizeMode(event: WechatMiniprogram.PickerChange) {
    this.setData({ resizeIndex: Number(event.detail.value) })
    this.outputChanged()
  },

  outputChanged() {
    this.updateEstimate()
    this.markRenderChanged()
  },

  updateEstimate() {
    const { width, height, dpi } = this.data.output
    const dimensions = [Number(width), Number(height), Number(dpi)]
    let outputEstimate = ''
    if (dimensions.every((value) => Number.isFinite(value) && value > 0)) {
      const [w, h, resolution] = dimensions
      const pixels = (value: number) => Math.round(value * resolution / 25.4)
      const mm = (value: number) => Math.round(value * 25.4 / resolution * 100) / 100
      outputEstimate = this.data.unitIndex === 0
        ? '约 ' + pixels(w) + ' × ' + pixels(h) + ' px'
        : '约 ' + mm(w) + ' × ' + mm(h) + ' mm'
    }
    this.setData({ outputEstimate })
  },

  markRenderChanged() {
    if (this.data.renderResult && !this.data.renderNeedsUpdate) {
      this.setData({ renderNeedsUpdate: true, layoutResult: null, layoutPreview: '' })
    }
  },

  toggleCrop() { this.setData({ showCrop: !this.data.showCrop }) },
  resetCrop() { this.setData({ crop: [...fullCrop] }); this.markRenderChanged() },

  changeCrop(event: WechatMiniprogram.SliderChange) {
    const crop = [...this.data.crop]
    crop[Number(event.currentTarget.dataset.edge)] = event.detail.value
    this.setData({ crop })
    this.markRenderChanged()
  },

  rotatePhoto() {
    this.setData({ rotation: (this.data.rotation + 90) % 360 })
    this.markRenderChanged()
  },

  editRotation(event: WechatMiniprogram.Input) {
    const degrees = Number(event.detail.value)
    if (Number.isFinite(degrees)) {
      this.setData({ rotation: Math.min(360, Math.max(0, degrees)) })
      this.markRenderChanged()
    }
  },

  toggleFlip(event: WechatMiniprogram.SwitchChange) {
    this.setData({ flip: event.detail.value })
    this.markRenderChanged()
  },

  toggleAdjustments() { this.setData({ showAdjustments: !this.data.showAdjustments }) },
  resetAdjustments() { this.setData({ adjustment: { ...neutralAdjustments } }); this.markRenderChanged() },

  editAdjustment(event: WechatMiniprogram.SliderChange) {
    this.setData({ ['adjustment.' + event.currentTarget.dataset.field]: event.detail.value })
    this.markRenderChanged()
  },

  chooseBackground(event: WechatMiniprogram.PickerChange) {
    this.setData({ backgroundIndex: Number(event.detail.value) })
    this.markRenderChanged()
  },

  editBackground(event: WechatMiniprogram.Input) {
    this.setData({ customBackground: event.detail.value })
    this.markRenderChanged()
  },

  toggleMask(event: WechatMiniprogram.SwitchChange) {
    this.setData({ useMask: event.detail.value })
    this.markRenderChanged()
  },

  choosePaper(event: WechatMiniprogram.PickerChange) {
    this.setData({ paperIndex: Number(event.detail.value) })
    this.clearLayout()
  },

  editLayout(event: WechatMiniprogram.Input) {
    this.setData({ ['layout.' + event.currentTarget.dataset.field]: event.detail.value })
    this.clearLayout()
  },

  chooseOrientation(event: WechatMiniprogram.PickerChange) {
    this.setData({ orientationIndex: Number(event.detail.value) })
    this.clearLayout()
  },

  togglePhotoRotation(event: WechatMiniprogram.SwitchChange) {
    this.setData({ rotatePhotos: event.detail.value })
    this.clearLayout()
  },

  toggleCutMarks(event: WechatMiniprogram.SwitchChange) {
    this.setData({ cutMarks: event.detail.value })
    this.clearLayout()
  },

  clearLayout() {
    if (this.data.layoutResult) this.setData({ layoutResult: null, layoutPreview: '' })
  },

  async renderPhoto() {
    if (this.data.busy) return
    try {
      const { output, unitIndex, formatIndex, crop, rotation, flip, resizeIndex, adjustment, backgroundIndex, useMask, maskAssetId } = this.data
      const unit = units[unitIndex]
      const format = formats[formatIndex]
      const outputSpec: PhotoOutput = {
        unit,
        format,
        width: numberField(output.width, '宽度', unit === 'px' ? 1 : 0.001, unit === 'px' ? 16000 : 1000, unit === 'px'),
        height: numberField(output.height, '高度', unit === 'px' ? 1 : 0.001, unit === 'px' ? 16000 : 1000, unit === 'px'),
        dpi: numberField(output.dpi, 'DPI', 36, 1200, true),
      }
      if (format === 'jpeg' && output.maxKB.trim()) outputSpec.maxKB = numberField(output.maxKB, '文件大小上限', 1, 51200, true)
      const selectedBackground = backgrounds[backgroundIndex].value
      const background = selectedBackground === 'custom' ? this.data.customBackground.trim() : selectedBackground
      if (selectedBackground && !/^#[0-9a-f]{6}$/i.test(background)) throw new Error('请输入 #RRGGBB 格式的颜色。')
      const [left, top, right, bottom] = crop
      const recipe: PhotoRecipe = {
        recipeVersion: 1,
        cropNormalized: [left / 100, top / 100, (right - left) / 100, (bottom - top) / 100],
        rotation,
        flip,
        resizeMode: resizeModes[resizeIndex],
        ...(background ? { background } : {}),
        adjustments: {
          brightness: adjustment.brightness / 100,
          contrast: adjustment.contrast / 100,
          saturation: adjustment.saturation / 100,
          sharpness: adjustment.sharpness / 100,
        },
        outputSpec,
      }
      await this.startTask('render', { recipe, ...(useMask && maskAssetId ? { maskAssetId } : {}) })
    } catch (error) {
      this.setData({ status: messageFrom(error) })
    }
  },

  generateMask() {
    if (this.data.mattingAvailable) void this.startTask('matting', {})
  },

  async makeLayout() {
    const { renderResult, renderNeedsUpdate, layout, paperSizes, paperIndex } = this.data
    if (this.data.busy || !renderResult || renderNeedsUpdate || !paperSizes[paperIndex]) return
    try {
      await this.startTask('layout', {
        assetId: renderResult.assetId,
        paper: paperSizes[paperIndex].id,
        photoWidthMm: numberField(layout.width, '单张宽度', 0.001, 400),
        photoHeightMm: numberField(layout.height, '单张高度', 0.001, 400),
        count: numberField(layout.count, '张数', 1, 99, true),
        marginMm: [
          numberField(layout.top, '上边距', 0, 297),
          numberField(layout.right, '右边距', 0, 297),
          numberField(layout.bottom, '下边距', 0, 297),
          numberField(layout.left, '左边距', 0, 297),
        ],
        gapMm: numberField(layout.gap, '间距', 0, 297),
        orientation: orientations[this.data.orientationIndex],
        rotatePhotos: this.data.rotatePhotos,
        cutMarks: this.data.cutMarks,
      })
    } catch (error) {
      this.setData({ status: messageFrom(error) })
    }
  },

  async startTask(operation: PhotoOperation, payload: WechatMiniprogram.IAnyObject) {
    const current = session
    const source = current?.source
    if (!current || !source || this.data.busy || !this.data.presetsLoaded) return
    this.setData({ busy: true, status: '', taskLabel: '' })
    try {
      if (operation !== 'layout' && !source.assetId) {
        if (!await authorize(current, '上传原图到 Mac。') || session !== current) return
        this.setData({ uploadProgress: 0, taskLabel: '正在上传原图…' })
        const upload = current.transport.upload(source, { sensitive: true, cleartextOnce: onHttp(current) }, (progress) => {
          if (session === current) this.setData({ uploadProgress: progress })
        })
        current.upload = upload.task
        const asset = await upload.result
        if (session !== current) return
        source.assetId = asset.assetId
        current.upload = undefined
        this.setData({ uploadProgress: -1, taskLabel: '' })
      }
      if (!await authorize(current, actions[operation] + '并查询进度。') || session !== current) return
      const headers = onHttp(current) ? cleartextHeaders : undefined
      const task = await current.transport.request<PhotoTask>('/photo/' + operation, {
        ...payload,
        ...(operation === 'layout' ? {} : { sourceAssetId: source.assetId }),
      }, headers)
      if (session !== current) return
      current.active = { id: task.taskId, headers }
      this.updateTask(task)
      this.schedulePoll()
    } catch (error) {
      if (session === current) {
        if (operation !== 'layout' && error instanceof HubError && [404, 410].includes(error.status)) {
          source.assetId = undefined
          this.setData({ maskAssetId: '', useMask: false, maskWarnings: '' })
        }
        this.setData({ status: messageFrom(error) })
      }
    } finally {
      current.upload = undefined
      if (session === current && !current.active) this.setData({ busy: false, uploadProgress: -1, taskLabel: '' })
    }
  },

  abortUpload() { session?.upload?.abort() },

  schedulePoll() {
    const current = session
    if (!current) return
    clearTimer(current)
    if (current.visible && current.active && !this.data.taskCancelBusy) {
      current.timer = setTimeout(() => void this.pollTask(), 1800)
    }
  },

  async pollTask() {
    const current = session
    const active = current?.active
    if (!current?.visible || !active || active.request || this.data.taskCancelBusy) return
    clearTimer(current)
    const request = {}
    active.request = request
    try {
      const task = await current.transport.request<PhotoTask>(
        '/tasks/' + encodeURIComponent(active.id), undefined, active.headers,
      )
      if (session === current && current.active === active && active.request === request) this.updateTask(task)
    } catch (error) {
      if (session !== current || current.active !== active || active.request !== request) return
      if (error instanceof HubError && error.status >= 400 && error.status < 500 && error.status !== 429) {
        this.finishTask(messageFrom(error))
      } else {
        this.setData({ taskLabel: '暂时无法查询进度，将自动重试。' })
      }
    } finally {
      if (active.request === request) active.request = undefined
      if (session === current && current.active === active) this.schedulePoll()
    }
  },

  async cancelTask() {
    const current = session
    const active = current?.active
    if (!current || !active || !this.data.taskCanCancel || this.data.taskCancelBusy) return
    this.setData({ taskCancelBusy: true })
    clearTimer(current)
    try {
      if (!await authorize(current, '提交取消请求。') || session !== current || current.active !== active) return
      active.request = undefined
      const task = await current.transport.request<PhotoTask>(
        '/tasks/' + encodeURIComponent(active.id) + '/cancel', {}, active.headers,
      )
      if (session === current && current.active === active) this.updateTask(task)
    } catch (error) {
      if (session === current && current.active === active) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current && current.active === active) {
        this.setData({ taskCancelBusy: false })
        this.schedulePoll()
      }
    }
  },

  updateTask(task: PhotoTask) {
    if (task.state === 'Queued' || task.state === 'Running') {
      this.setData({
        taskCanCancel: !task.cancelRequested,
        taskLabel: task.cancelRequested ? '正在取消…'
          : (task.state === 'Queued' ? '等待 Mac ' : 'Mac 正在') + actions[task.operation] + '…',
      })
      return
    }
    if (task.state !== 'Succeeded' || !task.result) {
      this.finishTask(task.state === 'Cancelled' ? '任务已取消。' : task.error?.message ?? '无法完成照片任务。请重试。')
      return
    }

    const result = task.result
    if (task.operation === 'matting') {
      this.setData({ maskAssetId: result.assetId, useMask: true, maskWarnings: resultWarnings(result) })
      this.markRenderChanged()
    } else if (task.operation === 'render') {
      const physical = result.widthMm && result.heightMm
        ? ' · ' + result.widthMm + ' × ' + result.heightMm + ' mm' : ''
      this.setData({
        renderResult: result,
        renderPreview: '',
        renderInfo: result.widthPx + ' × ' + result.heightPx + ' px' + physical + ' · ' + result.dpi
          + ' DPI · ' + Math.ceil(result.bytes / 1024) + ' KB',
        renderWarnings: resultWarnings(result),
        renderNeedsUpdate: false,
        'layout.width': String(result.widthMm ?? 25),
        'layout.height': String(result.heightMm ?? 35),
        layoutResult: null,
        layoutPreview: '',
      })
    } else {
      this.setData({
        layoutResult: result,
        layoutPreview: '',
        layoutInfo: result.paperWidthMm + ' × ' + result.paperHeightMm + ' mm · ' + result.placedCount + ' 张',
        layoutWarnings: resultWarnings(result),
      })
    }
    this.finishTask(finished[task.operation])
  },

  finishTask(status: string) {
    if (session) {
      clearTimer(session)
      session.active = undefined
    }
    this.setData({ busy: false, taskLabel: '', taskCanCancel: false, taskCancelBusy: false, status })
  },

  async getOutput(result: PhotoResult, action: string, suffix: string, show: (path: string) => void) {
    const current = session
    if (!current || this.data.busy) return
    this.setData({ busy: true, status: '' })
    try {
      if (!await authorize(current, action) || session !== current) return
      const path = await current.transport.download(
        '/assets/' + encodeURIComponent(result.assetId) + suffix, { cleartextOnce: onHttp(current) },
      )
      if (session === current) {
        current.temporaryFiles.add(path)
        show(path)
      } else {
        wx.getFileSystemManager().unlink({ filePath: path })
      }
    } catch (error) {
      if (session === current) this.setData({ status: messageFrom(error) })
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  previewRendered() {
    const result = this.data.renderResult
    if (result) void this.getOutput(result, '下载成片预览。', '/download', (path) => this.setData({ renderPreview: path }))
  },

  zoomRendered() {
    const path = this.data.renderPreview
    if (path) wx.previewImage({ current: path, urls: [path] })
  },

  saveRendered() {
    const result = this.data.renderResult
    if (result) void this.getOutput(result, '下载成片并保存到相册。', '/download', (path) => {
      wx.saveImageToPhotosAlbum({
        filePath: path,
        success: () => this.setData({ status: '照片已保存到相册。' }),
        fail: (error) => this.showPickerError(error, 'save'),
      })
    })
  },

  previewLayout() {
    const result = this.data.layoutResult
    if (result) void this.getOutput(result, '下载排版预览。', '/pages/1?size=preview', (path) => this.setData({ layoutPreview: path }))
  },

  zoomLayout() {
    const path = this.data.layoutPreview
    if (path) wx.previewImage({ current: path, urls: [path] })
  },

  openLayout() {
    const result = this.data.layoutResult
    if (result) void this.getOutput(result, '下载排版 PDF。', '/download', (path) => {
      wx.openDocument({
        filePath: path, fileType: 'pdf', showMenu: true,
        fail: () => this.setData({ status: '微信无法打开此 PDF。请重试。' }),
      })
    })
  },
})

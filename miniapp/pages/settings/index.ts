import { Companion, confirm, forgetCompanion, getCompanion } from '../../services/connection'
import { HubError, LocalTransport, messageFrom } from '../../services/transport'

type CleanupScope = 'temporary' | 'photos' | 'history'

interface HubStatus {
  version: string
  transport: 'http' | 'https'
  freeBytes: number
  storageLow: boolean
  workers: { print: boolean; documents: boolean; maintenance: boolean }
  printQueues: number
  mattingAvailable: boolean
  deviceScanningAvailable: boolean
}

interface PrivacyStatus {
  temporaryFiles: number
  temporaryBytes: number
  photoFiles: number
  photoBytes: number
  historyItems: number
}

interface CleanupResult {
  files: number
  bytes: number
  historyItems: number
  skipped: number
  dryRun: boolean
}

interface CleanupPreview extends CleanupResult {
  scope: CleanupScope
  label: string
  summary: string
}

interface SettingsSession {
  device: Companion
  transport: LocalTransport
  headers?: Record<string, string>
}

const cleanupOptions = [
  { scope: 'temporary', label: '临时文件' },
  { scope: 'photos', label: '照片资料' },
  { scope: 'history', label: '打印历史' },
] as const
const emptyConnection = {
  paired: false,
  busy: false,
  connectedAddress: '',
  isHttp: false,
  status: null as HubStatus | null,
  freeStorage: '',
  privacy: null as PrivacyStatus | null,
  temporarySize: '',
  photosSize: '',
  preview: null as CleanupPreview | null,
  cleanupOutcome: '',
}
let session: SettingsSession | undefined
let visible = false

function readableBytes(bytes: number): string {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 ** 2) return (bytes / 1024).toFixed(1) + ' KB'
  if (bytes < 1024 ** 3) return (bytes / 1024 ** 2).toFixed(1) + ' MB'
  return (bytes / 1024 ** 3).toFixed(1) + ' GB'
}

function cleanupSummary(result: CleanupResult): string {
  return result.files + ' 个文件 · ' + readableBytes(result.bytes) + ' · ' + result.historyItems + ' 条历史记录'
}

function authorize(current: SettingsSession, operation: string): Promise<boolean> {
  if (!current.headers) return Promise.resolve(true)
  return confirm(
    '隐私请求使用 HTTP',
    operation + ' 当前连接使用可信局域网 HTTP，同一网络中的设备可能读取请求和响应。是否允许本次操作？',
    '本次允许',
  )
}

function sameConnection(left: Companion, right: Companion): boolean {
  return left.hubId === right.hubId && left.token === right.token
    && left.baseUrl === right.baseUrl && left.httpAccepted === right.httpAccepted
}

function clearCredential(current: SettingsSession): boolean {
  const active = getCompanion()
  if (!active) return true
  if (active.hubId !== current.device.hubId || active.token !== current.device.token) return false
  forgetCompanion(current.device.hubId)
  return true
}

Page({
  data: {
    ...emptyConnection,
    cleanupOptions,
    message: '',
  },

  onShow() {
    visible = true
    this.refreshConnection()
  },

  onHide() { visible = false },

  onUnload() {
    visible = false
    session = undefined
  },

  refreshConnection() {
    try {
      const device = getCompanion()
      if (!device) {
        this.resetConnection('')
        return
      }
      const isHttp = device.baseUrl.startsWith('http://')
      if (isHttp && !device.httpAccepted) {
        this.resetConnection('请在连接页面重新确认可信局域网连接。')
        return
      }
      if (!session || !sameConnection(session.device, device)) {
        session = {
          device,
          transport: new LocalTransport(device.baseUrl, device),
          headers: isHttp ? { 'X-PrintStudio-Allow-Cleartext': 'once' } : undefined,
        }
        this.setData({
          ...emptyConnection, paired: true, connectedAddress: device.baseUrl, isHttp, message: '',
        })
      }
      void this.refreshStatus()
    } catch (error) {
      this.resetConnection(messageFrom(error))
    }
  },

  resetConnection(message: string) {
    session = undefined
    this.setData({ ...emptyConnection, message })
  },

  dismissMessage() { this.setData({ message: '' }) },

  goHome() {
    wx.switchTab({
      url: '/pages/index/index',
      fail: () => this.setData({ message: '无法打开首页，请轻点底部的首页标签。' }),
    })
  },

  goConnect() {
    wx.navigateTo({
      url: '/pages/connect/index',
      fail: () => this.setData({ message: '无法打开连接页面，请重试。' }),
    })
  },

  async refreshStatus() {
    const current = session
    if (!current || this.data.busy) return
    this.setData({ busy: true, message: '' })
    try {
      const status = await current.transport.request<HubStatus>('/status')
      if (session === current) this.setData({ status, freeStorage: readableBytes(status.freeBytes) })
    } catch (error) {
      if (session === current) {
        this.setData({ status: null })
        this.showError(current, error)
      }
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  async refreshPrivacy() {
    const current = session
    if (!current || this.data.busy) return
    this.setData({ busy: true, message: '' })
    try {
      if (!await authorize(current, '查看 Mac 上与此设备关联的资料统计。') || session !== current || !visible) return
      const privacy = await current.transport.request<PrivacyStatus>('/privacy', undefined, current.headers)
      if (session === current) this.setData({
        privacy,
        temporarySize: readableBytes(privacy.temporaryBytes),
        photosSize: readableBytes(privacy.photoBytes),
      })
    } catch (error) {
      if (session === current) this.showError(current, error)
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  async previewCleanup(event: WechatMiniprogram.TouchEvent) {
    const current = session
    const option = cleanupOptions.find(({scope}) => scope === event.currentTarget.dataset.scope)
    if (!current || !option || this.data.busy) return
    this.setData({ busy: true, message: '', cleanupOutcome: '', preview: null })
    try {
      if (!await authorize(current, '预览清理' + option.label + '的范围。') || session !== current || !visible) return
      const result = await current.transport.request<CleanupResult>(
        '/privacy/cleanup', { scope: option.scope, dryRun: true }, current.headers,
      )
      if (session !== current) return
      if (!result.dryRun) throw new Error('Hub 未返回清理预览，请重试。')
      this.setData({ preview: { ...result, ...option, summary: cleanupSummary(result) } })
    } catch (error) {
      if (session === current) this.showError(current, error)
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  cancelCleanup() {
    if (!this.data.busy) this.setData({ preview: null })
  },

  async applyCleanup() {
    const current = session
    const preview = this.data.preview
    if (!current || !preview || this.data.busy || (!preview.files && !preview.historyItems)) return
    this.setData({ busy: true, message: '' })
    try {
      const accepted = await confirm(
        '永久清理' + preview.label,
        '预计删除 ' + preview.summary + '。此操作不可恢复，实际结果以 Mac 清理时的状态为准。',
        '永久清理',
      )
      if (!accepted || session !== current || !visible) return
      if (!await authorize(current, '向 Mac 发送已确认的清理请求。') || session !== current || !visible) return
      this.setData({ preview: null, privacy: null })
      const result = await current.transport.request<CleanupResult>(
        '/privacy/cleanup', { scope: preview.scope, dryRun: false, confirm: 'DELETE' }, current.headers,
      )
      if (session !== current) return
      if (result.dryRun) throw new Error('Hub 未确认清理，请重新查看统计。')
      this.setData({
        cleanupOutcome: '已清理 ' + cleanupSummary(result) + (result.skipped ? '。已跳过 ' + result.skipped + ' 项。' : '。'),
      })
    } catch (error) {
      if (session === current) this.showError(current, error)
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  async revokeDevice() {
    const current = session
    if (!current || this.data.busy) return
    this.setData({ busy: true, message: '' })
    try {
      const approved = await confirm(
        '撤销这台手机的连接',
        '此后这台手机需要重新配对。Mac 上的文件、照片和打印历史按原设置保留。',
        '撤销连接',
      )
      if (!approved || session !== current || !visible) return
      if (!await authorize(current, '向 Mac 发送撤销本机授权的请求。') || session !== current || !visible) return
      const result = await current.transport.request<{ revoked: boolean }>('/devices/current/revoke', {}, current.headers)
      if (!result.revoked) throw new Error('Hub 未确认撤销，请刷新状态后重试。')
      this.handleRevoked(current, '已撤销本机连接。')
    } catch (error) {
      if (session === current) this.showError(current, error)
    } finally {
      if (session === current) this.setData({ busy: false })
    }
  },

  showError(current: SettingsSession, error: unknown) {
    if (error instanceof HubError && error.status === 401) {
      this.handleRevoked(current, '设备授权已失效，请重新配对。')
    } else {
      this.setData({ message: messageFrom(error) })
    }
  },

  handleRevoked(current: SettingsSession, message: string) {
    let revokedActive: boolean
    try {
      revokedActive = clearCredential(current)
    } catch {
      if (session === current) {
        this.resetConnection(message + ' 本机未能更新连接记录，请重新配对。')
      }
      return
    }
    if (session !== current) return
    this.resetConnection(message)
    if (!visible) return
    if (!revokedActive) {
      this.refreshConnection()
      return
    }
    wx.switchTab({
      url: '/pages/index/index',
      success: () => wx.showToast({ title: message, icon: 'none' }),
      fail: () => this.setData({ message: message + ' 请轻点底部的首页标签。' }),
    })
  },
})

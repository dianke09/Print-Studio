import { checkCompanion, Companion, confirm, forgetCompanion, getCompanion, normalizeAddress, readPairCode, saveCompanion, validateCode } from '../../services/connection'
import { HubIdentity, PairClaim, PairSession, PrinterInventory } from '../../services/contracts'
import { privacyPromptActions, privacyPromptData, releasePrivacyPrompt } from '../../services/privacy'
import { fromNetworkFailure, HubError, LocalTransport, messageFrom } from '../../services/transport'

type ConnectionStatus = 'unpaired' | 'checking' | 'online' | 'offline'

interface Attempt {
  baseUrl: string
  hubId?: string
  session?: PairSession
  expires: number
  polling: boolean
}

interface Session {
  companion?: Companion
  attempt?: Attempt
  timer?: ReturnType<typeof setTimeout>
  visible: boolean
  refreshing?: Companion
  scanning: boolean
  disconnecting: boolean
  diagnosticRevision: number
}

const states = new WeakMap<object, Session>()
const environmentLabels = { develop: '开发版', trial: '体验版', release: '正式版' }
const networkLabels: Record<string, string> = { wifi: 'Wi-Fi', none: '未连接', unknown: '未知' }
const buildLabel = '四栏工作台 · 文件导入 3'
const credential = /^[a-z0-9_-]{32,128}$/i

function matches(left?: Companion, right?: Companion): boolean {
  return left?.hubId === right?.hubId && left?.baseUrl === right?.baseUrl
    && left?.token === right?.token && left?.httpAccepted === right?.httpAccepted
}

function clearTimer(state: Session): void {
  if (state.timer !== undefined) clearTimeout(state.timer)
  state.timer = undefined
}

function draftKey(hubId: string): string {
  return `print-studio.print-draft.v1.${hubId}`
}

function describe(error: unknown): { message: string; errorCode: string } {
  return { message: messageFrom(error), errorCode: error instanceof HubError ? error.code : '' }
}

function printerDiagnostic(inventory: PrinterInventory): string {
  switch (inventory.discovery?.state) {
    case 'error': return 'Hub 读取 Mac 打印队列失败。'
    case 'unavailable': return '此 Hub 无法访问 macOS 打印队列。'
    case 'empty': return 'Mac 暂未返回打印队列。'
    default: return inventory.printers.length ? `已识别 ${inventory.printers.length} 个打印队列。` : 'Hub 暂未返回打印队列。'
  }
}

Page({
  data: {
    ...privacyPromptData,
    status: 'unpaired' as ConnectionStatus,
    paired: false,
    connectedAddress: '',
    hubVersion: '',
    isHttp: false,
    address: '',
    code: '',
    showManual: false,
    showDiagnostics: false,
    scanning: false,
    pairing: false,
    waiting: false,
    disconnecting: false,
    message: '',
    errorCode: '',
    printerMessage: '',
    printerCode: '',
    deviceInfo: '',
    network: '',
    privacyStatus: '',
    buildLabel,
  },

  ...privacyPromptActions,

  onLoad() {
    states.set(this, { visible: false, scanning: false, disconnecting: false, diagnosticRevision: 0 })
  },

  onShow() {
    const state = states.get(this)
    if (!state) return
    state.visible = true
    if (state.attempt) void this.pollPair()
    else if (!state.scanning && !state.disconnecting) {
      this.loadRemembered()
      void this.refreshConnection()
    }
  },

  onHide() {
    const state = states.get(this)
    if (!state) return
    state.visible = false
    clearTimer(state)
  },

  onUnload() {
    const state = states.get(this)
    if (state) clearTimer(state)
    states.delete(this)
    releasePrivacyPrompt(this)
  },

  loadRemembered() {
    const state = states.get(this)
    if (!state) return
    try {
      const device = getCompanion()
      if (!matches(device, state.companion)) {
        state.companion = device
        this.setData({
          paired: !!device, status: device ? 'checking' : 'unpaired',
          connectedAddress: device?.baseUrl ?? '', hubVersion: '', isHttp: device?.baseUrl.startsWith('http://') ?? false,
          printerMessage: '', printerCode: '',
        })
      }
    } catch (error) {
      state.companion = undefined
      this.setData({
        paired: false, status: 'unpaired', connectedAddress: '', hubVersion: '', isHttp: false,
        message: '无法读取连接设置。请重新配对。', errorCode: error instanceof HubError ? error.code : '',
      })
    }
  },

  editAddress(event: WechatMiniprogram.Input) {
    this.setData({ address: event.detail.value })
  },

  editCode(event: WechatMiniprogram.Input) {
    this.setData({ code: event.detail.value })
  },

  toggleManual() {
    this.setData({ showManual: !this.data.showManual, message: '', errorCode: '' })
  },

  scanPair() {
    const state = states.get(this)
    if (!state || state.attempt || state.scanning || state.disconnecting || this.data.status === 'checking') return
    state.scanning = true
    this.setData({ scanning: true, message: '', errorCode: '' })
    wx.scanCode({
      onlyFromCamera: true,
      scanType: ['qrCode'],
      success: ({ result }) => {
        if (states.get(this) !== state) return
        try {
          const qr = readPairCode(result)
          this.setData({ address: qr.baseUrl, code: '' })
          void this.startPair(qr.baseUrl, qr.code, qr.hubId)
        } catch (error) {
          this.setData({ message: error instanceof SyntaxError ? '请扫描 Mac 上的轻印配对二维码。' : messageFrom(error) })
        }
      },
      fail: (error) => {
        if (states.get(this) !== state) return
        const failure = fromNetworkFailure(error)
        if (failure.code !== 'CANCELLED') {
          this.setData({ message: '无法扫码。请检查微信相机权限，或使用手动配对。', errorCode: failure.code })
        }
      },
      complete: () => {
        if (states.get(this) !== state) return
        state.scanning = false
        this.setData({ scanning: false })
      },
    })
  },

  manualPair() {
    const state = states.get(this)
    if (!state || state.scanning) return
    try {
      void this.startPair(normalizeAddress(this.data.address), validateCode(this.data.code))
    } catch (error) {
      this.setData(describe(error))
    }
  },

  async startPair(baseUrl: string, code: string, knownHubId?: string) {
    const state = states.get(this)
    if (!state || state.attempt || state.disconnecting || this.data.status === 'checking') return
    const isHttp = baseUrl.startsWith('http://')
    const attempt: Attempt = { baseUrl, expires: 0, polling: false }
    state.attempt = attempt
    const current = () => states.get(this) === state && state.attempt === attempt
    this.setData({ pairing: true, message: '', errorCode: '' })

    try {
      if (isHttp && !await confirm(
        '使用可信局域网 HTTP',
        '同一网络上的设备可能读取或篡改文件和配对凭证。请确认你信任当前家庭网络，且已在 Mac 上开启 HTTP 模式。',
        '同意连接',
      )) {
        if (current()) this.finishPair('已取消 HTTP 配对。')
        return
      }
      if (!current()) return
      const transport = new LocalTransport(baseUrl)
      const hub = await transport.request<HubIdentity>('/health')
      if (!current()) return
      if (hub.transport !== (isHttp ? 'http' : 'https') || typeof hub.hubId !== 'string' || !/^[a-z\d-]{6,80}$/i.test(hub.hubId)
        || (knownHubId && hub.hubId !== knownHubId)) {
        throw new HubError('HUB_IDENTITY_MISMATCH', 'Hub 身份或连接方式不匹配，请核对 Mac 上的地址或重新扫码。')
      }

      const platform = wx.getDeviceInfo().platform
      const deviceName = platform === 'ios' ? 'iPhone 微信' : platform === 'android' ? 'Android 微信' : '微信小程序'
      const pairing = await transport.request<PairSession>('/pair', { code, deviceName })
      if (!current()) return
      if (typeof pairing.sessionId !== 'string' || !/^[a-z\d-]{6,128}$/i.test(pairing.sessionId)
        || typeof pairing.pollToken !== 'string' || !credential.test(pairing.pollToken)) {
        throw new HubError('PAIR_SESSION_INVALID', 'Mac 未返回有效配对请求，请获取新配对码。')
      }
      const expiresAt = Date.parse(pairing.expiresAt)
      attempt.session = pairing
      attempt.hubId = hub.hubId
      attempt.expires = Number.isFinite(expiresAt) ? expiresAt : Date.now() + 120000
      this.setData({ code: '', waiting: true, message: '请在 Mac 上批准当前设备。此页面会自动完成配对。' })
      void this.pollPair()
    } catch (error) {
      if (current()) this.finishPair(messageFrom(error), describe(error).errorCode)
    }
  },

  async pollPair() {
    const state = states.get(this)
    const attempt = state?.attempt
    const session = attempt?.session
    if (!state?.visible || !attempt || !session || !attempt.hubId || attempt.polling) return
    if (Date.now() >= attempt.expires) {
      this.finishPair('配对时间已到。请在 Mac 上生成新配对码。', 'PAIR_EXPIRED')
      return
    }
    const current = () => states.get(this) === state && state.attempt === attempt
    attempt.polling = true
    try {
      const result = await new LocalTransport(attempt.baseUrl).request<PairClaim>(
        `/pair/${encodeURIComponent(session.sessionId)}/claim`, { pollToken: session.pollToken },
      )
      if (!current()) return
      if (result.state === 'pending') return
      if (result.state === 'rejected') {
        this.finishPair('Mac 拒绝了配对。请核对设备后重新开始。')
        return
      }
      if (result.state !== 'approved' || result.hubId !== attempt.hubId || typeof result.token !== 'string'
        || !credential.test(result.token)) {
        throw new HubError('PAIR_CLAIM_INVALID', '没有领取到有效凭证，请重新配对。')
      }
      const device: Companion = {
        baseUrl: attempt.baseUrl, hubId: attempt.hubId, token: result.token, httpAccepted: attempt.baseUrl.startsWith('http://'),
      }
      wx.removeStorageSync(draftKey(device.hubId))
      saveCompanion(device)
      this.finishPair('')
      this.setData({ showManual: false })
      this.loadRemembered()
      await this.refreshConnection()
    } catch (error) {
      if (!current()) return
      if (error instanceof HubError && ['HUB_OFFLINE', 'NETWORK_TIMEOUT'].includes(error.code)) {
        this.setData({ message: '暂时无法联系 Mac。正在等待网络恢复。', errorCode: error.code })
      } else {
        this.finishPair(messageFrom(error), describe(error).errorCode)
      }
    } finally {
      attempt.polling = false
      if (current() && state.visible) {
        clearTimer(state)
        state.timer = setTimeout(() => void this.pollPair(), 1500)
      }
    }
  },

  cancelPair() {
    this.finishPair('已取消本次配对。')
  },

  finishPair(message: string, errorCode = '') {
    const state = states.get(this)
    if (!state) return
    state.attempt = undefined
    clearTimer(state)
    this.setData({ pairing: false, waiting: false, message, errorCode })
  },

  async refreshConnection() {
    const state = states.get(this)
    const device = state?.companion
    if (!state || !device || state.attempt || state.refreshing === device || state.disconnecting) return
    const current = () => states.get(this) === state && state.companion === device && !state.attempt
    state.refreshing = device
    this.setData({ status: 'checking', hubVersion: '', printerMessage: '', printerCode: '', message: '', errorCode: '' })

    try {
      const health = await checkCompanion(device)
      if (!current()) return
      try {
        const inventory = await new LocalTransport(device.baseUrl, device).request<PrinterInventory>('/printers', undefined, undefined, 20000)
        if (current()) this.setData({ status: 'online', hubVersion: health.version,
          printerMessage: printerDiagnostic(inventory), printerCode: inventory.discovery?.code ?? '' })
      } catch (error) {
        if (!current()) return
        if (error instanceof HubError && error.status === 401) {
          this.forgetLocal(device, '设备授权已失效。请重新配对。', error.code)
        } else {
          this.setData({ status: 'online', hubVersion: health.version, printerMessage: '暂时无法读取 Mac 的打印队列。',
            printerCode: describe(error).errorCode })
        }
      }
    } catch (error) {
      if (current()) this.setData({ status: 'offline', ...describe(error) })
    } finally {
      if (state.refreshing === device) state.refreshing = undefined
    }
  },

  async disconnect() {
    const state = states.get(this)
    const device = state?.companion
    if (!state || !device || state.attempt || state.scanning || state.disconnecting) return
    state.disconnecting = true
    this.setData({ disconnecting: true })
    try {
      if (await confirm('移除此手机的连接', '此手机需要重新配对。Mac 上的设备授权仍可在本地管理端撤销。', '移除连接')
        && states.get(this) === state && state.companion === device) {
        this.forgetLocal(device, '已移除此手机的连接。')
      }
    } catch (error) {
      if (states.get(this) === state) this.setData(describe(error))
    } finally {
      state.disconnecting = false
      if (states.get(this) === state) {
        this.setData({ disconnecting: false })
        if (this.data.status === 'checking') void this.refreshConnection()
      }
    }
  },

  forgetLocal(device: Companion, message: string, errorCode = '') {
    const state = states.get(this)
    if (!state || state.companion !== device) return
    if (!matches(getCompanion(), device)) {
      this.loadRemembered()
      if (!state.disconnecting && this.data.status === 'checking') void this.refreshConnection()
      return
    }
    forgetCompanion(device.hubId)
    wx.removeStorageSync(draftKey(device.hubId))
    this.loadRemembered()
    this.setData({ message, errorCode, showManual: false })
  },

  toggleDiagnostics() {
    const state = states.get(this)
    if (!state) return
    const show = !this.data.showDiagnostics
    const revision = ++state.diagnosticRevision
    this.setData({ showDiagnostics: show })
    if (!show) return
    const current = () => states.get(this) === state && state.diagnosticRevision === revision
    try {
      const device = wx.getDeviceInfo()
      const app = wx.getAppBaseInfo()
      const environment = environmentLabels[wx.getAccountInfoSync().miniProgram.envVersion]
      this.setData({ deviceInfo: `${device.system} · 微信 ${app.version} · 基础库 ${app.SDKVersion}`,
        buildLabel: environment ? `${buildLabel} · ${environment}` : buildLabel })
    } catch {
      this.setData({ deviceInfo: '' })
    }
    wx.getNetworkType({
      success: ({ networkType }) => {
        if (current()) this.setData({ network: networkLabels[networkType] ?? networkType })
      },
      fail: () => { if (current()) this.setData({ network: '未知' }) },
    })
    if (typeof wx.getPrivacySetting === 'function') {
      wx.getPrivacySetting({
        success: ({ needAuthorization }) => {
          if (current()) this.setData({ privacyStatus: needAuthorization ? '微信等待隐私授权' : '微信当前未要求隐私授权' })
        },
        fail: () => { if (current()) this.setData({ privacyStatus: '微信暂未返回隐私授权状态' }) },
      })
    }
  },

  openSystemPermissions() {
    const state = states.get(this)
    if (!state) return
    wx.openAppAuthorizeSetting({
      fail: () => {
        if (states.get(this) === state) this.setData({ message: '可在手机系统设置中找到微信，检查本地网络与相机权限。' })
      },
    })
  },

  openPrivacy() {
    const state = states.get(this)
    if (!state) return
    wx.openPrivacyContract({
      fail: () => {
        if (states.get(this) === state) this.setData({ message: '无法打开隐私指引。请在微信小程序后台检查体验版配置。' })
      },
    })
  },

  done() {
    if (this.data.status !== 'online') return
    const home = () => wx.switchTab({ url: '/pages/index/index' })
    if (getCurrentPages().length > 1) wx.navigateBack({ fail: home })
    else home()
  },
})

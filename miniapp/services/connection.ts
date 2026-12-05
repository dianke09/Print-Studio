import type { HubIdentity, PairCode } from './contracts'
import { LocalTransport } from './transport'

export interface Companion {
  baseUrl: string
  hubId: string
  token: string
  httpAccepted: boolean
}

interface DeviceVault {
  active: string
  hubs: Record<string, Companion>
}

const storageKey = 'print-studio.hubs.v1'

export function normalizeAddress(value: string): string {
  const raw = value.trim()
  const address = raw.includes('://') ? raw : `https://${raw}`
  const match = /^(https?):\/\/([a-z\d.-]+)(?::(\d{1,5}))?\/?$/i.exec(address)
  if (!match) throw new Error('请输入 IP 和端口，例如 192.168.1.23:8765。')

  const scheme = match[1].toLowerCase()
  const host = match[2].toLowerCase()
  const port = match[3]
  if (port && (Number(port) < 1 || Number(port) > 65535)) {
    throw new Error('端口应在 1 至 65535 之间。')
  }

  const labels = host.split('.')
  const isNumeric = /^[\d.]+$/.test(host)
  const segments = labels.map(Number)
  const [first, second] = segments
  const privateIp = isNumeric
    && labels.length === 4
    && labels.every((label, index) => /^\d{1,3}$/.test(label) && String(segments[index]) === label && segments[index] <= 255)
    && (first === 10 || (first === 172 && second >= 16 && second <= 31) || (first === 192 && second === 168))
  const validTlsName = !isNumeric
    && host.length <= 253
    && labels.length >= 2
    && labels.every((label) => /^[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?$/.test(label))
    && !host.endsWith('.localhost')

  if (!privateIp && !(scheme === 'https' && validTlsName)) {
    throw new Error('HTTP 需要家庭网络的私有 IPv4 地址。HTTPS 也可使用已配置可信证书的主机名。')
  }
  return `${scheme}://${host}${port ? `:${Number(port)}` : ''}`
}

export function validateCode(value: string): string {
  const code = value.trim()
  if (!/^\d{8}$/.test(code)) throw new Error('请输入 Mac 上显示的 8 位配对码。')
  return code
}

export function readPairCode(result: string): PairCode {
  const value: Partial<PairCode> | null = JSON.parse(result)
  if (!value || value.v !== 1 || typeof value.baseUrl !== 'string'
    || typeof value.hubId !== 'string' || !/^[a-z\d-]{6,80}$/i.test(value.hubId)
    || typeof value.code !== 'string') {
    throw new Error('二维码格式不正确。请从 Mac 的轻印 Hub 获取新的二维码。')
  }
  return { v: 1, hubId: value.hubId, baseUrl: normalizeAddress(value.baseUrl), code: validateCode(value.code) }
}

function readVault(): DeviceVault {
  const value = wx.getStorageSync<DeviceVault | undefined>(storageKey)
  return value?.hubs ? value : { active: '', hubs: {} }
}

export function getCompanion(): Companion | undefined {
  const vault = readVault()
  const companion = vault.hubs[vault.active]
  if (companion?.token && normalizeAddress(companion.baseUrl) === companion.baseUrl) return companion
  return undefined
}

export async function checkCompanion(device: Companion): Promise<HubIdentity> {
  const transport = device.baseUrl.startsWith('http://') ? 'http' : 'https'
  if (transport === 'http' && !device.httpAccepted) {
    throw new Error('请先明确授权使用可信局域网 HTTP。')
  }
  const health = await new LocalTransport(device.baseUrl).request<HubIdentity>('/health')
  if (health.hubId !== device.hubId || health.transport !== transport) {
    throw new Error('Mac 地址上的 Hub 身份已变化。请检查地址或重新配对。')
  }
  return health
}

export function saveCompanion(companion: Companion): void {
  const vault = readVault()
  vault.active = companion.hubId
  vault.hubs[companion.hubId] = companion
  wx.setStorageSync(storageKey, vault)
}

export function forgetCompanion(hubId: string): void {
  const vault = readVault()
  delete vault.hubs[hubId]
  if (vault.active === hubId) vault.active = ''
  wx.setStorageSync(storageKey, vault)
}

export function confirm(title: string, content: string, confirmText = '继续'): Promise<boolean> {
  return new Promise((resolve) => {
    wx.showModal({
      title,
      content,
      confirmText,
      confirmColor: '#17352D',
      success: (result) => resolve(result.confirm),
      fail: () => resolve(false),
    })
  })
}

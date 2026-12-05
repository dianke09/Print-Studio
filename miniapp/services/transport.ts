import type { Companion } from './connection'
import { Asset } from './contracts'
import { fileAccessFailure } from './file-access'

export class HubError extends Error {
  constructor(public code: string, message: string, public status = 0) {
    super(message)
    this.name = 'HubError'
  }
}

interface Envelope<T> {
  data?: T
  error?: { code: string; message: string; retryable: boolean }
}

interface TransferFlags {
  sensitive?: boolean
  cleartextOnce?: boolean
}

export interface ChosenFile {
  path: string
  name: string
  size: number
}

export function messageFrom(error: unknown): string {
  return error instanceof Error ? error.message : '操作未完成。请稍后重试。'
}

export function fromNetworkFailure(error: { errMsg: string }): HubError {
  if (/abort|cancel/i.test(error.errMsg)) return new HubError('CANCELLED', '操作已取消。')
  if (/ssl|cert|tls/i.test(error.errMsg)) {
    return new HubError('TLS_ERROR', '无法验证 Mac 的 HTTPS 证书。请检查地址、证书和设备时间。')
  }
  if (/domain|url not in/i.test(error.errMsg)) {
    return new HubError('WX_NETWORK_POLICY', '微信未允许访问此地址。请确认手机和 Mac 位于同一局域网，并检查体验版网络配置。')
  }
  if (/permission|denied|auth deny/i.test(error.errMsg)) {
    return new HubError('PERMISSION', '请在微信和手机系统的设置中允许所需权限后重试。')
  }
  return new HubError('HUB_OFFLINE', '无法连接到 Mac。请检查局域网权限、Wi-Fi 和 Hub 运行状态。')
}

function errorForStatus(status: number): HubError {
  if (status === 401) return new HubError('UNAUTHORIZED', '设备授权已失效。请重新配对。', status)
  if (status === 403) return new HubError('FORBIDDEN', '当前连接没有操作权限。请检查可信局域网设置。', status)
  if (status === 404 || status === 410) {
    return new HubError('ASSET_EXPIRED', '文件或配对会话已失效，请重新获取。', status)
  }
  if (status === 413) return new HubError('FILE_TOO_LARGE', '文件超过 50 MB，请选择较小的文件。', status)
  return new HubError('HUB_ERROR', `Hub 暂时无法完成请求（${status}）。`, status)
}

function parse<T>(body: unknown, status: number): T {
  let envelope: Envelope<T>
  try {
    envelope = (typeof body === 'string' ? JSON.parse(body) : body) as Envelope<T>
  } catch {
    throw errorForStatus(status)
  }

  if (status >= 200 && status < 300 && envelope?.data !== undefined) return envelope.data
  if (envelope?.error?.message) {
    throw new HubError(envelope.error.code, envelope.error.message, status)
  }
  throw errorForStatus(status)
}

export class LocalTransport {
  constructor(private readonly baseUrl: string, private readonly companion?: Companion) {}

  private url(path: string): string {
    return `${this.baseUrl}/api/v1${path}`
  }

  private headers(flags?: TransferFlags): Record<string, string> {
    const headers: Record<string, string> = {}
    if (this.companion?.token) headers.Authorization = `Bearer ${this.companion.token}`
    if (flags?.sensitive) headers['X-PrintStudio-Sensitive'] = 'true'
    if (flags?.cleartextOnce) headers['X-PrintStudio-Allow-Cleartext'] = 'once'
    return headers
  }

  request<T>(
    path: string,
    data?: WechatMiniprogram.IAnyObject,
    extraHeaders?: Record<string, string>,
    timeout = 12000,
    method: 'GET' | 'POST' | 'PUT' | 'DELETE' = data === undefined ? 'GET' : 'POST',
  ): Promise<T> {
    return new Promise((resolve, reject) => {
      wx.request({
        url: this.url(path),
        method,
        data,
        header: { ...this.headers(), ...extraHeaders },
        timeout,
        success: (response) => {
          try {
            resolve(parse<T>(response.data, response.statusCode))
          } catch (error) {
            reject(error)
          }
        },
        fail: (error) => reject(fromNetworkFailure(error)),
      })
    })
  }

  upload(file: ChosenFile, flags: TransferFlags, onProgress: (value: number) => void, password = ''): { task: WechatMiniprogram.UploadTask; result: Promise<Asset> } {
    let task!: WechatMiniprogram.UploadTask
    const result = new Promise<Asset>((resolve, reject) => {
      task = wx.uploadFile({
        url: this.url('/assets'),
        name: 'file',
        filePath: file.path,
        formData: { name: file.name, ...(password ? { password } : {}) },
        header: this.headers(flags),
        timeout: 90000,
        success: (response) => {
          try {
            resolve(parse<Asset>(response.data, response.statusCode))
          } catch (error) {
            reject(error)
          }
        },
        fail: (error) => {
          const local = fileAccessFailure(error, 'upload')
          reject(local ? new HubError('FILE_ACCESS', local.message) : fromNetworkFailure(error))
        },
      })
      task.onProgressUpdate(({ progress }) => onProgress(progress))
    })
    return { task, result }
  }

  download(path: string, flags?: TransferFlags): Promise<string> {
    return new Promise((resolve, reject) => {
      wx.downloadFile({
        url: this.url(path),
        header: this.headers(flags),
        timeout: 60000,
        success: (result) => {
          if (result.statusCode >= 200 && result.statusCode < 300) {
            resolve(result.tempFilePath)
            return
          }
          wx.getFileSystemManager().readFile({
            filePath: result.tempFilePath,
            encoding: 'utf8',
            success: (file) => {
              wx.getFileSystemManager().unlink({ filePath: result.tempFilePath })
              try {
                parse<never>(file.data, result.statusCode)
              } catch (error) {
                reject(error)
              }
            },
            fail: () => reject(errorForStatus(result.statusCode)),
          })
        },
        fail: (error) => reject(fromNetworkFailure(error)),
      })
    })
  }
}

type FileAccessSource = 'chat' | 'media' | 'save' | 'upload'

export interface WeChatFileError {
  errMsg?: string
  errCode?: unknown
  errno?: unknown
}

interface FileAccessFailure {
  message: string
  permission: boolean
}

function failure(error: WeChatFileError, code: string, message: string, permission = false): FileAccessFailure {
  const nativeCode = [error.errno, error.errCode].find((value) => typeof value === 'number' && Number.isSafeInteger(value))
  return { message: `${message}（${code}${nativeCode === undefined ? '' : ` · 微信 ${nativeCode}`}）`, permission }
}

export function fileAccessFailure(
  error: WeChatFileError,
  source: FileAccessSource,
): FileAccessFailure | undefined {
  const reason = (error.errMsg ?? '').trim().replace(/^(?:[\w.]+:fail\b[:\s]*)+/i, '').trim()
  if (/^(?:(?:auth )?cancel(?:led|ed)?|user (?:cancel(?:led|ed)?|aborted)(?: the operation)?|(?:cancel(?:led|ed)?|aborted) by user|取消(?:操作)?|用户(?:主动)?取消)[.!。]?$/i.test(reason)) {
    return undefined
  }
  if (source === 'upload' && /^abort(?:ed)?[.!。]?$/i.test(reason)) return undefined

  if (/(?:not declared|need(?:s)? to be declared).{0,35}privacy|privacy.{0,45}(?:not declared|undeclared)|(?:未在.*隐私.*声明|隐私.*未声明)/i.test(reason)) {
    return failure(error, 'PRIVACY-DESCRIPTION', '微信后台尚未声明此操作的隐私用途。请联系小程序管理员更新用户隐私保护指引。')
  }
  if (/privacy.{0,45}(?:not authori[sz]ed|not agreed|auth deny|denied|refused)|未(?:同意|授权).*隐私|隐私.*未(?:授权|同意)/i.test(reason)) {
    return failure(error, 'PRIVACY-CONSENT', '请先阅读并同意小程序隐私指引，再重试。')
  }

  const unavailableFile = /no such file|(?:file|path).{0,40}(?:not (?:found|exist)|expired)|(?:文件|路径).{0,12}(?:不存在|已过期|已失效)/i
  if (source === 'upload') {
    if (unavailableFile.test(reason)) {
      return failure(error, 'UPLOAD-EXPIRED', '微信返回的临时文件已失效，请重新选择文件后上传。')
    }
    if (/(?:permission denied|no permission).{0,40}(?:file|path)|(?:file|path).{0,40}(?:permission denied|no permission)|\bEACCES\b|(?:read|open) (?:the )?file fail/i.test(reason)) {
      return failure(error, 'UPLOAD-READ', '选文件已成功，微信上传时无法读取临时文件。请重新选择后立即上传。')
    }
    return undefined
  }

  if (source === 'chat') {
    if (unavailableFile.test(reason) || /not (?:yet )?downloaded|未下载|下载未完成/i.test(reason)) {
      return failure(error, 'CHAT-UNAVAILABLE', '请在微信聊天中打开文件，下载完成后重新选择。文件已过期时请重新发送。')
    }
    if (/permission denied|no permission|access denied|auth den(?:y|ied)|无权限|权限不足/i.test(reason)) {
      return failure(error, 'CHAT-DENIED', '微信拒绝了本次聊天文件选择。请检查轻印小程序的隐私指引和文件选择授权。')
    }
    return failure(error, 'CHAT-PICKER', '微信未能完成聊天文件选择。')
  }

  if (/permission (?:denied|not granted)|no permission|auth (?:deny|denied)|authori[sz]e (?:failed|no response)|access denied|权限.{0,12}(?:拒绝|未开启)|未(?:开启|授予).{0,12}权限/i.test(reason)) {
    const message = source === 'save'
      ? '请在手机系统或微信小程序设置中允许保存到相册，再重试。'
      : '请在手机系统或微信小程序设置中允许访问相册或相机，再重试。'
    return failure(error, source === 'save' ? 'SAVE-DENIED' : 'MEDIA-DENIED', message, true)
  }

  return source === 'save'
    ? failure(error, 'SAVE-FAILED', '暂时无法保存图片，请重新下载后再试。')
    : failure(error, 'MEDIA-PICKER', '微信未能完成照片选择。')
}

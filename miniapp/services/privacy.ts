type PrivacyDecision =
  | { event: 'agree'; buttonId: string }
  | { event: 'disagree' }
  | { event: 'exposureAuthorization' }

type ResolvePrivacy = (decision: PrivacyDecision) => void
type PrivacyPage = {
  data: { privacyPromptVisible: boolean; privacyPromptMessage: string }
  setData(data: Partial<PrivacyPage['data']>, callback?: () => void): void
}

let pending: { page: PrivacyPage; requests: Set<ResolvePrivacy> } | undefined

export const privacyPromptData = { privacyPromptVisible: false, privacyPromptMessage: '' }

function finish(page: PrivacyPage, decision: PrivacyDecision, hide = true) {
  if (pending?.page !== page) return
  const { requests } = pending
  pending = undefined
  if (hide) page.setData(privacyPromptData)
  for (const resolve of requests) resolve(decision)
}

export function installPrivacyPrompt() {
  if (typeof wx.onNeedPrivacyAuthorization !== 'function') return
  wx.onNeedPrivacyAuthorization((callback) => {
    // The installed typings describe this argument as an object. WeChat passes a resolver.
    if (typeof callback !== 'function') return
    const resolve = callback as unknown as ResolvePrivacy
    const pages = getCurrentPages()
    const page = pages[pages.length - 1] as unknown as PrivacyPage | undefined
    if (pending && pending.page !== page) finish(pending.page, { event: 'disagree' })
    if (!page || typeof page.data.privacyPromptVisible !== 'boolean') {
      resolve({ event: 'disagree' })
      return
    }
    pending ??= { page, requests: new Set() }
    const requests = pending.requests
    requests.add(resolve)
    page.setData({ privacyPromptVisible: true, privacyPromptMessage: '' }, () => {
      if (pending?.requests === requests) resolve({ event: 'exposureAuthorization' })
    })
  })
}

export function releasePrivacyPrompt(page: PrivacyPage) {
  finish(page, { event: 'disagree' }, false)
}

export const privacyPromptActions = {
  acceptFilePrivacy(this: PrivacyPage) {
    finish(this, { event: 'agree', buttonId: 'print-studio-agree-privacy' })
  },

  rejectFilePrivacy(this: PrivacyPage) {
    finish(this, { event: 'disagree' })
  },

  readFilePrivacyGuide(this: PrivacyPage) {
    wx.openPrivacyContract({
      fail: () => {
        if (pending?.page === this) {
          this.setData({ privacyPromptMessage: '无法打开隐私指引。请在微信小程序后台检查指引配置。' })
        }
      },
    })
  },
}

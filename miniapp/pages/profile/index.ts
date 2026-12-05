import { getCompanion } from '../../services/connection'

Page({
  data: { paired: false, connectedAddress: '', privacyMessage: '' },

  onShow() {
    try {
      const device = getCompanion()
      const usable = device && (device.baseUrl.startsWith('https://') || device.httpAccepted)
      this.setData({
        paired: !!usable,
        connectedAddress: usable ? device.baseUrl : '',
      })
    } catch {
      this.setData({ paired: false, connectedAddress: '' })
    }
  },

  openPrivacy() {
    this.setData({ privacyMessage: '' })
    if (typeof wx.openPrivacyContract !== 'function') {
      this.setData({ privacyMessage: '当前微信版本无法打开隐私指引，请更新微信后重试。' })
      return
    }
    wx.openPrivacyContract({
      fail: () => this.setData({ privacyMessage: '未能打开小程序隐私指引。请重试，或联系管理员核对微信后台的指引配置。' }),
    })
  },
})

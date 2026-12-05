import { type Companion, checkCompanion, getCompanion } from '../../services/connection'
import { messageFrom } from '../../services/transport'

let connectionCheck = 0

Page({
  data: {
    paired: false,
    connectionStatus: 'unpaired',
    connectionLabel: '未配对',
    address: '',
    transportLabel: '',
    connectionMessage: '',
  },

  onShow() { void this.refreshConnection() },

  onHide() { connectionCheck++ },

  onUnload() { connectionCheck++ },

  async refreshConnection() {
    const check = ++connectionCheck
    let device: Companion | undefined
    try {
      device = getCompanion()
      if (!device) {
        this.setData({
          paired: false, address: '', transportLabel: '', connectionStatus: 'unpaired',
          connectionLabel: '未配对', connectionMessage: '',
        })
        return
      }
      const transportLabel = device.baseUrl.startsWith('http://') ? '局域网 HTTP' : 'HTTPS'
      this.setData({
        paired: true, address: device.baseUrl, transportLabel, connectionStatus: 'checking',
        connectionLabel: '正在连接', connectionMessage: '',
      })
      const hub = await checkCompanion(device)
      if (check === connectionCheck) {
        this.setData({ connectionStatus: 'online', connectionLabel: 'Mac 在线', transportLabel: transportLabel + ' · Hub ' + hub.version })
      }
    } catch (error) {
      if (check === connectionCheck) {
        this.setData({
          connectionStatus: 'offline', connectionLabel: '连接不可用', connectionMessage: messageFrom(error),
          ...(!device ? { paired: false, address: '', transportLabel: '' } : {}),
        })
      }
    }
  },
})

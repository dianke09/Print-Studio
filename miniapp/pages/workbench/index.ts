import { getCompanion } from '../../services/connection'

const tools = [
  { id: 'photo', label: '照片编辑', detail: '裁剪、换底和相纸拼版', url: '/pages/photo/index' },
  { id: 'scan', label: '拍照扫描', detail: '校正纸张并生成扫描 PDF', url: '/pages/tools/index?mode=scan' },
  { id: 'pdf', label: 'PDF 工具', detail: '合并、拆分和转换文件', url: '/pages/tools/index?mode=pdf' },
  { id: 'files', label: '文件与历史', detail: '查找文件、批量打印和重打', url: '/pages/library/index' },
]

Page({
  data: { tools, paired: false },

  onShow() {
    try {
      const device = getCompanion()
      this.setData({
        paired: !!device && (device.baseUrl.startsWith('https://') || device.httpAccepted),
      })
    } catch {
      this.setData({ paired: false })
    }
  },
})

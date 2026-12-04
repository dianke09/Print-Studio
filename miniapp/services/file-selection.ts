import type { ChosenFile } from './transport'

export const maxImportedFiles = 10
export const maxAlbumFiles = 9

const fileSuffix = /\.(pdf|jpe?g|png|webp|docx?|xlsx?|pptx?|txt)$/i
const imageSuffix = /\.(jpe?g|png|webp)$/i

export function validatePickedFile(file: ChosenFile): void {
  if (!file.path || !fileSuffix.test(file.name)) {
    throw new Error('请选择 PDF、Word、Excel、PPT、TXT、JPG、PNG 或 WebP 文件。')
  }
  const limit = /\.txt$/i.test(file.name) ? 8 : 50
  if (!Number.isFinite(file.size) || file.size <= 0) {
    throw new Error('微信未返回可读取的文件，请重新选择。')
  }
  if (file.size > limit * 1024 * 1024) {
    throw new Error('文件超过 ' + limit + ' MiB，请选择较小的文件。')
  }
}

export async function importedImage(path: string, size: number, name: string, index: number): Promise<ChosenFile> {
  if (!path) throw new Error('微信未返回照片文件，请重新选择。')
  if (imageSuffix.test(name)) return { path, size, name }
  let extension = imageSuffix.exec(path)?.[1].toLowerCase()
  if (!extension) {
    extension = await new Promise((resolve) => wx.getImageInfo({
      src: path,
      success: ({ type }) => {
        const format = String(type).toLowerCase()
        resolve(format === 'jpeg' ? 'jpg' : /^(jpg|png|webp)$/.test(format) ? format : undefined)
      },
      fail: () => resolve(undefined),
    }))
  }
  if (!extension) throw new Error('请选择 JPG、PNG 或 WebP 照片。')
  return { path, size, name: '照片 ' + (index + 1) + '.' + extension }
}

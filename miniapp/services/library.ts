import { PrintJob, PrintPreview } from './contracts'

export type LibraryMode = 'recent' | 'favorites' | 'works'
export type LibraryView = LibraryMode | 'history'
export const batchImportEvent = 'printStudioImportBatch'

export interface LibraryItem {
  assetId: string
  name: string
  mime: string
  pageCount?: number | null
  bytes: number
  sensitive: boolean
  favorite: boolean
  category?: string | null
  expiresAt?: string | null
  kind: string
}

export type BatchSelectionItem = Pick<LibraryItem, 'assetId' | 'name'>

export interface BatchImport {
  hubId: string
  files: BatchSelectionItem[]
}

export interface HistoryItem extends PrintJob {
  fileName?: string | null
  printerId?: string
  createdAt?: string
  canReprint?: boolean
}

export interface ReprintPreview extends PrintPreview {
  printerId: string
  mediaConfirmationRequired: boolean
}

export interface BatchPreview extends Omit<ReprintPreview, 'printerId'> {
  printerId: string | null
  assetId: string
  name: string
}

export interface LibraryPage<T> {
  items: T[]
  nextCursor?: string | null
}

export function pagePath(path: string, options: Record<string, string | number | undefined>): string {
  const query = Object.entries(options)
    .filter(([, value]) => value !== undefined && value !== '')
    .map(([key, value]) => encodeURIComponent(key) + '=' + encodeURIComponent(String(value)))
    .join('&')
  return query ? path + '?' + query : path
}

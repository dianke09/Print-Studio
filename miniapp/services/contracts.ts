export interface HubIdentity {
  hubId: string
  version: string
  transport: 'http' | 'https'
}

export interface PairCode {
  v: 1
  baseUrl: string
  hubId: string
  code: string
}

export interface PairSession {
  sessionId: string
  pollToken: string
  expiresAt: string
}

export interface PairClaim {
  state: 'pending' | 'approved' | 'rejected'
  token?: string
  hubId?: string
}

export interface Printer {
  id: string
  displayName: string
  status: string
  capVersion: string
  queueName?: string
  queueStatus?: string
  acceptingJobs?: boolean | null
  default?: boolean
  capabilityState?: 'verified' | 'automatic' | 'discovered'
  verifiedCombinations?: PrintCombination[]
  automaticCombinations?: PrintCombination[]
}

export interface PrinterInventory {
  printers: Printer[]
  discovery?: {
    state: 'ready' | 'empty' | 'unavailable' | 'error'
    code: 'CUPS_NO_QUEUES' | 'CUPS_NOT_MACOS' | 'CUPS_QUERY_FAILED' | null
  }
}

export interface Capability {
  id: string
  capVersion: string
  verifiedCombinations: PrintCombination[]
  automaticCombinations?: PrintCombination[]
}

export interface PrintCombination {
  spec: VerifiedSpec
  options: Record<string, string>
}

export interface VerifiedSpec {
  paper: string
  mediaType: string
  tray: string
  colorMode: string
  duplex: 'simplex' | 'long' | 'short'
  orientation: 'auto' | 'portrait' | 'landscape'
  scale: 'fit' | 'actual'
  quality: string
  borderless: boolean
}

export interface PrintSpec extends VerifiedSpec {
  printerId?: string
  copies: number
  collate: boolean
  pageRange: string
  pageOrder: 'asc' | 'desc'
  nUp: 1 | 2 | 4
  marginMm: [number, number, number, number]
}

export interface Asset {
  assetId: string
  name: string
  sha256: string
  size: number
  mime: string
  pageCount?: number
}

export interface ConversionTask {
  taskId: string
  state: 'Queued' | 'Running' | 'Succeeded' | 'Failed' | 'Cancelled'
  pdfAssetId?: string
  pageCount?: number
  warnings?: string[]
  cancelRequested?: boolean
  error?: { code: string; message: string; retryable: boolean; details?: unknown } | null
}

export interface PrintPreview {
  previewId: string
  readyAssetId: string
  readySha256: string
  capVersion: string
  expiresAt: string
  contentPages: number
  outputSides: number
  readyPageCount: number
  sheetsPerCopy: number
  totalSheets: number
  warnings: (string | { code: string; message?: string })[]
}

export interface PrintJob {
  jobId: string
  state: string
  spoolId?: string
  cancelRequested?: boolean
}

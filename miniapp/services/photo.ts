import { ConversionTask } from './contracts'

export interface PhotoPreset {
  id: string
  version: number
  label: string
  widthMm: number
  heightMm: number
  dpi: number
  pixelWidth: number
  pixelHeight: number
}

export interface PhotoPaper {
  id: 'a4' | '4r-inch' | '4r-metric' | '5r'
  label: string
  widthMm: number
  heightMm: number
}

export interface PhotoPresets {
  presets: PhotoPreset[]
  paperSizes: PhotoPaper[]
  mattingAvailable: boolean
}

export type PhotoAdjustment = 'brightness' | 'contrast' | 'saturation' | 'sharpness'
export type PhotoOperation = 'render' | 'layout' | 'matting'

export interface PhotoOutput {
  unit: 'mm' | 'px'
  width: number
  height: number
  dpi: number
  format: 'jpeg' | 'png'
  maxKB?: number
}

export interface PhotoRecipe {
  recipeVersion: 1
  cropNormalized?: [number, number, number, number]
  rotation: number
  flip: boolean
  resizeMode: 'fit' | 'fill' | 'stretch'
  background?: string
  adjustments: Record<PhotoAdjustment, number>
  outputSpec: PhotoOutput
}

export interface PhotoResult {
  assetId: string
  mime: string
  bytes: number
  widthPx?: number
  heightPx?: number
  widthMm?: number
  heightMm?: number
  dpi?: number
  effectiveDpi?: number
  pageCount?: number
  placedCount?: number
  paperWidthMm?: number
  paperHeightMm?: number
  orientation?: 'portrait' | 'landscape'
  cutMarks?: boolean
  warnings: string[]
}

export interface PhotoTask {
  taskId: string
  operation: PhotoOperation
  state: ConversionTask['state']
  cancelRequested: boolean
  result?: PhotoResult
  error?: ConversionTask['error']
}

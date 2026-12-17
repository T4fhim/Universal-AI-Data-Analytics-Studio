type Point = [string, number | null]
type Variant = 'line' | 'bars' | 'lollipop' | 'dashes'

export interface KpiProps {
  title: string
  label: string
  period: string
  value: number
  previous: number | null
  decimals: number
  variant: Variant
  points: Point[]
}

const VARIANTS: readonly Variant[] = ['line', 'bars', 'lollipop', 'dashes']
const MAX_POINTS = 10_000

export const isNumber = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value)
const isRecord = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value)

export function parseKpi(raw: unknown): KpiProps | null {
  if (!isRecord(raw) || raw.kind !== 'kpi') return null
  const { label, period, value, previous, decimals, variant, points, title } = raw
  if (typeof label !== 'string' || typeof period !== 'string' || !isNumber(value)) return null
  if (previous !== null && !isNumber(previous)) return null
  if (decimals !== 0 && decimals !== 2) return null
  if (typeof variant !== 'string' || !VARIANTS.includes(variant as Variant)) return null
  if (!Array.isArray(points) || points.length === 0 || points.length > MAX_POINTS) return null
  const parsed: Point[] = []
  for (const point of points) {
    if (!Array.isArray(point) || point.length !== 2 || typeof point[0] !== 'string') return null
    if (point[1] !== null && !isNumber(point[1])) return null
    parsed.push([point[0], point[1]])
  }
  const heading = isRecord(title) && typeof title.text === 'string' ? title.text : ''
  return { title: heading, label, period, value, previous, decimals, variant: variant as Variant, points: parsed }
}

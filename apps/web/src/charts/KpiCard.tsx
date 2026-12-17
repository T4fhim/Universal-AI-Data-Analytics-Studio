import { useId } from 'react'
import type { ReactElement } from 'react'
import { ChartDataTable } from './EChartsChart.tsx'
import { isNumber } from './kpiProps.ts'
import type { KpiProps } from './kpiProps.ts'
import { MAX_TABLE_ROWS } from './optionData.ts'

const WIDTH = 300
const HEIGHT = 64
const PAD = 4

function format(value: number, decimals: number): string {
  return new Intl.NumberFormat('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals }).format(value)
}

function Mini({ card, description }: { card: KpiProps; description: string }): ReactElement {
  const values = card.points.map(([, y]) => y)
  const known = values.filter(isNumber)
  const fromZero = card.variant !== 'line'
  const low = Math.min(...known, ...(fromZero ? [0] : []))
  const high = Math.max(...known, ...(fromZero ? [0] : []))
  const span = high - low || 1
  const n = values.length
  const step = (WIDTH - 2 * PAD) / Math.max(n, 1)
  const x = (i: number): number =>
    card.variant === 'line'
      ? PAD + (n > 1 ? (i * (WIDTH - 2 * PAD)) / (n - 1) : (WIDTH - 2 * PAD) / 2)
      : PAD + step * (i + 0.5)
  const y = (v: number): number => HEIGHT - PAD - ((v - low) / span) * (HEIGHT - 2 * PAD)
  const zero = y(Math.max(low, Math.min(0, high)))
  const marks: ReactElement[] = []
  const pattern = useId()

  if (card.variant === 'line') {
    let d = ''
    let open = false
    values.forEach((v, i) => {
      if (v === null) {
        open = false
        return
      }
      d += `${open ? 'L' : 'M'}${x(i).toFixed(2)} ${y(v).toFixed(2)}`
      open = true
    })
    marks.push(<path key="line" className="kpi-line" d={d} />)
    const last = values.findLastIndex((v) => v !== null)
    if (last >= 0) {
      const at = values[last] as number
      marks.push(<line key="dot" className="kpi-dot" x1={x(last)} x2={x(last)} y1={y(at)} y2={y(at)} />)
    }
  } else {
    values.forEach((v, i) => {
      if (v === null) return
      if (card.variant === 'lollipop') {
        marks.push(<line key={`s${i}`} className="kpi-stem" x1={x(i)} x2={x(i)} y1={zero} y2={y(v)} />)
        marks.push(<line key={`h${i}`} className="kpi-head" x1={x(i)} x2={x(i)} y1={y(v)} y2={y(v)} />)
        return
      }
      marks.push(
        <rect
          key={i}
          className="kpi-bar"
          fill={card.variant === 'dashes' ? `url(#${pattern})` : undefined}
          x={x(i) - step * 0.4}
          width={step * 0.8}
          y={Math.min(y(v), zero)}
          height={Math.max(Math.abs(zero - y(v)), 0.5)}
        />,
      )
    })
  }

  return (
    <svg className="kpi-mini" viewBox={`0 0 ${WIDTH} ${HEIGHT}`} preserveAspectRatio="none" role="img" aria-label={description}>
      {card.variant === 'dashes' && (
        <defs>
          <pattern id={pattern} patternUnits="userSpaceOnUse" width="4" height="5">
            <rect width="4" height="3" className="kpi-dash" />
          </pattern>
        </defs>
      )}
      {marks}
    </svg>
  )
}

export function KpiCard({ card, label, height }: { card: KpiProps; label: string; height?: number }): ReactElement {
  const value = format(card.value, card.decimals)
  const change = card.previous === null ? null : card.value - card.previous
  const direction = change === null ? 'none' : change > 0 ? 'up' : change < 0 ? 'down' : 'flat'
  const arrow = direction === 'up' ? '▲' : direction === 'down' ? '▼' : '='
  const delta =
    change === null ? '' : `${change > 0 ? '+' : change < 0 ? '−' : ''}${format(Math.abs(change), card.decimals)}`
  const spoken =
    change === null || card.previous === null
      ? ''
      : `${direction === 'flat' ? 'unchanged' : direction} ${format(Math.abs(change), card.decimals)} from ${format(card.previous, card.decimals)}`
  const latest = card.points.at(-1)?.[0] ?? ''
  const description = `${card.label} over ${card.points.length} ${card.period ? `${card.period} values` : 'rows'}${latest ? `, to ${latest}` : ''}`
  const rows = card.points.slice(0, MAX_TABLE_ROWS).map(([x, y]) => [x, y === null ? '' : String(y)])
  return (
    <figure className="chart chart-kpi" aria-label={label}>
      <div className="kpi-card" style={{ minHeight: height }}>
        {card.title && <p className="kpi-title">{card.title}</p>}
        <p className="kpi-label">{card.label}</p>
        <p className="kpi-value">{value}</p>
        {change !== null && (
          <p className="kpi-delta" data-direction={direction}>
            <span aria-hidden="true">
              {arrow} {delta}
            </span>
            <span className="visually-hidden">{spoken}</span>
          </p>
        )}
        <Mini card={card} description={description} />
      </div>
      <ChartDataTable table={{ headers: [card.period || 'Row', card.label], rows, total: card.points.length }} label={label} />
    </figure>
  )
}

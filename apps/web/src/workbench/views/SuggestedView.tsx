// The Chart tab of the Visualize area: the "Suggested" shelf and the chart a suggestion became (chart
// intelligence CI.6, plans/phase-4-chart-intelligence.md section 5).
//
// What the shelf shows is the dataset's stored suggestion set (made by a job when the dataset was created, so
// opening the tab costs one read; while that job runs the shelf follows its event stream), or, after "Suggest
// for <column>", the server's ranking again for that one column. Each card says what the chart is, which columns
// it uses and why it was suggested, in words. The score and the terms behind it are in a closed disclosure: the
// workbench has no expertise levels yet (the desktop shell kept "how it was calculated" closed for most levels,
// assets/ui-contract), so the reason is the default and the arithmetic is one click away. "Add chart" saves the
// suggestion exactly as it came (the server checks it against the dataset again) and draws it above the shelf
// through ChartView's renderer ladder.
//
// Why the cards are a list of text and not thumbnails: a thumbnail is a render per card (a throttled request
// each) and says less to a screen reader than the sentence the recommender already wrote.
//
// What the shelf remembers (its column focus, the chart it drew) lives in the query cache, not in this view
// (`useShelf`): the view unmounts whenever its tab or pane is hidden. Two polite status lines are always mounted
// (a live region added together with its text is often not read): one says where the shelf stands, derived
// from state, and one carries the outcome of an action. The shelf never moves focus on its own, except back to
// its heading when the control that had focus (Retry) is replaced by what it fetched.
import { useId, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { messageOf } from '../../api/client.ts'
import type { ChartRenderOut, SuggestionOut } from '../../api/client.ts'
import { acceptSuggestion, keys, meQuery, setShelfOf, useChartRender, useFocusedSuggestions, useJobEnd, useRecommendations, useShelf } from '../../api/queries.ts'
import type { Scope } from '../../api/queries.ts'
import { Button } from '../../components/controls.tsx'
import { ChartView } from '../../charts/ChartView.tsx'
import type { ChartPayload } from '../../charts/ChartView.tsx'
import type { Figure } from '../../charts/skin.ts'
import { useWorkbenchData } from '../dataContext.ts'

// The score terms of the recommender (uadas_core/visualization/chart_recommender.py), each 0 to 1, in words. A
// term this list does not know is still shown, under its own name: the server may add one before the client.
const TERM_LABEL: Record<string, string> = {
  fit: 'Fits the columns',
  effectiveness: 'Reads accurately',
  intent_match: 'Matches the question',
  signal: 'Shows a pattern',
  readability: 'Stays readable',
  coverage: 'Covers the data',
  diversity: 'Differs from the ones above',
}

// The longest title the API stores (web/charts.py Title).
const TITLE_MAX = 255

// "Pie chart", or "Pie chart (donut)" for a variant, so two variants of one chart never share a name.
function chartName(suggestion: SuggestionOut): string {
  const words = suggestion.chart_type.replace(/_/g, ' ')
  const variant = suggestion.variant ? ` (${suggestion.variant.replace(/_/g, ' ')})` : ''
  return `${words.charAt(0).toUpperCase()}${words.slice(1)} chart${variant}`
}

function titleOf(suggestion: SuggestionOut): string {
  // By code point, not UTF-16 unit: a cut through a surrogate pair would send the server an unpaired half.
  return Array.from(`${chartName(suggestion)} of ${suggestion.columns.join(', ')}`).slice(0, TITLE_MAX).join('')
}

function keyOf(suggestion: SuggestionOut): string {
  return `${suggestion.chart_type}:${suggestion.variant ?? ''}:${suggestion.columns.join('\u0000')}`
}

// The figure is the API's plain Plotly JSON. The schema types it as an open object, so its one structural need (a
// `data` array) is checked here: a figure without one would throw inside the renderer, with no boundary above it.
function payloadOf(render: ChartRenderOut): ChartPayload | null {
  if (!Array.isArray(render.figure.data)) return null
  const figure = render.figure as unknown as Figure
  if (render.plan.renderer === 'echarts' && render.option) return { renderer: 'echarts', option: render.option, fallback: figure }
  if (render.plan.renderer === 'component' && render.option) return { renderer: 'component', option: render.option, fallback: figure }
  return { renderer: 'plotly', figure }
}

interface AcceptVars {
  scope: Scope
  datasetId: string
  suggestion: SuggestionOut
}

export function SuggestedView() {
  const { scope, active, summary, cell } = useWorkbenchData()
  const queryClient = useQueryClient()
  const datasetId = active?.id ?? null
  const headingRef = useRef<HTMLHeadingElement>(null)
  const chartRef = useRef<HTMLElement>(null)
  const [said, setSaid] = useState({ text: '', datasetId: '', n: 0 })
  const say = (text: string, about: string) => setSaid((prev) => ({ text, datasetId: about, n: prev.n + 1 }))

  const { shelf, setShelf } = useShelf(scope, datasetId)
  // Saving a chart needs the editor role (the accept route checks it); a viewer gets the suggestions without the
  // button that would always be refused. The membership is the one the data provider works in (its first).
  const me = useQuery(meQuery)
  const canSave = me.data ? me.data.memberships.find((m) => m.organization.id === scope?.orgId)?.role !== 'viewer' : false
  const focus = shelf.focus
  const selectedColumn = summary?.columns[cell.col]?.name ?? null

  const recommendations = useRecommendations(scope, datasetId)
  const pendingJob = recommendations.data?.state === 'pending' ? (recommendations.data.job_id ?? null) : null
  useJobEnd(scope, pendingJob, scope && datasetId ? keys.recommendations(scope, datasetId) : [])
  const focused = useFocusedSuggestions(scope, datasetId, focus)
  const render = useChartRender(scope, shelf.chart?.id ?? null)
  const reductionJob = render.data?.reduction === 'pending' ? (render.data.reduction_job_id ?? null) : null
  useJobEnd(scope, reductionJob, scope && shelf.chart ? keys.render(scope, shelf.chart.id) : [])

  // The scope and dataset travel with the request, so a reply that lands after another dataset became active (or
  // after this view unmounted) is filed under the dataset it was for and is not shown or announced on another.
  const accept = useMutation({
    mutationFn: ({ scope: s, datasetId: d, suggestion }: AcceptVars) => acceptSuggestion(s, d, suggestion, titleOf(suggestion)),
    onSuccess: (chart, { scope: s, datasetId: d }) => {
      setShelfOf(queryClient, keys.shelf(s, d), { chart: { id: chart.id, title: chart.title } })
      say(`${chart.title} added, shown above the suggestions`, d)
      requestAnimationFrame(() => chartRef.current?.scrollIntoView({ block: 'nearest' }))
    },
    onError: (error, { datasetId: d }) => say(messageOf(error), d),
  })
  const acceptingHere = accept.isPending && accept.variables?.datasetId === datasetId
  const acceptError = accept.isError && accept.variables?.datasetId === datasetId ? messageOf(accept.error) : null

  const payload = useMemo(() => (render.data ? payloadOf(render.data) : null), [render.data])

  if (!active || !scope || !datasetId) return <p className="empty">Upload a file to see the charts suggested for it.</p>

  const set = recommendations.data
  const list = focus ? focused.data : set?.state === 'ready' ? set.suggestions : undefined

  const retry = () => {
    void recommendations.refetch().then((result) => {
      if (!result.isError) headingRef.current?.focus()
    })
  }

  // One sentence for where the shelf stands: shown when there are no cards, and always in the status line.
  let state: string
  let retryable = false
  if (!set && recommendations.isError) {
    state = messageOf(recommendations.error)
    retryable = true
  } else if (!set || set.state === 'pending') state = 'Looking at the columns to suggest charts…'
  else if (set.state === 'disabled') state = 'Chart suggestions are turned off.'
  else if (set.state === 'unavailable' || set.state === 'missing') state = 'Charts could not be suggested for this dataset.'
  else if (focus && focused.isError) state = messageOf(focused.error)
  else if (!list) state = `Ranking the charts for ${focus}…`
  else if (list.length === 0) state = focus ? `No suggested chart shows ${focus}.` : 'No chart suits this dataset yet.'
  else if (focus) state = `Showing ${list.length} suggested ${list.length === 1 ? 'chart' : 'charts'} for ${focus}.`
  else state = `${list.length} ${list.length === 1 ? 'chart' : 'charts'} suggested.`

  const chart = shelf.chart
  return (
    <div className="view suggested">
      {chart && (
        <section className="plot-frame" aria-labelledby="suggested-chart-title" ref={chartRef}>
          <div className="plot-well">
            <h2 className="plot-title" id="suggested-chart-title">
              {chart.title}
            </h2>
            {render.isError && (
              <p className="shelf-note">
                {messageOf(render.error)}{' '}
                <Button aria-disabled={render.isFetching || undefined} onClick={() => !render.isFetching && void render.refetch()}>
                  Draw again
                </Button>
              </p>
            )}
            {!render.data && !render.isError && <p className="shelf-note">Drawing the chart…</p>}
            {render.data && !payload && <p className="shelf-note">The chart could not be drawn.</p>}
            {render.data && payload && (
              <>
                <ChartView payload={payload} label={chart.title} height={320} />
                {render.data.sampled && (
                  <p className="dim shelf-note">
                    Drawn from the first {render.data.rows_used.toLocaleString('en')} of {render.data.rows_total.toLocaleString('en')} rows.
                  </p>
                )}
              </>
            )}
          </div>
        </section>
      )}
      <section className="plot-frame" aria-labelledby="suggested-title">
        <div className="plot-well">
          <div className="shelf-head">
            <h2 className="plot-title" id="suggested-title" ref={headingRef} tabIndex={-1}>
              {focus ? `Suggested charts for ${focus}` : 'Suggested charts'}
            </h2>
            {focus ? (
              <Button className="shelf-wide" onClick={() => setShelf({ focus: null })}>
                Show all suggestions
              </Button>
            ) : (
              selectedColumn &&
              set?.state === 'ready' && (
                <Button className="shelf-wide" onClick={() => setShelf({ focus: selectedColumn })}>
                  Suggest for {selectedColumn}
                </Button>
              )
            )}
          </div>
          {set?.state === 'ready' && set.partial && !focus && (
            <p className="dim shelf-note">Suggested from part of the data: the file took too long to profile in full.</p>
          )}
          {acceptError && <p className="shelf-note shelf-error">{acceptError}</p>}
          {me.data && !canSave && list && list.length > 0 && <p className="dim shelf-note">Viewers can see suggestions; an editor saves them as charts.</p>}
          {list && list.length > 0 ? (
            // role="list": list-style: none drops the list semantics in Safari with VoiceOver otherwise.
            <ol className="shelf-list" role="list">
              {list.map((suggestion) => (
                <SuggestionCard
                  key={keyOf(suggestion)}
                  suggestion={suggestion}
                  busy={acceptingHere}
                  canSave={canSave}
                  onAccept={() => accept.mutate({ scope, datasetId, suggestion })}
                />
              ))}
            </ol>
          ) : (
            <p className="shelf-note">
              {state}
              {retryable && (
                <>
                  {' '}
                  <Button aria-disabled={recommendations.isFetching || undefined} onClick={() => !recommendations.isFetching && retry()}>
                    Retry
                  </Button>
                </>
              )}
            </p>
          )}
        </div>
      </section>
      <p role="status" className="visually-hidden">
        {state}
      </p>
      <p role="status" className="visually-hidden">
        <span key={said.n}>{said.datasetId === datasetId ? said.text : ''}</span>
      </p>
    </div>
  )
}

interface SuggestionCardProps {
  suggestion: SuggestionOut
  busy: boolean
  canSave: boolean
  onAccept: () => void
}

// The Add button is aria-disabled, not disabled, while a request runs: a disabled button that has focus drops it
// to the page.
function SuggestionCard({ suggestion, busy, canSave, onAccept }: SuggestionCardProps) {
  const nameId = useId()
  const terms = Object.entries(suggestion.terms ?? {})
  return (
    <li className="shelf-card">
      <h3 className="shelf-name" id={nameId}>
        {chartName(suggestion)}
        <span className="dim"> of {suggestion.columns.join(', ')}</span>
      </h3>
      <p className="shelf-reason">{suggestion.reason}</p>
      {terms.length > 0 && (
        <details className="shelf-terms">
          <summary aria-describedby={nameId}>Score {suggestion.score.toFixed(1)} out of 10, how it was reached</summary>
          <dl>
            {terms.map(([term, value]) => (
              <div key={term} className="shelf-term">
                <dt>{TERM_LABEL[term] ?? term.replace(/_/g, ' ')}</dt>
                <dd>{value.toFixed(2)}</dd>
              </div>
            ))}
          </dl>
          <p className="dim shelf-scale">Each term runs from 0 to 1; the score weighs them and scales the sum to 10.</p>
        </details>
      )}
      {canSave && <Button className="shelf-add" aria-disabled={busy || undefined} aria-label={`Add chart: ${titleOf(suggestion)}`} onClick={busy ? undefined : onAccept}>
        Add chart
      </Button>}
    </li>
  )
}

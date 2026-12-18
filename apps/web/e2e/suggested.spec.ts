// The Suggested shelf end to end (chart intelligence CI.6): upload a file, the suggestions appear in the
// Visualize area, one is accepted, the chart it became is drawn. Plus the shelf's golden and an axe check.
//
// Why the API is mocked here and not run: the Playwright runs use the Vite dev server alone (no Django, no
// worker, no object store), in the pinned container. The routes below answer with the shapes of
// apps/api/openapi.json (the same types the client is compiled against), and the server side of each one has
// its own tests in apps/api/tests (test_web_recommendations.py: ready, pending, start, select, accept and the
// job's event stream). What this spec proves is the client: that it follows a pending set to ready, shows the
// reasons, sends a suggestion back unchanged, and draws what the render route returns.
import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'
import type { Page, Route } from '@playwright/test'
import type { components } from '../src/api/schema.d.ts'

type Schemas = components['schemas']

const ORG = '00000000-0000-4000-8000-000000000001'
const PROJECT = '00000000-0000-4000-8000-000000000002'
const DATASET = '00000000-0000-4000-8000-000000000003'
const UPLOAD_JOB = '00000000-0000-4000-8000-000000000004'
const RECOMMEND_JOB = '00000000-0000-4000-8000-000000000005'
const CHART = '00000000-0000-4000-8000-000000000006'
const CREATED = '2026-12-15T09:00:00Z'

const CSV = 'region,revenue,orders\nNorth,36705,412\nSouth,30044,388\nEast,28173,301\nWest,34487,397\nCentral,11756,140\n'

const DATASET_OUT: Schemas['DatasetOut'] = {
  id: DATASET,
  project_id: PROJECT,
  name: 'sales.csv',
  source_format: 'csv',
  parent_dataset_id: null,
  derivation_description: '',
  row_count: 5,
  column_count: 3,
  sha256: '0'.repeat(64),
  created_at: CREATED,
}

const SUMMARY: Schemas['SummaryOut'] = {
  row_count: 5,
  column_count: 3,
  columns: [
    { name: 'region', dtype: 'string', null_count: 0, min: 'Central', max: 'West' },
    { name: 'revenue', dtype: 'int64', null_count: 0, min: '11756', max: '36705' },
    { name: 'orders', dtype: 'int64', null_count: 0, min: '140', max: '412' },
  ],
}

const SUGGESTIONS: Schemas['SuggestionOut'][] = [
  {
    chart_type: 'bar',
    params: { category_column: 'region', value_column: 'revenue' },
    columns: ['region', 'revenue'],
    reason: 'Compares revenue across the 5 regions; a bar is read most accurately for that.',
    score: 8.6,
    variant: null,
    intent: 'comparison',
    terms: { fit: 1, effectiveness: 0.9, intent_match: 1, signal: 0.72, readability: 1, coverage: 0.5, diversity: 1 },
  },
  {
    chart_type: 'scatter',
    params: { x_column: 'orders', y_column: 'revenue' },
    columns: ['orders', 'revenue'],
    reason: 'Revenue rises with orders (a strong positive relationship).',
    score: 8.1,
    variant: null,
    intent: 'relationship',
    terms: { fit: 1, effectiveness: 0.85, intent_match: 1, signal: 0.93, readability: 0.9, coverage: 0.5, diversity: 0.9 },
  },
  {
    chart_type: 'pie',
    params: { category_column: 'region', value_column: 'orders' },
    columns: ['region', 'orders'],
    reason: 'Shows how the orders split across the regions.',
    score: 6.2,
    variant: null,
    intent: 'composition',
    terms: { fit: 0.9, effectiveness: 0.5, intent_match: 1, signal: 0.4, readability: 0.8, coverage: 0.5, diversity: 0.8 },
  },
]

const REGIONS = ['North', 'South', 'East', 'West', 'Central']
const REVENUE = [36705, 30044, 28173, 34487, 11756]

const RENDER: Schemas['ChartRenderOut'] = {
  figure: { data: [{ type: 'bar', x: REGIONS, y: REVENUE }], layout: {} },
  option: {
    xAxis: { type: 'category', data: REGIONS },
    yAxis: { type: 'value' },
    series: [{ type: 'bar', name: 'revenue', data: REVENUE }],
  },
  rows_used: 5,
  rows_total: 5,
  sampled: false,
  plan: { renderer: 'echarts', strategy: 'as_is', reason: 'within_limit' },
  reduction: null,
  reduction_reason: null,
  reduction_job_id: null,
}

interface Calls {
  accepted: unknown[]
  recommendationReads: number
  streams: number
}

// One stateful fake of the API for one test: no datasets until the upload's job has run, and a suggestion set
// that stays pending until the client has opened the job's event stream (which reports the job succeeded), so
// the shelf can only fill by following the stream: the fallback poll is 10 s, past the 8 s the first test allows.
interface FakeOptions {
  role?: 'editor' | 'viewer'
  // The accept route's answer when it refuses: a status and the API's closed message.
  refuseAccept?: { status: number; message: string }
  disabled?: boolean
}

async function fakeApi(page: Page, options: FakeOptions = {}): Promise<Calls> {
  const calls: Calls = { accepted: [], recommendationReads: 0, streams: 0 }
  let uploaded = false
  const json = (route: Route, body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

  // A predicate, not the glob '**/api/**': that would also catch the dev server's own /src/api/*.ts modules.
  await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
    const request = route.request()
    const { pathname } = new URL(request.url())
    const method = request.method()
    const project = `/api/organizations/${ORG}/projects/${PROJECT}`
    const dataset = `${project}/datasets/${DATASET}`

    if (pathname === '/api/auth/browser/v1/config') return json(route, { status: 200, data: {} })
    if (pathname === '/api/auth/browser/v1/auth/session') {
      return json(route, { status: 200, data: { user: { id: '1', email: 'analyst@example.com', display: 'Analyst' } } })
    }
    if (pathname === '/api/me') {
      return json(route, {
        user: { id: '1', email: 'analyst@example.com', display_name: 'Analyst' },
        memberships: [{ id: '7', organization: { id: ORG, name: 'Example', slug: 'example' }, role: options.role ?? 'editor' }],
      })
    }
    if (pathname === `/api/organizations/${ORG}/projects`) {
      return json(route, { items: [{ id: PROJECT, name: 'Untitled project', created_at: CREATED }], total: 1, limit: 50, offset: 0 })
    }
    if (pathname === `${project}/datasets`) {
      const items = uploaded ? [DATASET_OUT] : []
      return json(route, { items, total: items.length, limit: 200, offset: 0 })
    }
    if (pathname === `${project}/datasets/upload` && method === 'POST') {
      return json(route, { job_id: UPLOAD_JOB, dataset_id: DATASET, status: 'queued' }, 202)
    }
    if (pathname === `${project}/jobs/${UPLOAD_JOB}`) {
      uploaded = true
      return json(route, {
        id: UPLOAD_JOB,
        project_id: PROJECT,
        kind: 'ingest_dataset',
        status: 'succeeded',
        progress: 100,
        message: '',
        error_code: '',
        error_message: '',
        cancel_requested: false,
        created_at: CREATED,
        started_at: CREATED,
        finished_at: CREATED,
        dataset_id: DATASET,
      })
    }
    if (pathname === `${dataset}/summary`) return json(route, SUMMARY)
    if (pathname === `${dataset}/preview`) {
      const rows = CSV.trim().split('\n').slice(1).map((line) => line.split(','))
      return json(route, {
        columns: SUMMARY.columns.map(({ name, dtype }) => ({ name, dtype })),
        rows,
        total_rows: rows.length,
        offset: 0,
        limit: 200,
        sort: null,
        descending: false,
      })
    }
    if (pathname === `${dataset}/recommendations` && method === 'GET') {
      calls.recommendationReads += 1
      if (options.disabled) return json(route, { state: 'disabled', suggestions: [], job_id: null, partial: false })
      if (calls.streams === 0) return json(route, { state: 'pending', suggestions: [], job_id: RECOMMEND_JOB, partial: false })
      return json(route, { state: 'ready', suggestions: SUGGESTIONS, job_id: RECOMMEND_JOB, fingerprint_hash: 'f'.repeat(64), partial: false })
    }
    if (pathname === `${dataset}/recommendations/select` && method === 'POST') {
      const { columns } = request.postDataJSON() as { columns: string[] }
      return json(route, SUGGESTIONS.filter((s) => s.columns.includes(columns[0])))
    }
    if (pathname === `${dataset}/recommendations/accept` && method === 'POST') {
      const body = request.postDataJSON() as Schemas['AcceptIn']
      calls.accepted.push(body)
      if (options.refuseAccept) return json(route, { error: { code: 'invalid', message: options.refuseAccept.message } }, options.refuseAccept.status)
      return json(
        route,
        { id: CHART, project_id: PROJECT, dataset_id: DATASET, chart_type: body.chart_type, title: body.title ?? '', spec: body.spec ?? {}, created_at: CREATED } satisfies Schemas['ChartOut'],
        201,
      )
    }
    if (pathname === `${project}/jobs/${RECOMMEND_JOB}/events`) {
      calls.streams += 1
      const job = { job_id: RECOMMEND_JOB, status: 'succeeded', progress: 100, message: '', error_code: '' }
      return route.fulfill({ status: 200, contentType: 'text/event-stream', body: `retry: 1000\n\nid: 2\nevent: job\ndata: ${JSON.stringify(job)}\n\n` })
    }
    if (pathname === `${project}/charts/${CHART}/render` && method === 'POST') return json(route, RENDER)
    return json(route, { error: { code: 'not_found', message: 'Not found.' } }, 404)
  })
  return calls
}

async function uploadAndOpenVisualize(page: Page) {
  await page.goto('/')
  const chooser = page.waitForEvent('filechooser')
  await page.getByRole('button', { name: 'Open a file...' }).click()
  await (await chooser).setFiles({ name: 'sales.csv', mimeType: 'text/csv', buffer: Buffer.from(CSV) })
  await expect(page.getByRole('grid')).toBeVisible()
  await page.getByRole('menuitem', { name: 'View' }).click()
  await page.getByRole('menuitemradio', { name: 'Visualize' }).click()
}

test('upload, the suggestions appear, accept one, the chart is drawn', async ({ page }) => {
  const calls = await fakeApi(page)
  await uploadAndOpenVisualize(page)

  const shelf = page.getByRole('region', { name: 'Suggested charts', exact: true })
  // The first read answers "pending": the shelf follows the job's event stream and reads again when it ends.
  const cards = shelf.getByRole('listitem')
  await expect(cards).toHaveCount(3, { timeout: 8_000 })
  expect(calls.streams).toBeGreaterThanOrEqual(1)
  expect(calls.recommendationReads).toBeGreaterThanOrEqual(2)
  await expect(cards.first()).toContainText('Bar chart of region, revenue')
  await expect(cards.first()).toContainText('Compares revenue across the 5 regions')

  // The score is behind a closed disclosure; opening it shows the terms in words.
  await expect(cards.first().getByText('Matches the question')).toBeHidden()
  await cards.first().getByText('Score 8.6 out of 10, how it was reached').click()
  await expect(cards.first().getByText('Matches the question')).toBeVisible()

  await cards.first().getByRole('button', { name: 'Add chart: Bar chart of region, revenue' }).click()
  const chart = page.getByRole('region', { name: 'Bar chart of region, revenue', exact: true })
  await expect(chart.locator('canvas').first()).toBeVisible()
  // The suggestion went back exactly as it came: the server checks it, the client never edits it.
  expect(calls.accepted).toEqual([{ chart_type: 'bar', title: 'Bar chart of region, revenue', spec: { category_column: 'region', value_column: 'revenue' } }])
})

test('suggest for the selected column narrows the shelf, and show all restores it', async ({ page }) => {
  await fakeApi(page)
  await uploadAndOpenVisualize(page)
  const shelf = page.getByRole('region', { name: 'Suggested charts', exact: true })
  await expect(shelf.getByRole('listitem')).toHaveCount(3)

  // The selected cell starts on the first column's header, so the first column is the one offered.
  await shelf.getByRole('button', { name: 'Suggest for region' }).click()
  const focused = page.getByRole('region', { name: 'Suggested charts for region', exact: true })
  await expect(focused.getByRole('listitem')).toHaveCount(2)
  await focused.getByRole('button', { name: 'Show all suggestions' }).click()
  await expect(page.getByRole('region', { name: 'Suggested charts', exact: true }).getByRole('listitem')).toHaveCount(3)
})

test('the Visualize area has no axe violations', async ({ page }) => {
  await fakeApi(page)
  await uploadAndOpenVisualize(page)
  await expect(page.getByRole('region', { name: 'Suggested charts', exact: true }).getByRole('listitem')).toHaveCount(3)
  await page.getByRole('button', { name: 'Add chart: Bar chart of region, revenue' }).click()
  await expect(page.getByRole('region', { name: 'Bar chart of region, revenue', exact: true }).locator('canvas').first()).toBeVisible()
  await page.getByText('Score 8.6 out of 10, how it was reached').click()

  const tags = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']
  const found = (results: { violations: { id: string; nodes: { target: unknown[] }[] }[] }) =>
    results.violations.map(({ id, nodes }) => ({ id, targets: nodes.map((node) => node.target.join(' ')) }))

  // The pane the shelf and the chart are in: every rule.
  expect(found(await new AxeBuilder({ page }).include('#pane-profile').withTags(tags).analyze())).toEqual([])
  // The rest of the window: every rule but target-size. The chrome's 16-18 px controls (decision 8) carry an
  // invisible 24 px hit area (a ::after box, components.css and workbench.css) that axe does not measure, so it
  // reports the menu trigger and the Open file button; 2.5.8 for the chrome is an open item of
  // plans/phase-4-design-reference.md, not something this step changes.
  expect(found(await new AxeBuilder({ page }).withTags(tags).disableRules(['target-size']).analyze())).toEqual([])
})

test('golden: the Suggested shelf', async ({ page }) => {
  await fakeApi(page)
  await uploadAndOpenVisualize(page)
  const shelf = page.getByRole('region', { name: 'Suggested charts', exact: true })
  await expect(shelf.getByRole('listitem')).toHaveCount(3)
  await shelf.getByText('Score 8.6 out of 10, how it was reached').click()
  await page.evaluate(() => document.fonts.ready)
  await page.mouse.move(0, 0)
  await expect(shelf).toHaveScreenshot('suggested-shelf.png')
})

test('the drawn chart and the column focus survive leaving the tab', async ({ page }) => {
  await fakeApi(page)
  await uploadAndOpenVisualize(page)
  await page.getByRole('button', { name: 'Add chart: Bar chart of region, revenue' }).click()
  await expect(page.getByRole('region', { name: 'Bar chart of region, revenue', exact: true }).locator('canvas').first()).toBeVisible()
  await page.getByRole('region', { name: 'Suggested charts', exact: true }).getByRole('button', { name: 'Suggest for region' }).click()
  await expect(page.getByRole('region', { name: 'Suggested charts for region', exact: true }).getByRole('listitem')).toHaveCount(2)

  // Analyze shows the Profile tab of the same pane, which unmounts the Chart tab's view.
  await page.getByRole('menuitem', { name: 'View' }).click()
  await page.getByRole('menuitemradio', { name: 'Analyze' }).click()
  await expect(page.getByRole('region', { name: 'Suggested charts for region', exact: true })).toHaveCount(0)
  await page.getByRole('menuitem', { name: 'View' }).click()
  await page.getByRole('menuitemradio', { name: 'Visualize' }).click()

  await expect(page.getByRole('region', { name: 'Bar chart of region, revenue', exact: true }).locator('canvas').first()).toBeVisible()
  await expect(page.getByRole('region', { name: 'Suggested charts for region', exact: true }).getByRole('listitem')).toHaveCount(2)
})

test('a refused accept is shown, and the button keeps focus', async ({ page }) => {
  await fakeApi(page, { refuseAccept: { status: 422, message: 'A column is the wrong kind for its place in this chart.' } })
  await uploadAndOpenVisualize(page)
  const add = page.getByRole('button', { name: 'Add chart: Bar chart of region, revenue' })
  await add.click()
  await expect(page.getByRole('region', { name: 'Suggested charts', exact: true }).getByText('A column is the wrong kind for its place in this chart.')).toBeVisible()
  await expect(add).toBeFocused()
  await expect(page.getByRole('region', { name: 'Bar chart of region, revenue', exact: true })).toHaveCount(0)
  // The error line has a colour of its own: its contrast is checked here, where it is showing.
  const results = await new AxeBuilder({ page }).include('#pane-profile').withTags(['wcag2a', 'wcag2aa', 'wcag21aa', 'wcag22aa']).analyze()
  expect(results.violations.map(({ id }) => id)).toEqual([])
})

test('an accepted chart falls back to Plotly when the ECharts chunk cannot load', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  let aborted = 0
  await page.route(/echarts-bundle|\.vite\/deps\/echarts/, (route) => {
    aborted += 1
    return route.abort()
  })
  await fakeApi(page)
  await uploadAndOpenVisualize(page)
  await page.getByRole('button', { name: 'Add chart: Bar chart of region, revenue' }).click()
  const chart = page.getByRole('region', { name: 'Bar chart of region, revenue', exact: true })
  await expect(chart.locator('.main-svg').first()).toBeVisible()
  await expect(chart.locator('.chart-note')).toHaveText(/fallback/i)
  await expect(chart.locator('canvas')).toHaveCount(0)
  await expect(page.getByRole('region', { name: 'Suggested charts', exact: true }).getByRole('listitem')).toHaveCount(3)
  expect(aborted).toBeGreaterThan(0)
  expect(errors).toEqual([])
})

test('turned off, the shelf says so and follows no job', async ({ page }) => {
  const calls = await fakeApi(page, { disabled: true })
  await uploadAndOpenVisualize(page)
  const shelf = page.getByRole('region', { name: 'Suggested charts', exact: true })
  await expect(shelf.getByText('Chart suggestions are turned off.')).toBeVisible()
  await expect(shelf.getByRole('listitem')).toHaveCount(0)
  await expect(shelf.getByRole('button')).toHaveCount(0)
  expect(calls.streams).toBe(0)
})

test('a viewer sees the suggestions without the save button', async ({ page }) => {
  await fakeApi(page, { role: 'viewer' })
  await uploadAndOpenVisualize(page)
  const shelf = page.getByRole('region', { name: 'Suggested charts', exact: true })
  await expect(shelf.getByRole('listitem')).toHaveCount(3)
  await expect(shelf.getByRole('button', { name: /^Add chart/ })).toHaveCount(0)
  await expect(shelf.getByText('Viewers can see suggestions; an editor saves them as charts.')).toBeVisible()
})

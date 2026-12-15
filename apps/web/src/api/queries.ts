// Server state for the workbench: fetchers, query keys and hooks (TanStack Query).
//
// Why these keys carry the whole scope (organization, project, dataset, sort, page): the cache
// must never answer for another tenant or another sort order. Datasets are immutable once
// ingested (a cleaning step creates a *new* dataset), so summaries and preview pages never go
// stale and are kept for good (`staleTime: Infinity`); only the dataset list is refetched.
import { useEffect } from 'react'
import { queryOptions, skipToken, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { api, ApiError, unwrap } from './client'
import type { ChartRenderOut, DatasetOut, JobOut, RecommendationsOut, SuggestionOut } from './client'
import { loadSession } from './auth'
import type { AuthState } from './auth'

// The API caps a preview page at 200 rows: use all of it, so scrolling costs as few requests as
// possible (preview and summary share a 120/min budget).
export const PAGE_SIZE = 200

// The API rejects a preview offset above 1,000,000 (apps/api web/config.py max_offset), so the
// last page a client can ask for starts there: rows past this count cannot be paged to.
export const MAX_PREVIEW_ROWS = 1_000_000 + PAGE_SIZE

export interface Scope {
  orgId: string
  projectId: string
}

export interface Sort {
  column: string
  descending: boolean
}

const path = (scope: Scope) => ({ org_id: scope.orgId, project_id: scope.projectId })

export const keys = {
  session: ['session'] as const,
  me: ['me'] as const,
  projects: (orgId: string | null) => ['projects', orgId] as const,
  datasets: (scope: Scope) => ['datasets', scope.orgId, scope.projectId] as const,
  summary: (scope: Scope, datasetId: string) => ['summary', scope.orgId, scope.projectId, datasetId] as const,
  preview: (scope: Scope, datasetId: string, sort: Sort | null, page: number) =>
    ['preview', scope.orgId, scope.projectId, datasetId, sort?.column ?? null, sort?.descending ?? false, page] as const,
  recommendations: (scope: Scope, datasetId: string) => ['recommendations', scope.orgId, scope.projectId, datasetId] as const,
  focused: (scope: Scope, datasetId: string, column: string) =>
    ['recommendations-for', scope.orgId, scope.projectId, datasetId, column] as const,
  render: (scope: Scope, chartId: string) => ['render', scope.orgId, scope.projectId, chartId] as const,
  shelf: (scope: Scope, datasetId: string) => ['shelf', scope.orgId, scope.projectId, datasetId] as const,
}

// Tenant data must not outlive the session it was fetched under: everything but the session
// itself is dropped on sign-in, sign-out and when the server says the session has ended.
export function dropTenantData(client: QueryClient) {
  client.removeQueries({ predicate: (query) => query.queryKey[0] !== 'session' })
}

export function expireSession(client: QueryClient) {
  dropTenantData(client)
  client.setQueryData<AuthState>(keys.session, { authenticated: false })
}

export const sessionQuery = queryOptions({ queryKey: keys.session, queryFn: loadSession, staleTime: Infinity, retry: false })

export const meQuery = queryOptions({
  queryKey: keys.me,
  queryFn: () => unwrap(api.GET('/api/me')),
  staleTime: 5 * 60_000,
})

export const projectsQuery = (orgId: string | null) =>
  queryOptions({
    queryKey: keys.projects(orgId),
    queryFn: orgId ? () => unwrap(api.GET('/api/organizations/{org_id}/projects', { params: { path: { org_id: orgId } } })) : skipToken,
  })

export function createProject(orgId: string, name: string) {
  return unwrap(api.POST('/api/organizations/{org_id}/projects', { params: { path: { org_id: orgId } }, body: { name } }))
}

export const datasetsQuery = (scope: Scope | null) =>
  queryOptions({
    queryKey: scope ? keys.datasets(scope) : ['datasets', null],
    queryFn: scope
      ? () => unwrap(api.GET('/api/organizations/{org_id}/projects/{project_id}/datasets', { params: { path: path(scope), query: { limit: 200 } } }))
      : skipToken,
  })

export function useSummary(scope: Scope | null, datasetId: string | null) {
  return useQuery({
    queryKey: scope && datasetId ? keys.summary(scope, datasetId) : ['summary', null],
    queryFn:
      scope && datasetId
        ? () =>
            unwrap(
              api.GET('/api/organizations/{org_id}/projects/{project_id}/datasets/{dataset_id}/summary', {
                params: { path: { ...path(scope), dataset_id: datasetId } },
              }),
            )
        : skipToken,
    staleTime: Infinity,
  })
}

function fetchPreview(scope: Scope, datasetId: string, sort: Sort | null, page: number) {
  return unwrap(
    api.GET('/api/organizations/{org_id}/projects/{project_id}/datasets/{dataset_id}/preview', {
      params: {
        path: { ...path(scope), dataset_id: datasetId },
        query: { offset: page * PAGE_SIZE, limit: PAGE_SIZE, sort: sort?.column, descending: sort?.descending ?? false },
      },
    }),
  )
}

// One query per requested page. The grid asks for the pages under its viewport; the inspector
// asks for the page holding the selected row, which is usually already cached by the grid.
export function usePreviewPages(scope: Scope | null, datasetId: string | null, sort: Sort | null, pages: number[]) {
  return useQueries({
    queries: pages.map((page) => ({
      queryKey: scope && datasetId ? keys.preview(scope, datasetId, sort, page) : ['preview', null, page],
      queryFn: scope && datasetId ? () => fetchPreview(scope, datasetId, sort, page) : skipToken,
      staleTime: Infinity,
    })),
  })
}

// crypto.randomUUID exists only in secure contexts (https or localhost); getRandomValues works
// everywhere. The API accepts 1-56 characters of A-Za-z0-9._:- .
function idempotencyKey(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

export function uploadFile(scope: Scope, file: File) {
  return unwrap(
    api.POST('/api/organizations/{org_id}/projects/{project_id}/datasets/upload', {
      params: { path: path(scope), header: { 'Idempotency-Key': idempotencyKey() } },
      // The generated type calls the binary part a string; the serializer sends the real File.
      body: { file: file as unknown as string },
      bodySerializer: () => {
        const form = new FormData()
        form.append('file', file)
        return form
      },
    }),
  )
}

function fetchJob(scope: Scope, jobId: string) {
  return unwrap(
    api.GET('/api/organizations/{org_id}/projects/{project_id}/jobs/{job_id}', { params: { path: { ...path(scope), job_id: jobId } } }),
  )
}

const POLL_FIRST_MS = 500
const POLL_MAX_MS = 2000
const POLL_BUDGET_MS = 10 * 60_000

// Polls an ingest job until it ends. A failed or cancelled job becomes an ApiError carrying the
// job's own error message (a closed sentence, never exception text).
export async function waitForJob(scope: Scope, jobId: string, onProgress: (job: JobOut) => void): Promise<JobOut> {
  const started = Date.now()
  let delay = POLL_FIRST_MS
  for (;;) {
    const job = await fetchJob(scope, jobId)
    onProgress(job)
    if (job.status === 'succeeded') return job
    if (job.status === 'failed' || job.status === 'cancelled' || job.status === 'canceled') {
      throw new ApiError(409, 'conflict', job.error_message || 'The file could not be read.')
    }
    if (Date.now() - started > POLL_BUDGET_MS) throw new ApiError(503, 'unavailable', 'Processing is taking too long.')
    await new Promise((resolve) => setTimeout(resolve, delay))
    delay = Math.min(POLL_MAX_MS, Math.round(delay * 1.5))
  }
}

// ---- suggested charts (chart intelligence CI.6) ------------------------------------------------------------
//
// The set is made by a job the server queues when the dataset is created; a dataset from before then answers
// `missing`, and the first read asks for it (POST is idempotent: the job row is the cache). While the job runs
// the set is `pending`: the shelf follows the job's event stream (`useJobEnd`) and reads the set again the
// moment the job ends. The slow poll is only the fallback for a stream that cannot connect (a proxy that buffers
// it, a stream cap reached), so a pending shelf never waits forever. A ready set never changes for a dataset
// (datasets are immutable), so it is kept for good.
const RECOMMEND_FALLBACK_POLL_MS = 10_000
const REDUCTION_FALLBACK_POLL_MS = 15_000

const datasetPath = (scope: Scope, datasetId: string) => ({ params: { path: { ...path(scope), dataset_id: datasetId } } })
const RECOMMENDATIONS = '/api/organizations/{org_id}/projects/{project_id}/datasets/{dataset_id}/recommendations'

async function fetchRecommendations(scope: Scope, datasetId: string): Promise<RecommendationsOut> {
  const current = await unwrap(api.GET(RECOMMENDATIONS, datasetPath(scope, datasetId)))
  return current.state === 'missing' ? unwrap(api.POST(RECOMMENDATIONS, datasetPath(scope, datasetId))) : current
}

export function useRecommendations(scope: Scope | null, datasetId: string | null) {
  return useQuery({
    queryKey: scope && datasetId ? keys.recommendations(scope, datasetId) : ['recommendations', null],
    queryFn: scope && datasetId ? () => fetchRecommendations(scope, datasetId) : skipToken,
    staleTime: (query) => (query.state.data?.state === 'ready' ? Infinity : 0),
    refetchInterval: (query) => (query.state.data?.state === 'pending' && !query.state.error ? RECOMMEND_FALLBACK_POLL_MS : false),
  })
}

const JOB_ENDED = new Set(['succeeded', 'failed', 'cancelled'])

// Follows a job's event stream (`.../jobs/{id}/events`, closed fields only) and refetches `queryKey` once, when
// the job reaches a terminal state. EventSource reconnects by itself (with Last-Event-ID; the server answers 204
// once the terminal event was seen), and the stream is closed when the job ends or the caller stops following.
// Only `status` is read from a frame; a frame that is not the expected JSON is ignored, never shown.
export function useJobEnd(scope: Scope | null, jobId: string | null, queryKey: readonly unknown[]) {
  const queryClient = useQueryClient()
  const orgId = scope?.orgId
  const projectId = scope?.projectId
  const keyText = JSON.stringify(queryKey)
  useEffect(() => {
    if (!orgId || !projectId || !jobId) return
    const url = `/api/organizations/${encodeURIComponent(orgId)}/projects/${encodeURIComponent(projectId)}/jobs/${encodeURIComponent(jobId)}/events`
    const source = new EventSource(url) // same origin: the session cookie goes with it
    source.addEventListener('job', (event) => {
      let status: unknown
      try {
        status = (JSON.parse((event as MessageEvent<string>).data) as { status?: unknown }).status
      } catch {
        return
      }
      if (typeof status === 'string' && JOB_ENDED.has(status)) {
        source.close()
        void queryClient.invalidateQueries({ queryKey: JSON.parse(keyText) as unknown[], exact: true })
      }
    })
    return () => source.close()
  }, [orgId, projectId, jobId, keyText, queryClient])
}

// Suggestions that show one chosen column, ranked again by the server from the stored fingerprint.
export function useFocusedSuggestions(scope: Scope | null, datasetId: string | null, column: string | null) {
  return useQuery({
    queryKey: scope && datasetId && column ? keys.focused(scope, datasetId, column) : ['recommendations-for', null],
    queryFn:
      scope && datasetId && column
        ? () => unwrap(api.POST(`${RECOMMENDATIONS}/select`, { ...datasetPath(scope, datasetId), body: { columns: [column], limit: 8 } }))
        : skipToken,
    staleTime: Infinity,
  })
}

// Saves a suggestion as a chart of the dataset. The server checks it against the dataset again (gates 2 and 3),
// so a suggestion is sent as it came, never edited here.
export function acceptSuggestion(scope: Scope, datasetId: string, suggestion: SuggestionOut, title: string) {
  return unwrap(
    api.POST(`${RECOMMENDATIONS}/accept`, {
      ...datasetPath(scope, datasetId),
      body: { chart_type: suggestion.chart_type, title, spec: suggestion.params },
    }),
  )
}

// A saved chart, drawn (a POST that only reads: the route is throttled with the other renders). While its exact
// reduction is still being computed the figure is a sample; the caller follows `reduction_job_id` with
// `useJobEnd` and the render is read again when that job ends. The slow poll is the fallback only: every render
// spends the `render` budget that `/select` shares, so a stuck reduction must not drain it, and an error (a 429
// from that budget) stops the poll until the user asks to draw again.
export function useChartRender(scope: Scope | null, chartId: string | null) {
  return useQuery({
    queryKey: scope && chartId ? keys.render(scope, chartId) : ['render', null],
    queryFn:
      scope && chartId
        ? () =>
            unwrap(
              api.POST('/api/organizations/{org_id}/projects/{project_id}/charts/{chart_id}/render', {
                params: { path: { ...path(scope), chart_id: chartId } },
              }),
            )
        : skipToken,
    staleTime: (query) => (query.state.data?.reduction === 'pending' ? 0 : Infinity),
    refetchInterval: (query) => (query.state.data?.reduction === 'pending' && !query.state.error ? REDUCTION_FALLBACK_POLL_MS : false),
  })
}

// What the shelf remembers for a dataset: the column it is narrowed to and the chart it drew. Kept in the query
// cache (under the tenant's scope, so sign-out drops it with the rest) rather than in the view, because the view
// unmounts whenever its tab or pane is hidden, and an accept that answers after that must still land.
export interface ShelfState {
  focus: string | null
  chart: { id: string; title: string } | null
}

const EMPTY_SHELF: ShelfState = { focus: null, chart: null }

export function useShelf(scope: Scope | null, datasetId: string | null) {
  const queryClient = useQueryClient()
  const key = scope && datasetId ? keys.shelf(scope, datasetId) : null
  const query = useQuery({
    queryKey: key ?? ['shelf', null],
    // Never resets: a refetch (the workbench's Retry invalidates every query) answers with what is stored.
    queryFn: () => (key ? queryClient.getQueryData<ShelfState>(key) : undefined) ?? EMPTY_SHELF,
    initialData: EMPTY_SHELF,
    staleTime: Infinity,
    gcTime: Infinity,
    enabled: key !== null,
  })
  return { shelf: query.data, setShelf: (next: Partial<ShelfState>) => setShelfOf(queryClient, key, next) }
}

export function setShelfOf(queryClient: QueryClient, key: readonly unknown[] | null, next: Partial<ShelfState>) {
  if (key) queryClient.setQueryData<ShelfState>(key, (prev) => ({ ...(prev ?? EMPTY_SHELF), ...next }))
}

export type { ChartRenderOut, DatasetOut, SuggestionOut }

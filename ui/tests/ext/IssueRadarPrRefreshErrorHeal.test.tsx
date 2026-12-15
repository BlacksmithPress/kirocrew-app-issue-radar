import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  IssueRadarProvider, useIssueRadar, type IssueRadarContextValue,
} from '../../src/context'
import { UI_STATE_KEY } from '../../src/lib/format'

// A failed manual Refresh of the PR list is reported as `pullsError` until the
// list loads again, as the issue list's refresh failure is (#11, kirodotdev/KiroCrew#33309).
// The 60 s poll is a query refetch and never touches the refresh mutation, so
// without the same guard the notice stays above a list that kept loading.

const api = {
  me: vi.fn(),
  issues: vi.fn(),
  issuesFirstPage: vi.fn(),
  labels: vi.fn(),
  members: vi.fn(),
  getSettings: vi.fn(),
  pulls: vi.fn(),
  pullsFirstPage: vi.fn(),
  searchPulls: vi.fn(),
  crews: vi.fn(),
}

vi.mock('../../src/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  issueRadarApi: {
    me: (...a: unknown[]) => api.me(...a),
    issues: (...a: unknown[]) => api.issues(...a),
    issuesFirstPage: (...a: unknown[]) => api.issuesFirstPage(...a),
    labels: (...a: unknown[]) => api.labels(...a),
    members: (...a: unknown[]) => api.members(...a),
    getSettings: (...a: unknown[]) => api.getSettings(...a),
    pulls: (...a: unknown[]) => api.pulls(...a),
    pullsFirstPage: (...a: unknown[]) => api.pullsFirstPage(...a),
    searchPulls: (...a: unknown[]) => api.searchPulls(...a),
    crews: (...a: unknown[]) => api.crews(...a),
  },
}))

const ME = 'octocat'
const ACTIVE = { owner: 'kirodotdev', repo: 'Kiro' }
const REPOS = [{ ...ACTIVE, permissions: { pull: true, triage: true } }]
const SCOPE = 'github:github.com:kirodotdev/Kiro'
const PULLS = [
  {
    number: 10, title: 'Add widget', url: '', state: 'open', draft: false, labels: ['bug'],
    author: ME, assignees: [ME], requested_reviewers: [ME], author_association: 'NONE',
    merged_at: null, head: 'feat/widget', base: 'main', updated_at: '2026-07-05T00:00:00Z',
  },
  {
    number: 11, title: 'Fix thing', url: '', state: 'open', draft: true, labels: ['ui'],
    author: 'member1', assignees: [], requested_reviewers: [], author_association: 'NONE',
    merged_at: null, head: 'fix/thing', base: 'main', updated_at: '2026-07-04T00:00:00Z',
  },
]

let ctx = null as unknown as IssueRadarContextValue
function Probe() {
  ctx = useIssueRadar()
  return null
}

function renderProvider() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <IssueRadarProvider repos={REPOS} active={ACTIVE} onSwitch={() => {}} onAddRepo={() => {}}>
        <Probe />
      </IssueRadarProvider>
    </QueryClientProvider>,
  )
  return client
}

async function drive(fn: () => void) {
  await act(async () => { fn() })
}
async function readyPulls() {
  await waitFor(() => expect(ctx.pulls).toHaveLength(PULLS.length))
}

// refreshPulls() sends `refresh: true`; the poll does not.
const failRefreshOnly = (message: string) => {
  api.pulls.mockImplementation((_ref: unknown, opts: { refresh?: boolean } = {}) =>
    opts.refresh ? Promise.reject(new Error(message)) : Promise.resolve({ pulls: PULLS, bulk_max: 5 }))
}
// A real poll lands a minute after the last fetch; move the (faked) clock there
// so its dataUpdatedAt is newer, as it is in the app.
const poll = async (client: QueryClient) => {
  const before = ctx.pullsUpdatedAt
  const calls = api.pulls.mock.calls.length
  vi.setSystemTime(Date.now() + 60_000)
  // refetchQueries resolves once the poll's fetch has landed in the cache.
  await act(async () => { await client.refetchQueries({ queryKey: ['issue-radar', 'pulls'] }) })
  expect(api.pulls.mock.calls.slice(calls)).toEqual([[ACTIVE, { state: 'open', poll: true }]])
  await waitFor(() => expect(ctx.pullsUpdatedAt).toBeGreaterThan(before))
}

beforeEach(() => {
  // Only Date is faked: react-query's and waitFor's timers stay real.
  vi.useFakeTimers({ toFake: ['Date'] })
  localStorage.clear()
  // Open straight onto the PR surface: the PR queries are gated on it.
  localStorage.setItem(UI_STATE_KEY, JSON.stringify({ mainView: 'pulls' }))
  for (const fn of Object.values(api)) fn.mockReset()
  api.me.mockResolvedValue({ login: ME })
  api.issues.mockResolvedValue({ issues: [] })
  api.issuesFirstPage.mockResolvedValue({ issues: [], partial: false })
  api.labels.mockResolvedValue({ labels: [] })
  api.members.mockResolvedValue({ members: [] })
  api.getSettings.mockResolvedValue({ settings: null })
  api.pulls.mockResolvedValue({ pulls: PULLS, bulk_max: 5 })
  api.pullsFirstPage.mockResolvedValue({ pulls: [], partial: false })
  api.searchPulls.mockResolvedValue({ pulls: [], truncated: false })
  api.crews.mockResolvedValue({ crews: [], counts: { on_duty: 0, working: 0, paused: 0 }, settings: {} })
})

afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('a failed PR list refresh', () => {
  it('drops its error once a later poll of the same list succeeds', async () => {
    const client = renderProvider()
    await readyPulls()
    failRefreshOnly('rate limited')
    await drive(() => ctx.refreshPulls())
    await waitFor(() => expect(ctx.pullsError?.message).toBe('rate limited'))
    await poll(client)
    expect(ctx.pulls).toHaveLength(PULLS.length)
    expect(ctx.pullsError).toBeNull()
  })

  it('shows a new refresh failure after the list recovered', async () => {
    const client = renderProvider()
    await readyPulls()
    failRefreshOnly('rate limited')
    await drive(() => ctx.refreshPulls())
    await waitFor(() => expect(ctx.pullsError?.message).toBe('rate limited'))
    await poll(client)
    expect(ctx.pullsError).toBeNull()
    failRefreshOnly('bad gateway')
    await drive(() => ctx.refreshPulls())
    await waitFor(() => expect(ctx.pullsError?.message).toBe('bad gateway'))
  })

  it('keeps its error when a poll lands while the refresh is still running', async () => {
    const client = renderProvider()
    await readyPulls()
    let fail = (_e: Error) => {}
    api.pulls.mockImplementation((_ref: unknown, opts: { refresh?: boolean } = {}) =>
      opts.refresh
        ? new Promise((_resolve, reject) => { fail = reject })
        : Promise.resolve({ pulls: PULLS, bulk_max: 5 }))
    await drive(() => ctx.refreshPulls())
    await waitFor(() => expect(ctx.pullsRefreshing).toBe(true))
    await poll(client)
    expect(ctx.pullsRefreshing).toBe(true)
    await act(async () => { fail(new Error('rate limited')) })
    await waitFor(() => expect(ctx.pullsRefreshing).toBe(false))
    expect(ctx.pullsError?.message).toBe('rate limited')
  })

  it('keeps its error when a row edit patches the cached list', async () => {
    const client = renderProvider()
    await readyPulls()
    failRefreshOnly('rate limited')
    await drive(() => ctx.refreshPulls())
    await waitFor(() => expect(ctx.pullsError?.message).toBe('rate limited'))
    // The same kind of cache write PrDetail makes after a state change.
    await act(async () => {
      client.setQueryData(['issue-radar', 'pulls', SCOPE, 'open'],
        { pulls: [{ ...PULLS[0], labels: [] }, PULLS[1]], bulk_max: 5 })
    })
    await waitFor(() => expect(ctx.pulls.find((p) => p.number === PULLS[0].number)?.labels).toEqual([]))
    expect(ctx.pullsError?.message).toBe('rate limited')
  })
})

/**
 * The crew page's work log reads the newest 200 ledger lines (`GET /crew`'s default,
 * `crew_routes._DEFAULT_EVENTS`), and a crew that has run for a while has more. The
 * route already widens to `_MAX_EVENTS` (500) on `?limit=` and says `has_more` when
 * lines were left out; these tests pin that the page offers the older lines while
 * there are some, widens a page per press, keeps the wider window on every poll and
 * stops offering at the route's ceiling, the way the app chat embed pages older
 * messages (`EMBED_PAGE_LIMIT` up to `EMBED_PAGE_LIMIT_MAX`).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'

import { renderWithProviders } from '../helpers/render'
import { i18next } from '../helpers/i18nAll'

const api = {
  crew: vi.fn(),
  setCrewPaused: vi.fn(),
  resumeCrewModelSwitching: vi.fn(),
  retireCrew: vi.fn(),
}

vi.mock('../../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../src/api')>()),
  issueRadarApi: api,
}))

const ctx = { value: {} as Record<string, unknown> }
vi.mock('../../src/context', () => ({
  useIssueRadar: () => ctx.value,
}))

const { default: CrewPageView, WORK_LOG_PAGE, WORK_LOG_MAX } = await import('../../src/views/CrewPageView')

const NOW = new Date('2026-08-09T12:00:00Z')
const HOUR = 3_600_000
const POLL_MS = 60_000

function ago(hours: number): string {
  return new Date(NOW.getTime() - hours * HOUR).toISOString()
}

function crew() {
  return {
    schema: 1,
    id: 'crew-andromeda',
    name: 'Andromeda',
    avatar_seed: 'crew-andromeda',
    avatar_variant: 2,
    agent: 'kirocrew',
    model: 'claude-opus-5',
    extra_prompt: '',
    labels: [],
    auto_resolve_conflicts: false,
    auto_merge: false,
    unattended: false,
    max_open: 3,
    worktree_root: '/tmp/crews',
    slot_key: 'chat-andromeda',
    enabled: true,
    paused_reason: '',
    created_at: ago(24 * 30),
    retired_at: null,
  }
}

/** The crew's ledger, newest first, one line an hour: more lines than the
 *  route's ceiling, so every window the page can ask for leaves some out. */
const LEDGER = Array.from({ length: WORK_LOG_MAX * 2 }, (_, i) => ({
  id: `e-${i}`,
  ts: ago(i + 0.5),
  crew_id: 'crew-andromeda',
  number: 2000 + i,
  kind: 'investigate',
  text: `line ${i}`,
}))

/** What `GET /crew` answers for `limit`: the newest `limit` lines and whether
 *  older ones were left out. */
function page(limit: number, total = LEDGER.length) {
  return {
    crew: crew(),
    items: [],
    events: LEDGER.slice(0, Math.min(limit, total)),
    has_more: total > limit,
    counts: { open: 0 },
  }
}

/** The test id of the oldest row a window of `n` lines shows. */
const lastRow = (n: number) => `work-log-row-e-${n - 1}`

const SHOW_MORE = () => i18next.t('apps.issueRadar.components.prDetail.show_more') as string

function lastLimit(): unknown {
  const calls = api.crew.mock.calls
  return calls[calls.length - 1]?.[2]
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  vi.setSystemTime(NOW)
  vi.clearAllMocks()
  ctx.value = {
    active: { owner: 'o', repo: 'r' },
    refreshPrefs: { listPollMs: POLL_MS, detailPollMs: 15_000, staleTimeMs: 30_000, pollInBackground: false, prefetchPulls: false },
    setRetiredCrew: vi.fn(),
  }
  api.crew.mockImplementation((_ref: unknown, _id: string, limit?: number) =>
    Promise.resolve(page(limit ?? WORK_LOG_PAGE)))
})

afterEach(() => {
  vi.useRealTimers()
})

describe('CrewPageView — the work log reaches lines older than the first read', () => {
  it('offers the older lines when the route says some were left out', async () => {
    renderWithProviders(<CrewPageView crewId="crew-andromeda" />)
    await screen.findByTestId(lastRow(WORK_LOG_PAGE))
    expect(screen.queryByTestId(lastRow(WORK_LOG_PAGE + 1))).not.toBeInTheDocument()
    // The first window is where the log stops; something has to say it goes on.
    expect(screen.getByRole('button', { name: SHOW_MORE() })).toBeInTheDocument()
  })

  it('widens a page per press, keeps the wider window on a poll, and stops at the ceiling', async () => {
    renderWithProviders(<CrewPageView crewId="crew-andromeda" />)
    await screen.findByTestId(lastRow(WORK_LOG_PAGE))

    const wider = WORK_LOG_PAGE * 2
    fireEvent.click(screen.getByRole('button', { name: SHOW_MORE() }))
    await screen.findByTestId(lastRow(wider))
    expect(lastLimit()).toBe(wider)

    // A poll after the press reads the same wider window, not the first one again.
    const before = api.crew.mock.calls.length
    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS + 10) })
    await waitFor(() => expect(api.crew.mock.calls.length).toBeGreaterThan(before))
    expect(lastLimit()).toBe(wider)
    expect(screen.getByTestId(lastRow(wider))).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: SHOW_MORE() }))
    await screen.findByTestId(lastRow(WORK_LOG_MAX))
    expect(lastLimit()).toBe(WORK_LOG_MAX)
    // The route's ceiling (`_MAX_EVENTS`): no further press can widen it.
    expect(screen.queryByRole('button', { name: SHOW_MORE() })).not.toBeInTheDocument()
  })

  it('keeps the wider window when a write invalidates the page', async () => {
    const { queryClient } = renderWithProviders(<CrewPageView crewId="crew-andromeda" />)
    await screen.findByTestId(lastRow(WORK_LOG_PAGE))
    fireEvent.click(screen.getByRole('button', { name: SHOW_MORE() }))
    await screen.findByTestId(lastRow(WORK_LOG_PAGE * 2))

    const before = api.crew.mock.calls.length
    await act(async () => { await queryClient.invalidateQueries({ queryKey: ['issue-radar', 'crew'] }) })
    expect(api.crew.mock.calls.length).toBeGreaterThan(before)
    expect(lastLimit()).toBe(WORK_LOG_PAGE * 2)
  })

  it('starts another crew at the first window, and returns to a crew at its own', async () => {
    const { rerender } = renderWithProviders(<CrewPageView crewId="crew-andromeda" />)
    await screen.findByTestId(lastRow(WORK_LOG_PAGE))
    fireEvent.click(screen.getByRole('button', { name: SHOW_MORE() }))
    await screen.findByTestId(lastRow(WORK_LOG_PAGE * 2))

    rerender(<CrewPageView crewId="crew-orion" />)
    await waitFor(() => expect(api.crew.mock.calls.at(-1)?.[1]).toBe('crew-orion'))
    expect(lastLimit()).toBe(WORK_LOG_PAGE)

    rerender(<CrewPageView crewId="crew-andromeda" />)
    await waitFor(() => expect(api.crew.mock.calls.at(-1)?.[1]).toBe('crew-andromeda'))
    expect(lastLimit()).toBe(WORK_LOG_PAGE * 2)
  })

  it('offers nothing when the whole log fits in the first read', async () => {
    const total = WORK_LOG_PAGE - 1
    api.crew.mockImplementation((_ref: unknown, _id: string, limit?: number) =>
      Promise.resolve(page(limit ?? WORK_LOG_PAGE, total)))
    renderWithProviders(<CrewPageView crewId="crew-andromeda" />)
    await screen.findByTestId(lastRow(total))
    expect(screen.queryByRole('button', { name: SHOW_MORE() })).not.toBeInTheDocument()
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'

import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// A bulk comment is typed once and sent to every ticked pull request. When the
// request lands on NO row (the whole request failed, or every row was refused),
// the text is the only copy of what the person wrote and the rows stay ticked for
// a retry, so the composer must keep it, as the per-PR bar does after a failed
// submit.
const api = {
  bulkPrAction: vi.fn(),
}
vi.mock('../../src/api', () => ({ issueRadarApi: api }))

const ctx = { value: {} as Record<string, unknown> }
vi.mock('../../src/context', () => ({
  useIssueRadar: () => ctx.value,
}))

const PrBulkBar = (await import('../../src/components/PrBulkBar')).default

const REF = { owner: 'o', repo: 'r' }
const PULL = {
  number: 7,
  title: 'Fix the thing',
  url: 'https://github.com/o/r/pull/7',
  state: 'open',
  draft: false,
  labels: [],
  updated_at: '2026-07-01T00:00:00Z',
  created_at: '2026-07-01T00:00:00Z',
  author: 'alice',
  merged_at: null,
  head_sha: 'abc1234',
}
const PULL_8 = { ...PULL, number: 8, title: 'Fix the other thing', head_sha: 'def5678' }
const BODY = 'Closing candidates: please rebase onto main and re-run the checks.'

function setCtx(over: Record<string, unknown> = {}) {
  ctx.value = {
    active: REF,
    canWrite: true,
    checkedPulls: new Set<number>([7, 8]),
    sortedPulls: [PULL, PULL_8],
    togglePullChecked: vi.fn(),
    toggleAllPullsChecked: vi.fn(),
    clearCheckedPulls: vi.fn(),
    prBulkMax: 50,
    ...over,
  }
}

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

async function typeAndApply() {
  await userEvent.click(screen.getByRole('button', { name: /^comment$/i }))
  await userEvent.type(screen.getByRole('textbox'), BODY)
  await userEvent.click(
    screen.getAllByRole('button').find((b) => /apply to/i.test(b.textContent ?? ''))!,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  setCtx()
})

describe('PrBulkBar comment composer after a write that landed on no row', () => {
  it('keeps the typed comment when the whole request fails', async () => {
    api.bulkPrAction.mockRejectedValue(new Error('HTTP 502'))
    wrap(<PrBulkBar />)
    await typeAndApply()
    await waitFor(() => expect(screen.getByText(/HTTP 502/)).toBeTruthy())
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe(BODY)
  })

  it('keeps the typed comment when every row is refused', async () => {
    api.bulkPrAction.mockResolvedValue({
      ...REF, action: 'comment', applied: [],
      failed: [{ number: 7, error: 'PR #7 is locked' }, { number: 8, error: 'PR #8 is locked' }],
    })
    wrap(<PrBulkBar />)
    await typeAndApply()
    await waitFor(() => expect(screen.getByText(/PR #8 is locked/)).toBeTruthy())
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe(BODY)
  })

  it('still closes the composer once the comment landed on every row', async () => {
    api.bulkPrAction.mockResolvedValue({
      ...REF, action: 'comment', applied: [{ number: 7 }, { number: 8 }], failed: [],
    })
    wrap(<PrBulkBar />)
    await typeAndApply()
    await waitFor(() => expect(api.bulkPrAction).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.queryByRole('textbox')).toBeNull())
  })

  // Partial success is left as it was: the comment is already on some pull requests,
  // so the composer closes. `togglePullChecked` is a mock here, so the selection does
  // not change and this pins apply()'s own close, not the selection effect's.
  it('still closes the composer when the comment landed on some rows', async () => {
    api.bulkPrAction.mockResolvedValue({
      ...REF, action: 'comment', applied: [{ number: 7 }],
      failed: [{ number: 8, error: 'PR #8 is locked' }],
    })
    wrap(<PrBulkBar />)
    await typeAndApply()
    await waitFor(() => expect(screen.getByText(/PR #8 is locked/)).toBeTruthy())
    expect(screen.queryByRole('textbox')).toBeNull()
  })
})

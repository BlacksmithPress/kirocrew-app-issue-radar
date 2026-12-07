import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, waitFor, within, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { i18next } from '../helpers/i18nAll'

import type { Issue, IssueDetailData, IssueDetailResponse, IssueAiResponse } from '../../src/api'

// A detail poll that was already reading the issue when the person applied a
// label, closed it, or changed its assignees answers with the issue as it was
// BEFORE that write. Landing after the write's cache patch, it must not paint
// the old value back over the one the person just set.

void i18next

const api = {
  issueDetail: vi.fn(),
  issueAi: vi.fn(),
  applyLabels: vi.fn(),
  setIssueState: vi.fn(),
  setIssueAssignees: vi.fn(),
}
vi.mock('../../src/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  issueRadarApi: api,
}))

const ctx = { value: {} as Record<string, unknown> }
vi.mock('../../src/context', () => ({ useIssueRadar: () => ctx.value }))

vi.mock('../../src/components/RefMarkdown', () => ({
  default: ({ content }: { content: string }) => <div data-testid="md">{content}</div>,
}))
vi.mock('../../src/components/InvestigateButton', () => ({ default: () => <div /> }))
vi.mock('../../src/components/AiSummaryCard', () => ({ default: () => <div /> }))
vi.mock('../../src/components/LabelPicker', () => ({
  default: ({ labels, selected, onToggle }: {
    labels: { name: string }[]; selected: string[]; onToggle: (n: string) => void
  }) => (
    <div>
      <span data-testid="picker-selected">{selected.join(',') || 'none'}</span>
      {labels.map((l) => (
        <button key={l.name} type="button" onClick={() => onToggle(l.name)}>{`pick:${l.name}`}</button>
      ))}
    </div>
  ),
}))
vi.mock('../../src/components/AssigneePicker', () => ({
  default: ({ members, selected, onToggle }: {
    members: string[]; selected: string[]; onToggle: (n: string) => void
  }) => (
    <div>
      <span data-testid="assignee-selected">{selected.join(',') || 'none'}</span>
      {members.map((m) => (
        <button key={m} type="button" onClick={() => onToggle(m)}>{`assign:${m}`}</button>
      ))}
    </div>
  ),
}))

const IssueDetail = (await import('../../src/components/IssueDetail')).default

const REF = { owner: 'kirodotdev', repo: 'Kiro' }
const SCOPE = 'github:github.com:kirodotdev/Kiro'
const DETAIL_KEY = ['issue-radar', 'issue', SCOPE, 11]

const ROW: Issue = {
  number: 11, title: 'Row title', url: 'https://github.com/kirodotdev/Kiro/issues/11',
  labels: ['bug'], comments: 0, author: 'alice', state: 'open', assignees: ['dave'],
  body: 'Row body', created_at: '2026-07-01T00:00:00Z', updated_at: '2026-07-02T00:00:00Z',
}

function detailData(over: Partial<IssueDetailData> = {}): IssueDetailData {
  return {
    number: 11, title: 'Detail title', body: 'Body', state: 'open', state_reason: null,
    url: 'https://github.com/kirodotdev/Kiro/issues/11', author: 'alice',
    author_association: 'MEMBER', created_at: '2026-07-01T00:00:00Z',
    updated_at: '2026-07-02T00:00:00Z', closed_at: null, closed_by: null, comments: 0,
    locked: false, labels: [{ name: 'bug', color: 'ff0000', description: '' }],
    assignees: ['dave'], milestone: null,
    reactions: {
      total: 0, plus1: 0, minus1: 0, laugh: 0, hooray: 0, confused: 0, heart: 0, rocket: 0, eyes: 0,
    },
    ...over,
  }
}

function response(over: Partial<IssueDetailData> = {}): IssueDetailResponse {
  return {
    owner: REF.owner, repo: REF.repo, number: 11, detail: detailData(over),
    timeline: [], from_cache: false,
  }
}

const ai: IssueAiResponse = {
  owner: REF.owner, repo: REF.repo, number: 11, summary: '', suggested_labels: [],
  generated_at: null, from_cache: true,
}

function deferred<T>() {
  let resolve!: (v: T) => void
  const promise = new Promise<T>((r) => { resolve = r })
  return { promise, resolve }
}

function renderPane() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={qc}>
      <IssueDetail issue={ROW} />
    </QueryClientProvider>,
  )
  const sidebar = () => view.container.querySelector('aside') as HTMLElement
  return { qc, sidebar }
}

/** Starts the pane's next poll and holds it: it read the issue before the write. */
function startHeldPoll(qc: QueryClient) {
  const held = deferred<IssueDetailResponse>()
  api.issueDetail.mockReturnValueOnce(held.promise)
  void qc.refetchQueries({ queryKey: DETAIL_KEY })
  return held
}

beforeEach(() => {
  vi.clearAllMocks()
  ctx.value = {
    active: REF,
    colorByName: new Map([['bug', 'ff0000'], ['needs-info', '00ff00']]),
    memberRoleByLogin: new Map([['alice', 'admin'], ['dave', 'write'], ['erin', 'triage']]),
    repoLabels: [
      { name: 'bug', color: 'ff0000', description: '' },
      { name: 'needs-info', color: '00ff00', description: '' },
    ],
    countByLabel: new Map(),
    canWrite: true,
    stateFilter: 'open',
    me: 'alice',
    refreshPrefs: { detailPollMs: 30_000, pollInBackground: false },
    listDetail: { isMobile: false, showList: true, showDetail: true, openDetail: vi.fn(), closeDetail: vi.fn() },
    openRef: vi.fn(),
  }
  api.issueDetail.mockResolvedValue(response())
  api.issueAi.mockResolvedValue(ai)
})

describe('IssueDetail — a poll that read the issue before a write', () => {
  it('keeps a just-applied label when the older poll answers', async () => {
    const user = userEvent.setup()
    const written = {
      labels: [
        { name: 'bug', color: 'ff0000', description: '' },
        { name: 'needs-info', color: '00ff00', description: '' },
      ],
    }
    const names = written.labels.map((l) => l.name)
    api.applyLabels.mockResolvedValue(written)
    const { qc, sidebar } = renderPane()
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(within(sidebar()).getByText('bug')).toBeTruthy())

    const held = startHeldPoll(qc)
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(2))
    // GitHub holds the write from here on: the re-read after the cancel sees it.
    api.issueDetail.mockResolvedValue(response({ labels: written.labels }))

    await user.click(within(sidebar()).getByRole('button', { name: 'Edit labels' }))
    await user.click(screen.getByRole('button', { name: 'pick:needs-info' }))
    await waitFor(() => expect(screen.getByTestId('picker-selected').textContent).toBe(names.join(',')))

    await act(async () => { held.resolve(response()) })
    await act(async () => { await Promise.resolve() })
    expect(qc.getQueryData<IssueDetailResponse>(DETAIL_KEY)!.detail.labels.map((l) => l.name))
      .toEqual(names)
    expect(screen.getByTestId('picker-selected').textContent).toBe(names.join(','))
    // The dropped poll is replaced by one read made after the write.
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(3))
  })

  it('keeps a just-closed issue closed when the older poll answers', async () => {
    const user = userEvent.setup()
    const written = { state: 'closed', state_reason: 'completed' } as const
    api.setIssueState.mockResolvedValue(written)
    const { qc } = renderPane()
    await waitFor(() => expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Detail title'))

    const held = startHeldPoll(qc)
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(2))
    api.issueDetail.mockResolvedValue(response(written))

    fireEvent.keyDown(screen.getByRole('button', { name: /more actions/i }), { key: 'Enter' })
    await user.click(await screen.findByRole('menuitem', { name: 'Close as completed' }))
    await waitFor(() => expect(screen.getByText('Closed')).toBeTruthy())

    await act(async () => { held.resolve(response()) })
    await act(async () => { await Promise.resolve() })
    expect(qc.getQueryData<IssueDetailResponse>(DETAIL_KEY)!.detail.state).toBe(written.state)
    expect(screen.queryByText('Closed')).toBeTruthy()
  })

  it('keeps a just-saved assignee set when the older poll answers', async () => {
    const user = userEvent.setup()
    const written = ['dave', 'erin']
    api.setIssueAssignees.mockResolvedValue({
      owner: REF.owner, repo: REF.repo, number: 11, assignees: written,
    })
    const { qc, sidebar } = renderPane()
    await waitFor(() => expect(within(sidebar()).getByText('dave')).toBeTruthy())

    const held = startHeldPoll(qc)
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(2))
    api.issueDetail.mockResolvedValue(response({ assignees: written }))

    await user.click(within(sidebar()).getByRole('button', { name: 'Edit assignees' }))
    await user.click(screen.getByRole('button', { name: 'assign:erin' }))
    await waitFor(() => expect(screen.getByTestId('assignee-selected').textContent).toBe(written.join(',')))

    await act(async () => { held.resolve(response()) })
    await act(async () => { await Promise.resolve() })
    expect(qc.getQueryData<IssueDetailResponse>(DETAIL_KEY)!.detail.assignees).toEqual(written)
    // The next edit's precondition is the set the pane shows; the old set would
    // turn it into a 409 the person did not cause.
    expect(screen.getByTestId('assignee-selected').textContent).toBe(written.join(','))
  })

  it('still shows what a poll reads when no write is in flight', async () => {
    const { qc } = renderPane()
    await waitFor(() => expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Detail title'))

    const held = startHeldPoll(qc)
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(2))
    const polled = response({ title: 'Renamed on GitHub' })
    await act(async () => { held.resolve(polled) })
    await waitFor(() => expect(screen.getByRole('heading', { level: 1 }).textContent)
      .toBe(polled.detail.title))
  })

  it('still loads the pane when a write answers during the first read', async () => {
    const user = userEvent.setup()
    const written = {
      labels: [
        { name: 'bug', color: 'ff0000', description: '' },
        { name: 'needs-info', color: '00ff00', description: '' },
      ],
    }
    api.applyLabels.mockResolvedValue(written)
    const first = deferred<IssueDetailResponse>()
    api.issueDetail.mockReturnValueOnce(first.promise)
    const after = response({ title: 'After the write', labels: written.labels })
    api.issueDetail.mockResolvedValue(after)
    const { qc, sidebar } = renderPane()
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(1))

    await user.click(within(sidebar()).getByRole('button', { name: 'Edit labels' }))
    await user.click(screen.getByRole('button', { name: 'pick:needs-info' }))
    await waitFor(() => expect(api.applyLabels).toHaveBeenCalledTimes(1))

    // The cancelled first read is replaced by a read made after the write.
    await waitFor(() => expect(api.issueDetail).toHaveBeenCalledTimes(2))
    await act(async () => { first.resolve(response()) })
    await waitFor(() => expect(screen.getByRole('heading', { level: 1 }).textContent)
      .toBe(after.detail.title))
    expect(qc.getQueryData<IssueDetailResponse>(DETAIL_KEY)!.detail.labels).toEqual(written.labels)
  })
})

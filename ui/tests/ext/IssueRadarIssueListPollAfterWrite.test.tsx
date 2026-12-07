import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, waitFor, within, fireEvent } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { i18next } from '../helpers/i18nAll'

import type { Issue, IssueDetailData, IssueDetailResponse, IssueAiResponse, IssuesResponse } from '../../src/api'

// The pane's label, close and assignee writes also patch the issue LIST row.
// A list poll that was already reading when the person made the change answers
// with the row as it was BEFORE that write (the poll serves the cached rows it
// read before its probe call). Landing after the patch, it must not put the old
// labels, state or assignees back on the row in the middle column.

void i18next

const api = {
  issues: vi.fn(),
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

const LIST_KEY = ['issue-radar', 'issues', SCOPE, 'open']

/** Stands in for the provider's list query (context.tsx): same key, polled. */
function ListQuery() {
  useQuery({ queryKey: LIST_KEY, queryFn: () => api.issues() })
  return null
}

function renderPane() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={qc}>
      <ListQuery />
      <IssueDetail issue={ROW} />
    </QueryClientProvider>,
  )
  const sidebar = () => view.container.querySelector('aside') as HTMLElement
  return { qc, sidebar }
}

const listOf = (row: Issue): IssuesResponse =>
  ({ owner: REF.owner, repo: REF.repo, state: 'open', issues: [row] }) as unknown as IssuesResponse

/** Starts the list's next poll and holds it: it read the rows before the write. */
function startHeldListPoll(qc: QueryClient) {
  const held = deferred<IssuesResponse>()
  api.issues.mockReturnValueOnce(held.promise)
  void qc.refetchQueries({ queryKey: LIST_KEY })
  return held
}

const listRow = (qc: QueryClient) => qc.getQueryData<IssuesResponse>(LIST_KEY)!.issues[0]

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
  api.issues.mockResolvedValue(listOf(ROW))
})

describe('IssueDetail — a list poll that read the rows before a write', () => {
  it('keeps a just-applied label on the list row when the older poll answers', async () => {
    const user = userEvent.setup()
    api.applyLabels.mockResolvedValue({
      labels: [
        { name: 'bug', color: 'ff0000', description: '' },
        { name: 'needs-info', color: '00ff00', description: '' },
      ],
    })
    const { qc, sidebar } = renderPane()
    await waitFor(() => expect(api.issues).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(within(sidebar()).getByText('bug')).toBeTruthy())

    const held = startHeldListPoll(qc)
    await waitFor(() => expect(api.issues).toHaveBeenCalledTimes(2))
    // The backend list cache holds the write from here on: the re-read sees it.
    api.issues.mockResolvedValue(listOf({ ...ROW, labels: ['bug', 'needs-info'] }))

    await user.click(within(sidebar()).getByRole('button', { name: 'Edit labels' }))
    await user.click(screen.getByRole('button', { name: 'pick:needs-info' }))
    await waitFor(() => expect(listRow(qc).labels).toEqual(['bug', 'needs-info']))

    await act(async () => { held.resolve(listOf(ROW)) })
    await act(async () => { await Promise.resolve() })
    expect(listRow(qc).labels).toEqual(['bug', 'needs-info'])
    // The dropped list poll is replaced by one read made after the write.
    await waitFor(() => expect(api.issues).toHaveBeenCalledTimes(3))
    expect(listRow(qc).labels).toEqual(['bug', 'needs-info'])
  })

  it('keeps a just-closed issue closed on the list row when the older poll answers', async () => {
    const user = userEvent.setup()
    api.setIssueState.mockResolvedValue({ state: 'closed', state_reason: 'completed' })
    const { qc } = renderPane()
    await waitFor(() => expect(api.issues).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Detail title'))

    const held = startHeldListPoll(qc)
    await waitFor(() => expect(api.issues).toHaveBeenCalledTimes(2))

    fireEvent.keyDown(screen.getByRole('button', { name: /more actions/i }), { key: 'Enter' })
    await user.click(await screen.findByRole('menuitem', { name: 'Close as completed' }))
    await waitFor(() => expect(listRow(qc).state).toBe('closed'))

    await act(async () => { held.resolve(listOf(ROW)) })
    await act(async () => { await Promise.resolve() })
    expect(listRow(qc).state).toBe('closed')
    // No re-read after a close: the backend has dropped the row from the open
    // list, and a re-read would take it off screen with this pane.
    expect(api.issues).toHaveBeenCalledTimes(2)
  })
})


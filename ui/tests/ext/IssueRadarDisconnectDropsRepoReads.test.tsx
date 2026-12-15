import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { RepoRef } from '../../src/api'
import { DEFAULT_REPO_SETTINGS } from '../../src/apiTypes'

/**
 * Disconnecting a repo deletes its settings and its local cache on the server, so a
 * repo connected again starts from the defaults. The page's query client never
 * treats a read as stale (the host's app client sets `staleTime: Infinity`), so the
 * disconnect has to drop the repo's own reads, or connecting it again shows the
 * settings of the repo that was disconnected.
 */
const api = {
  labels: vi.fn(),
  getSettings: vi.fn(),
  putSettings: vi.fn(),
  issues: vi.fn(),
  members: vi.fn(),
  disconnect: vi.fn(),
  getCrewSettings: vi.fn(),
  putCrewSettings: vi.fn(),
}
class SettingsConflictError extends Error {
  current: Record<string, unknown>
  constructor(message: string, current: Record<string, unknown>) {
    super(message)
    this.current = current
  }
}
const DEFAULTS = DEFAULT_REPO_SETTINGS
vi.mock('../../src/api', () => ({
  issueRadarApi: api,
  SettingsConflictError,
  DEFAULT_REPO_SETTINGS: DEFAULTS,
}))

const ctx = { value: {} as Record<string, unknown> }
vi.mock('../../src/context', () => ({ useIssueRadar: () => ctx.value }))
vi.mock('../../src/host/ProjectPicker', () => ({ default: () => null }))

const RepoSettings = (await import('../../src/views/settings/RepoSettings')).default
await import('../helpers/i18nAll')
const { repoScopeKey } = await import('../../src/lib/links')

const REF: RepoRef = { owner: 'zzq-org', repo: 'zzq-pkg', provider: 'github', host: 'github.com' }

const BEFORE = {
  ...DEFAULTS,
  notify_on_new_issue: true,
  notify_on_own_pr_ci_failure: true,
  revision: 3,
}

beforeEach(() => {
  vi.clearAllMocks()
  ctx.value = {
    repos: [{ ...REF, permissions: { push: true } }],
    active: { owner: REF.owner, repo: REF.repo },
    openSettings: vi.fn(),
    openDashboard: vi.fn(),
    switchRepo: vi.fn(),
  }
  api.labels.mockResolvedValue({ owner: REF.owner, repo: REF.repo, labels: [], from_cache: true })
  api.getSettings.mockResolvedValue({ owner: REF.owner, repo: REF.repo, settings: { ...BEFORE } })
  api.issues.mockResolvedValue({ owner: REF.owner, repo: REF.repo, issues: [], from_cache: true })
  api.members.mockResolvedValue({ owner: REF.owner, repo: REF.repo, source: 'collaborators', from_cache: true, members: [] })
  api.getCrewSettings.mockResolvedValue({ settings: { schema: 1, claim_ttl_hours: 48 } })
  // A disconnected repo's reads answer 404 until it is connected again, as the
  // routes do (`zzq-org/zzq-pkg is not connected — call /connect first`).
  api.disconnect.mockImplementation(async () => {
    const notConnected = new Error(`${REF.owner}/${REF.repo} is not connected`)
    api.getSettings.mockRejectedValue(notConnected)
    api.getCrewSettings.mockRejectedValue(notConnected)
    return { ok: true }
  })
})

function page(qc: QueryClient) {
  return <QueryClientProvider client={qc}><RepoSettings repoRef={REF} /></QueryClientProvider>
}

describe('RepoSettings, disconnect then connect again', () => {
  it('shows the settings the server has, not the disconnected repo\'s', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
    const first = render(page(qc))
    const newIssue = await screen.findByRole('switch', { name: /new issue/i })
    await waitFor(() => expect(newIssue).toHaveAttribute('aria-checked', String(BEFORE.notify_on_new_issue)))
    const scope = repoScopeKey(REF)
    const settingsKey = ['issue-radar', 'settings', scope]
    // A read of this repo that no mounted page holds, so nothing re-creates it.
    const depsKey = ['issue-radar', 'deps', scope]
    qc.setQueryData(depsKey, { nodes: [] })
    // Another repo's read whose key holds this repo's scope key as a substring only.
    const otherKey = ['issue-radar', 'settings', `${scope}-fork`]
    qc.setQueryData(otherKey, { settings: { ...BEFORE } })
    const listKeys = [['issue-radar', 'repos'], ['issue-radar', 'recent-repos']]
    listKeys.forEach((k) => qc.setQueryData(k, [REF]))

    await userEvent.click(screen.getByRole('button', { name: /^Disconnect$/ }))
    await userEvent.click(screen.getByRole('button', { name: /Confirm disconnect/ }))
    await waitFor(() => expect(api.disconnect).toHaveBeenCalledWith(REF))
    await waitFor(() => expect(ctx.value.openSettings).toHaveBeenCalled())
    first.unmount()
    expect(qc.getQueryState(depsKey)).toBeUndefined()
    expect(qc.getQueryData(settingsKey)).toBeUndefined()
    expect(qc.getQueryData(otherKey)).toEqual({ settings: { ...BEFORE } })
    listKeys.forEach((k) => expect(qc.getQueryState(k)?.isInvalidated).toBe(true))

    // Connected again: the server dropped the old record, so it answers the defaults.
    api.getSettings.mockResolvedValue({ owner: REF.owner, repo: REF.repo, settings: { ...DEFAULTS } })
    render(page(qc))

    // The page shows the defaults while it loads, so wait for the server's answer first.
    await waitFor(() => expect(qc.getQueryState(settingsKey)?.status).toBe('success'))
    expect(screen.getByRole('switch', { name: /new issue/i }))
      .toHaveAttribute('aria-checked', String(DEFAULTS.notify_on_new_issue))
    expect(screen.getByRole('switch', { name: /CI fails/i }))
      .toHaveAttribute('aria-checked', String(DEFAULTS.notify_on_own_pr_ci_failure))
  })
})

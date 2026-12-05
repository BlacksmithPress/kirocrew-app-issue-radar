/** Connecting Shortcut through the panel: picker rows, URLs, token notice. */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
// `/all` for every catalog: `../i18n` registers English only.
import '../helpers/i18nAll'

const mockConnect = vi.fn()
const mockRecentRepos = vi.fn()
const mockDashboardConfig = vi.fn()
const mockPutToken = vi.fn()
// The panel reads the operator's GitLab allowlist from this app's own
// `GET /gitlab-hosts` (the built-in read the shared dashboard config); stubbed so
// each test decides which instances exist.
vi.mock('../../src/api', () => ({
  issueRadarApi: {
    connect: (...a: unknown[]) => mockConnect(...a),
    recentRepos: (...a: unknown[]) => mockRecentRepos(...a),
    gitlabHosts: () => mockDashboardConfig(),
    putShortcutToken: (...a: unknown[]) => mockPutToken(...a),
  },
}))
// SimpleSelect is Radix-backed on non-touch devices; driving its portal menu in
// jsdom tests the library, not this panel. A native stand-in keeps the test on
// the panel's own wiring (options in, value out).
vi.mock('../../src/host/SimpleSelect', () => ({
  default: ({ options, value, onChange, 'aria-label': ariaLabel }: {
    options: string[]; value: string; onChange: (v: string) => void; 'aria-label'?: string
  }) => (
    <select aria-label={ariaLabel} value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((o) => <option key={o} value={o}>{o}</option>)}
    </select>
  ),
}))

const { default: ConnectPanel, useConnectFlow } = await import('../../src/ConnectPanel')

function repo(fullName: string, connected = false) {
  const [owner, name] = fullName.split('/')
  return {
    full_name: fullName,
    owner,
    repo: name,
    connected,
    contribution_count: 1,
    last_contributed_at: new Date().toISOString(),
  }
}

/** Minimal stand-in for a host card: panel body + the Connect button the real
 * hosts render outside the panel. */
function Host({ onConnected = vi.fn() }: { onConnected?: (r: { owner: string; repo: string }) => void }) {
  const flow = useConnectFlow(onConnected)
  return (
    <div>
      <ConnectPanel flow={flow} />
      <button onClick={flow.submit} disabled={!flow.targets.length || flow.pending}>
        Connect {flow.targets.length}
      </button>
    </div>
  )
}

function renderHost(props: Parameters<typeof Host>[0] = {}) {
  // A fresh client per test: these assertions depend on cache state.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const invalidate = vi.spyOn(qc, 'invalidateQueries')
  const utils = render(
    <QueryClientProvider client={qc}>
      <Host {...props} />
    </QueryClientProvider>,
  )
  return { ...utils, invalidate, qc }
}

/** Open the GitHub provider and wait for the repo picker to resolve. */
async function openGithub(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('button', { name: /GitHub/ }))
  await waitFor(() => expect(mockRecentRepos).toHaveBeenCalled())
}

beforeEach(() => {
  mockConnect.mockReset()
  mockRecentRepos.mockReset()
  mockRecentRepos.mockResolvedValue({ repos: [repo('o/alpha'), repo('o/beta')], truncated: false })
  mockDashboardConfig.mockReset()
  mockDashboardConfig.mockResolvedValue({ gitlab_hosts: [] })
})

describe('Connecting Shortcut', () => {
  const CHAINED = { timeout: 4000 }

  async function openShortcut(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole('button', { name: /Shortcut/ }))
    await waitFor(() => expect(mockRecentRepos).toHaveBeenCalled(), CHAINED)
  }

  it('lists the workspace and its teams from the Shortcut client', async () => {
    mockRecentRepos.mockResolvedValue({ repos: [repo('acme/all'), repo('acme/engineering')], truncated: false })
    const user = userEvent.setup()
    renderHost()
    await openShortcut(user)
    expect(mockRecentRepos).toHaveBeenLastCalledWith(expect.any(Number), expect.objectContaining({ provider: 'shortcut' }))
    expect(await screen.findByText('Your workspace and its teams', {}, CHAINED)).toBeTruthy()
    expect(await screen.findByText('acme/engineering', {}, CHAINED)).toBeTruthy()
  })

  it('connects the workspace page and a team page', async () => {
    mockRecentRepos.mockResolvedValue({ repos: [repo('acme/all'), repo('acme/engineering')], truncated: false })
    mockConnect.mockResolvedValue({ owner: 'acme', repo: 'all', provider: 'shortcut', host: 'app.shortcut.com' })
    const user = userEvent.setup()
    renderHost()
    await openShortcut(user)
    await user.click(await screen.findByRole('checkbox', { name: 'Select acme/all' }, CHAINED))
    await user.click(screen.getByRole('checkbox', { name: 'Select acme/engineering' }))
    await user.click(screen.getByRole('button', { name: 'Connect 2' }))
    await waitFor(() => expect(mockConnect).toHaveBeenCalledTimes(2), CHAINED)
    expect(mockConnect.mock.calls.map((c) => c[0])).toEqual([
      'https://app.shortcut.com/acme',
      'https://app.shortcut.com/acme/team/engineering',
    ])
  })

  it('shows the Shortcut placeholder in the URL field', async () => {
    mockRecentRepos.mockResolvedValue({ repos: [], truncated: false })
    const user = userEvent.setup()
    renderHost()
    await openShortcut(user)
    expect(screen.getByLabelText('Repository URL').getAttribute('placeholder'))
      .toBe('https://app.shortcut.com/<workspace>/team/<team>')
  })

  it('asks for the API token, not a CLI, when none is stored', async () => {
    mockRecentRepos.mockResolvedValue({
      repos: [], setup_required: 'not_authenticated', error: 'No Shortcut API token',
    })
    const user = userEvent.setup()
    renderHost()
    await openShortcut(user)
    expect(await screen.findByText('Add your Shortcut API token', {}, CHAINED)).toBeTruthy()
    const field = screen.getByLabelText('Shortcut API token')
    expect(field.getAttribute('type')).toBe('password')
    expect(screen.queryByText(/Please set up the/)).toBeNull()
  })

  it('saves the pasted token, clears the field and reads again', async () => {
    mockRecentRepos.mockResolvedValue({
      repos: [], setup_required: 'not_authenticated', error: 'No Shortcut API token',
    })
    mockPutToken.mockResolvedValue({ configured: true })
    const user = userEvent.setup()
    renderHost()
    await openShortcut(user)
    const field = await screen.findByLabelText('Shortcut API token', {}, CHAINED)
    const reads = mockRecentRepos.mock.calls.length
    await user.type(field, '  tok-123  ')
    await user.click(screen.getByRole('button', { name: 'Save token' }))
    await waitFor(() => expect(mockPutToken).toHaveBeenCalledWith('tok-123'), CHAINED)
    await waitFor(() => expect(mockRecentRepos.mock.calls.length).toBeGreaterThan(reads), CHAINED)
    expect((field as HTMLInputElement).value).toBe('')
  })

  it('shows why a token was not saved', async () => {
    mockRecentRepos.mockResolvedValue({
      repos: [], setup_required: 'not_authenticated', error: 'No Shortcut API token',
    })
    mockPutToken.mockRejectedValue(new Error('That is not a Shortcut API token.'))
    const user = userEvent.setup()
    renderHost()
    await openShortcut(user)
    await user.type(await screen.findByLabelText('Shortcut API token', {}, CHAINED), 'bad')
    await user.click(screen.getByRole('button', { name: 'Save token' }))
    expect((await screen.findByRole('alert', {}, CHAINED)).textContent).toBe('That is not a Shortcut API token.')
  })
})

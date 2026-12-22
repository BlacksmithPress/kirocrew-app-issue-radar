/** The rail hides crews and pull requests for a Shortcut scope. */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'

const ctx = { value: {} as Record<string, unknown> }
vi.mock('../../src/context', () => ({ useIssueRadar: () => ctx.value }))
vi.mock('../../src/components/RepoSwitcher', () => ({ default: () => <div /> }))
vi.mock('../../src/components/DashboardsSection', () => ({ default: () => null }))
vi.mock('../../src/components/FiltersSection', () => ({ default: () => null }))
vi.mock('../../src/components/PrFiltersSection', () => ({ default: () => null }))
vi.mock('../../src/components/SettingsSection', () => ({ default: () => null }))

const LeftRail = (await import('../../src/components/LeftRail')).default

function withActive(active: Record<string, string>) {
  ctx.value = {
    expanded: 'filters', dashboardTab: 'overview', repos: [], active,
    openDashboard: vi.fn(), openIssues: vi.fn(), openPulls: vi.fn(), openSettings: vi.fn(),
    openCrews: vi.fn(), crews: [], crewsLoading: false,
    crewCounts: { on_duty: 0, working: 0, paused: 0 }, crewView: { kind: 'crew', id: '' },
    mainView: 'issues', crewFilter: 'all', setCrewFilter: vi.fn(),
    crewSortKey: 'status', crewSortDir: 'asc', cycleCrewSort: vi.fn(),
  }
}

beforeEach(() => vi.clearAllMocks())

describe('LeftRail on Shortcut', () => {
  it('shows Stories and no Pull Requests or Crews section', () => {
    withActive({ owner: 'acme', repo: 'all', provider: 'shortcut', host: 'app.shortcut.com' })
    render(<LeftRail />)
    expect(screen.getByText('Stories')).toBeTruthy()
    expect(screen.queryByText('Pull Requests')).toBeNull()
    expect(screen.queryByText('Crews')).toBeNull()
  })

  it('still shows both on GitHub', () => {
    withActive({ owner: 'acme', repo: 'widget', provider: 'github', host: 'github.com' })
    render(<LeftRail />)
    expect(screen.getByText('Pull Requests')).toBeTruthy()
    expect(screen.getByText('Crews')).toBeTruthy()
    expect(screen.getByText('Issues')).toBeTruthy()
  })
})

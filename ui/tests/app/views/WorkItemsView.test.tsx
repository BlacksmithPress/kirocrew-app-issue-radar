// The Work items dashboard: Azure DevOps work items across every connected
// organization, filtered and sorted in the browser over one server answer.
//
// Pins that the scope chips choose the server query, that project, type and
// search filter locally, that a row in a connected project opens inside Issue
// Radar (switch repo, select the item, show the issue list) while any other row
// opens Azure DevOps, and that an organization's failure is shown without hiding
// the others' items.
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { AzureWorkItem, AzureWorkItemsResponse } from '../../../src/api'

const azureWorkItems = vi.fn<(scope: string, state: string) => Promise<AzureWorkItemsResponse>>()
const issues = vi.fn<(ref: unknown, opts: { state: string }) => Promise<{ issues: Array<{ number: number }> }>>()
const switchRepo = vi.fn()
const setStateFilter = vi.fn()
const setSelectedIssue = vi.fn()
const openIssues = vi.fn()

vi.mock('../../../src/api', () => ({
  issueRadarApi: {
    azureWorkItems: (scope: string, state: string) => azureWorkItems(scope, state),
    issues: (ref: unknown, opts: { state: string }) => issues(ref, opts),
  },
}))
vi.mock('../../../src/context', () => ({
  useIssueRadar: () => ({ switchRepo, setSelectedIssue, setStateFilter, openIssues }),
}))

import WorkItemsView from '../../../src/views/WorkItemsView'

function item(over: Partial<AzureWorkItem>): AzureWorkItem {
  return {
    number: 1,
    title: 'Item',
    url: 'https://dev.azure.com/contoso/Widgets/_workitems/edit/1',
    labels: [],
    state: 'open',
    work_item_state: 'Active',
    type: 'Bug',
    org: 'contoso',
    project: 'Widgets',
    repo: 'api',
    author: 'ada@contoso.com',
    assignees: ['ada@contoso.com'],
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...over,
  }
}

function renderView() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <WorkItemsView />
    </QueryClientProvider>,
  )
}

const RESPONSE: AzureWorkItemsResponse = {
  scope: 'assigned',
  state: 'open',
  orgs: [
    { org: 'contoso', error: null, truncated: false },
    { org: 'fabrikam', error: 'provider_error', truncated: false },
  ],
  items: [
    item({ number: 1, title: 'Fix login', type: 'Bug', project: 'Widgets', repo: 'api' }),
    item({ number: 2, title: 'Add export', type: 'User Story', project: 'Data', repo: null,
      url: 'https://dev.azure.com/contoso/Data/_workitems/edit/2' }),
  ],
}

describe('WorkItemsView', () => {
  beforeEach(() => {
    azureWorkItems.mockReset()
    issues.mockReset()
    issues.mockResolvedValue({ issues: [{ number: 1 }] })
    switchRepo.mockReset()
    setStateFilter.mockReset()
    setSelectedIssue.mockReset()
    openIssues.mockReset()
  })

  it('lists items from every organization and reports a failed one', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    renderView()
    expect(await screen.findByText('Fix login')).toBeTruthy()
    expect(screen.getByText('Add export')).toBeTruthy()
    expect(screen.getByTestId('work-items-count').textContent).toBe('2 of 2 work items')
    expect(screen.getByTestId('work-items-org-error').textContent).toContain('fabrikam')
    expect(azureWorkItems).toHaveBeenCalledWith('assigned', 'open')
  })

  it('asks the server again when the scope changes', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    renderView()
    await screen.findByText('Fix login')
    fireEvent.click(screen.getByTestId('work-items-scope-projects'))
    await waitFor(() => expect(azureWorkItems).toHaveBeenCalledWith('projects', 'open'))
  })

  it('filters by search text locally', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    renderView()
    await screen.findByText('Fix login')
    fireEvent.change(screen.getByTestId('work-items-search'), { target: { value: 'export' } })
    expect(screen.queryByText('Fix login')).toBeNull()
    expect(screen.getByText('Add export')).toBeTruthy()
    expect(screen.getByTestId('work-items-count').textContent).toBe('1 of 2 work items')
    expect(azureWorkItems).toHaveBeenCalledTimes(1)
  })

  it('opens a connected project item inside Issue Radar', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    renderView()
    fireEvent.click((await screen.findByText('Fix login')).closest('button')!)
    await waitFor(() => expect(openIssues).toHaveBeenCalled())
    expect(issues).toHaveBeenCalledWith(
      { owner: 'contoso/Widgets', repo: 'api', provider: 'azure', host: 'dev.azure.com' },
      { state: 'open' },
    )
    expect(switchRepo).toHaveBeenCalledWith({
      owner: 'contoso/Widgets', repo: 'api', provider: 'azure', host: 'dev.azure.com',
    })
    expect(setStateFilter).toHaveBeenCalledWith('open')
    expect(setSelectedIssue).toHaveBeenCalledWith(1)
  })

  it('sets the list to Closed before selecting a closed item, so the detail pane is not empty', async () => {
    azureWorkItems.mockResolvedValue({
      ...RESPONSE,
      state: 'closed',
      items: [item({ number: 9, title: 'Old bug', state: 'closed', work_item_state: 'Closed' })],
    })
    issues.mockResolvedValue({ issues: [{ number: 9 }] })
    renderView()
    fireEvent.click((await screen.findByText('Old bug')).closest('button')!)
    await waitFor(() => expect(openIssues).toHaveBeenCalled())
    expect(issues).toHaveBeenCalledWith(expect.anything(), { state: 'closed' })
    expect(setStateFilter).toHaveBeenCalledWith('closed')
    // The filter has to be set before the selection, or the first fetch for the
    // new repo runs against the old filter.
    expect(setStateFilter.mock.invocationCallOrder[0]).toBeLessThan(
      setSelectedIssue.mock.invocationCallOrder[0],
    )
  })

  it('labels every control it renders with a real translation', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    renderView()
    await screen.findByText('Fix login')
    expect(screen.getByLabelText('Work item type')).toBeTruthy()
    expect(screen.getByLabelText('Project')).toBeTruthy()
    expect(screen.getByLabelText('State')).toBeTruthy()
    expect(screen.getByLabelText('Sort')).toBeTruthy()
    expect(document.body.textContent).not.toContain('apps.issueRadar')
  })

  it('opens an older closed item in Azure DevOps, because the closed list does not hold it', async () => {
    // The Closed list holds only the project's most recent closed items. Selecting a
    // number it lacks would leave the detail pane empty.
    azureWorkItems.mockResolvedValue({
      ...RESPONSE,
      state: 'closed',
      items: [item({ number: 5, title: 'Ancient bug', state: 'closed', work_item_state: 'Closed' })],
    })
    issues.mockResolvedValue({ issues: [{ number: 700 }, { number: 701 }] })
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    renderView()
    fireEvent.click((await screen.findByText('Ancient bug')).closest('button')!)
    await waitFor(() => expect(open).toHaveBeenCalled())
    expect(switchRepo).not.toHaveBeenCalled()
    expect(setSelectedIssue).not.toHaveBeenCalled()
    open.mockRestore()
  })

  it('opens Azure DevOps when the repo list cannot be read', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    issues.mockRejectedValue(new Error('boom'))
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    renderView()
    fireEvent.click((await screen.findByText('Fix login')).closest('button')!)
    await waitFor(() => expect(open).toHaveBeenCalled())
    expect(switchRepo).not.toHaveBeenCalled()
    open.mockRestore()
  })

  it('opens an item from an unconnected project in Azure DevOps', async () => {
    azureWorkItems.mockResolvedValue(RESPONSE)
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    renderView()
    fireEvent.click((await screen.findByText('Add export')).closest('button')!)
    await waitFor(() => expect(open).toHaveBeenCalled())
    expect(issues).not.toHaveBeenCalled()
    expect(switchRepo).not.toHaveBeenCalled()
    expect(open).toHaveBeenCalledWith(
      'https://dev.azure.com/contoso/Data/_workitems/edit/2', '_blank', 'noopener,noreferrer',
    )
    open.mockRestore()
  })

  it('says when no Azure DevOps repo is connected', async () => {
    azureWorkItems.mockResolvedValue({ scope: 'assigned', state: 'open', orgs: [], items: [] })
    renderView()
    expect(await screen.findByText('No Azure DevOps repository is connected.')).toBeTruthy()
  })
})

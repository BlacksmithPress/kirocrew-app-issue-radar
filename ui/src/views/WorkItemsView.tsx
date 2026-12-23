import { useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ExternalLink, RefreshCw } from 'lucide-react'
import ErrorNotice from '../host/ErrorNotice'
import { RadioChipGroup, radioChip } from '../host/RadioChipGroup'
import SimpleSelect from '../host/SimpleSelect'
import { safeHttpUrl } from '../host/safeUrl'
import { i18nT } from '../host/i18n'
import { issueRadarApi, type AzureWorkItem, type AzureWorkItemScope, type AzureWorkItemState } from '../api'
import { useIssueRadar } from '../context'
import { relativeTimeOrDate } from '../lib/format'
import { repoScopeKey } from '../lib/links'

const K = 'apps.issueRadar.views.workItemsView'

const SCOPES: AzureWorkItemScope[] = ['assigned', 'created', 'projects']
const STATES: AzureWorkItemState[] = ['open', 'closed', 'all']
type SortKey = 'updated' | 'created' | 'number'
const SORTS: SortKey[] = ['updated', 'created', 'number']

/** Text the search box matches against: id, title, type, state, project, people, tags. */
function haystack(item: AzureWorkItem): string {
  return [
    String(item.number),
    item.title,
    item.type,
    item.work_item_state,
    item.project,
    item.author ?? '',
    ...item.assignees,
    ...item.labels,
  ]
    .join(' ')
    .toLowerCase()
}

function compare(a: AzureWorkItem, b: AzureWorkItem, sort: SortKey): number {
  if (sort === 'number') return b.number - a.number
  const field = sort === 'created' ? 'created_at' : 'updated_at'
  return String(b[field] ?? '').localeCompare(String(a[field] ?? ''))
}

/** Work items dashboard — Azure DevOps work items across every connected
 * organization, not just the selected repository's project.
 *
 * The server answers one scope and state at a time (assigned to me, created by
 * me, or every item in the connected projects); project, type, search and sort
 * are applied here over that answer, so changing them costs no request. Read on
 * demand: the query runs while this tab is mounted and on Refresh, never on
 * window focus. A row whose project has a connected repository opens inside
 * Issue Radar; any other row opens in Azure DevOps. */
export default function WorkItemsView() {
  const { switchRepo, setSelectedIssue, setStateFilter, openIssues } = useIssueRadar()
  const queryClient = useQueryClient()
  const [opening, setOpening] = useState<number | null>(null)
  const [scope, setScope] = useState<AzureWorkItemScope>('assigned')
  const [state, setState] = useState<AzureWorkItemState>('open')
  const [project, setProject] = useState('')
  const [type, setType] = useState('')
  const [search, setSearch] = useState('')
  const [sort, setSort] = useState<SortKey>('updated')

  const query = useQuery({
    queryKey: ['issue-radar', 'azure-work-items', scope, state],
    queryFn: () => issueRadarApi.azureWorkItems(scope, state),
    refetchOnWindowFocus: false,
    retry: false,
  })
  const items = useMemo(() => query.data?.items ?? [], [query.data])

  const projects = useMemo(() => [...new Set(items.map((i) => i.project))].sort(), [items])
  const types = useMemo(() => [...new Set(items.map((i) => i.type).filter(Boolean))].sort(), [items])

  const needle = search.trim().toLowerCase()
  const shown = useMemo(
    () =>
      items
        .filter((i) => (!project || i.project === project) && (!type || i.type === type))
        .filter((i) => !needle || haystack(i).includes(needle))
        .sort((a, b) => compare(a, b, sort)),
    [items, project, type, needle, sort],
  )

  const failed = (query.data?.orgs ?? []).filter((o) => o.error)
  const truncated = (query.data?.orgs ?? []).some((o) => o.truncated)

  const openInAzure = (item: AzureWorkItem) => {
    const url = safeHttpUrl(item.url)
    if (url) window.open(url, '_blank', 'noopener,noreferrer')
  }

  /** Open a row inside Issue Radar only when the repo's own list holds it, because
   * the detail pane resolves the selected number from that list and shows nothing
   * for a number it lacks. The Open list holds every open item of the project, but
   * the Closed list holds only the project's most recent closed items, so an older
   * closed item is not in it. The list is read under the key the page itself uses,
   * so a hit also leaves the list warm for the switch; anything else (no connected
   * repo, a failed read, an item the list lacks) opens Azure DevOps instead. */
  const open = async (item: AzureWorkItem) => {
    if (!item.repo) return openInAzure(item)
    const ref = {
      owner: `${item.org}/${item.project}`,
      repo: item.repo,
      provider: 'azure' as const,
      host: 'dev.azure.com',
    }
    setOpening(item.number)
    let listed = false
    try {
      const list = await queryClient.fetchQuery({
        queryKey: ['issue-radar', 'issues', repoScopeKey(ref), item.state],
        queryFn: () => issueRadarApi.issues(ref, { state: item.state }),
        staleTime: 60_000,
      })
      listed = list.issues.some((i) => i.number === item.number)
    } catch {
      listed = false
    } finally {
      setOpening(null)
    }
    if (!listed) return openInAzure(item)
    switchRepo(ref)
    // The list is fetched for its state filter, and switching repos keeps that
    // filter, so it is set from the row before the item is selected.
    setStateFilter(item.state)
    setSelectedIssue(item.number)
    openIssues()
  }

  return (
    <div className="p-6 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-[13px] text-muted">{i18nT(`${K}.intro`)}</p>
        <button
          type="button"
          onClick={() => void query.refetch()}
          disabled={query.isFetching}
          className="inline-flex items-center gap-1.5 rounded-lg border border-border px-3 py-1.5 text-[13px] text-text hover:bg-bg-hover disabled:opacity-50"
        >
          <RefreshCw size={14} aria-hidden="true" className={query.isFetching ? 'animate-spin' : undefined} />
          {i18nT(`${K}.refresh`)}
        </button>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <RadioChipGroup ariaLabel={i18nT(`${K}.scope_label`)} className="flex flex-wrap gap-1">
          {SCOPES.map((s) => (
            <button
              key={s}
              type="button"
              {...radioChip(scope === s)}
              data-testid={`work-items-scope-${s}`}
              onClick={() => { setScope(s); setProject(''); setType('') }}
              className={`rounded-md border px-2.5 py-1 text-[12.5px] transition-colors focus-ring ${
                scope === s ? 'border-accent bg-accent-subtle text-text' : 'border-border text-muted hover:bg-bg-hover'
              }`}
            >
              {i18nT(`${K}.scope_${s}`)}
            </button>
          ))}
        </RadioChipGroup>
        <SimpleSelect
          aria-label={i18nT(`${K}.state_label`)}
          options={STATES}
          optionLabels={STATES.map((s) => i18nT(`${K}.state_${s}`))}
          value={state}
          onChange={(v) => setState(v as AzureWorkItemState)}
        />
        <SimpleSelect
          aria-label={i18nT(`${K}.project_label`)}
          options={projects}
          value={project}
          clearLabel={i18nT(`${K}.all_projects`)}
          onChange={setProject}
        />
        <SimpleSelect
          aria-label={i18nT(`${K}.type_label`)}
          options={types}
          value={type}
          clearLabel={i18nT(`${K}.all_types`)}
          onChange={setType}
        />
        <SimpleSelect
          aria-label={i18nT(`${K}.sort_label`)}
          options={SORTS}
          optionLabels={SORTS.map((s) => i18nT(`${K}.sort_${s}`))}
          value={sort}
          onChange={(v) => setSort(v as SortKey)}
        />
        <input
          type="search"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder={i18nT(`${K}.search_placeholder`)}
          aria-label={i18nT(`${K}.search_placeholder`)}
          data-testid="work-items-search"
          className="min-w-[200px] flex-1 rounded-md border border-border bg-bg-elevated px-2 py-1 text-[13px] text-text"
        />
      </div>

      {query.isPending ? (
        <p className="text-[13px] text-muted" role="status">{i18nT(`${K}.loading`)}</p>
      ) : query.isError ? (
        <ErrorNotice
          title={i18nT(`${K}.couldn_t_load`)}
          message={query.error instanceof Error ? query.error.message : String(query.error)}
          askAgent
          testId="work-items-error"
        />
      ) : (query.data?.orgs.length ?? 0) === 0 ? (
        <p className="text-[13px] text-muted">{i18nT(`${K}.no_azure_repo`)}</p>
      ) : (
        <>
          {failed.length > 0 && (
            <ErrorNotice
              message={i18nT(`${K}.org_failed`, { orgs: failed.map((o) => o.org).join(', ') })}
              variant="inline"
              askAgent
              testId="work-items-org-error"
            />
          )}
          <p className="text-[12px] text-muted" data-testid="work-items-count">
            {i18nT(`${K}.count`, { shown: shown.length, total: items.length })}
          </p>
          {shown.length === 0 ? (
            <p className="text-[13px] text-muted">{i18nT(`${K}.none_match`)}</p>
          ) : (
            <ul className="divide-y divide-border rounded-xl border border-border bg-bg">
              {shown.map((item) => (
                <WorkItemRow
                  key={`${item.org}/${item.number}`}
                  item={item}
                  busy={opening === item.number}
                  onOpen={() => void open(item)}
                />
              ))}
            </ul>
          )}
          {truncated && <p className="text-[12px] text-muted">{i18nT(`${K}.truncated`)}</p>}
        </>
      )}
    </div>
  )
}

function WorkItemRow({ item, onOpen, busy }: { item: AzureWorkItem; onOpen: () => void; busy: boolean }) {
  const when = item.updated_at
  const external = safeHttpUrl(item.url)
  return (
    <li className="flex items-center gap-3 px-4 py-2 text-[13px]">
      <button
        type="button"
        onClick={onOpen}
        aria-busy={busy || undefined}
        title={item.repo ? i18nT(`${K}.open_here`) : i18nT(`${K}.open_in_azure`)}
        className="flex min-w-0 flex-1 items-center gap-3 text-left hover:underline"
        data-testid="work-item-row"
      >
        <span className="w-24 shrink-0 truncate text-[12px] text-muted" title={item.type}>{item.type}</span>
        <span className="shrink-0 text-[12px] text-muted">#{item.number}</span>
        <span className="min-w-0 truncate text-text">{item.title}</span>
      </button>
      <span className="hidden shrink-0 text-[12px] text-muted md:inline">{item.work_item_state}</span>
      <span className="hidden w-40 shrink-0 truncate text-[12px] text-muted lg:inline" title={item.project}>{item.project}</span>
      <span className="hidden w-44 shrink-0 truncate text-[12px] text-muted xl:inline" title={item.assignees.join(', ')}>
        {item.assignees[0] ?? i18nT(`${K}.unassigned`)}
      </span>
      <span className="w-20 shrink-0 text-right text-[12px] text-muted">{when ? relativeTimeOrDate(when) : ''}</span>
      {external && (
        <a
          href={external}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={i18nT(`${K}.open_in_azure`)}
          title={i18nT(`${K}.open_in_azure`)}
          className="shrink-0 text-muted hover:text-text"
        >
          <ExternalLink size={13} aria-hidden="true" />
        </a>
      )}
    </li>
  )
}

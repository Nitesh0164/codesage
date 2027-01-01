import { Link } from 'react-router'

import { useRepositories } from '../api/queries'
import type { Repository, RepositoryPage } from '../api/types'
import { useUser } from '../api/user'
import { PageHeading } from '../components/PageHeading'
import { ActionError, Empty, LoadError, Loading } from '../components/states'
import { Badge } from '../components/ui/badge'
import { Button } from '../components/ui/button'
import { formatDateTime, gitHubUrl } from '../lib/format'

export function Repositories() {
  return (
    <div className="space-y-6">
      <div>
        <PageHeading title="Repositories">Repositories</PageHeading>
        <p className="mt-1 text-sm text-muted">
          Where the CodeSage app is installed and you have access at GitHub.
        </p>
      </div>
      <List />
    </div>
  )
}

function List() {
  const list = useRepositories()
  if (list.data === undefined) {
    return list.isError ? (
      <LoadError error={list.error} onRetry={() => void list.refetch()} />
    ) : (
      <Loading what="your repositories" />
    )
  }
  const repositories = list.data.pages.flatMap((page) => page.repositories)
  const first = list.data.pages[0]
  if (repositories.length === 0) {
    return <NoRepositories page={first} />
  }
  return (
    <div className="space-y-4">
      <ul className="divide-y rounded-2xl border bg-surface">
        {repositories.map((one) => (
          <Row key={one.id} repository={one} />
        ))}
      </ul>
      {list.hasNextPage && (
        <Button
          variant="outline"
          disabled={list.isFetchingNextPage}
          onClick={() => void list.fetchNextPage()}
        >
          {list.isFetchingNextPage ? 'Loading...' : 'Show more'}
        </Button>
      )}
      {list.isError && <ActionError error={list.error} />}
      {first?.access_synced_at && (
        <p className="text-sm text-muted">
          Confirmed with GitHub on {formatDateTime(first.access_synced_at)}.
        </p>
      )}
      <InstallLink>Install the app for another repository</InstallLink>
    </div>
  )
}

/** Nothing if the server does not know the address of the app. */
function InstallLink({ children }: { children: string }) {
  const slug = useUser().github_app_slug
  return (
    slug !== null && (
      <p className="text-sm">
        <a
          href={gitHubUrl('apps', slug, 'installations', 'new')}
          rel="noreferrer"
          className="rounded text-peach-ink underline"
        >
          {children}
        </a>
      </p>
    )
  )
}

function Row({ repository }: { repository: Repository }) {
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-2 p-4">
      <Link
        to={`/repositories/${repository.id}`}
        className="rounded font-medium wrap-anywhere text-peach-ink underline"
      >
        {repository.full_name}
      </Link>
      <span className="text-sm text-muted">
        {repository.private ? 'private' : 'public'}, your role: {repository.permission}
      </span>
      <Badge
        tone={repository.reviews_enabled ? 'peach' : 'neutral'}
        className="sm:ml-auto"
      >
        {repository.reviews_enabled ? 'Reviews on' : 'Reviews off'}
      </Badge>
    </li>
  )
}

/** An empty list has two reasons, and only one of them means that there are none. */
export function NoRepositories({ page }: { page: RepositoryPage | undefined }) {
  if (page?.access_is_fresh) {
    return (
      <Empty title="No repositories yet">
        Install the CodeSage app at GitHub for a repository that you have access to. It
        appears here shortly afterwards.
        <InstallLink>Install the app at GitHub</InstallLink>
      </Empty>
    )
  }
  return (
    <div role="status">
      <Empty title="Your repositories are not confirmed yet">
        {page?.access_synced_at
          ? 'GitHub has not confirmed your access lately, so nothing is shown. If this stays, sign out and in again.'
          : 'CodeSage is asking GitHub which repositories you may see. This takes a few seconds after the sign-in.'}
      </Empty>
    </div>
  )
}

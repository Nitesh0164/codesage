import { Link, useParams } from 'react-router'

import { ApiError } from '../api/client'
import { useRepository, useRuns } from '../api/queries'
import { ConsentPanel } from '../components/ConsentPanel'
import { PageHeading } from '../components/PageHeading'
import { RunList } from '../components/RunList'
import { ActionError, LoadError, Loading } from '../components/states'
import { Button } from '../components/ui/button'
import { gitHubUrl } from '../lib/format'
import { NotFound } from './NotFound'

export function RepositoryDetail() {
  const { id = '' } = useParams()
  // Only an id of CodeSage gets into the address of a request.
  return /^[1-9]\d{0,18}$/.test(id) ? <Detail key={id} id={id} /> : <NotFound />
}

function Detail({ id }: { id: string }) {
  const repository = useRepository(id)
  const { data, error } = repository

  // Not yours, or not there: the API makes no difference, and neither does this page.
  // Also when it was there a moment ago.
  if (error instanceof ApiError && error.status === 404) {
    return <NotFound />
  }
  return (
    <div className="space-y-6">
      <div>
        <Link to="/repositories" className="rounded text-sm text-peach-ink underline">
          All repositories
        </Link>
        <PageHeading title={data?.full_name ?? 'Repository'}>
          {data?.full_name ?? 'Repository'}
        </PageHeading>
        {data && (
          <p className="mt-1 text-sm text-muted">
            {data.private ? 'private' : 'public'}, your role: {data.permission},{' '}
            <a
              href={gitHubUrl(data.full_name)}
              rel="noreferrer"
              className="rounded text-peach-ink underline"
            >
              open at GitHub
            </a>
          </p>
        )}
      </div>
      {data ? (
        <>
          <ConsentPanel id={id} permission={data.permission} />
          <section aria-labelledby="runs-title" className="space-y-3">
            <h2 id="runs-title" className="text-lg font-semibold">
              Pull requests
            </h2>
            <Runs id={id} fullName={data.full_name} />
          </section>
        </>
      ) : error ? (
        <LoadError error={error} onRetry={() => void repository.refetch()} />
      ) : (
        <Loading what="the repository" />
      )}
    </div>
  )
}

function Runs({ id, fullName }: { id: string; fullName: string }) {
  const list = useRuns(id)
  if (list.data === undefined) {
    return list.isError ? (
      <LoadError error={list.error} onRetry={() => void list.refetch()} />
    ) : (
      <Loading what="the pull requests" />
    )
  }
  return (
    <div className="space-y-4">
      <RunList
        repositoryId={id}
        fullName={fullName}
        runs={list.data.pages.flatMap((page) => page.runs)}
      />
      {list.hasNextPage && (
        <Button
          variant="outline"
          disabled={list.isFetchingNextPage}
          onClick={() => void list.fetchNextPage()}
        >
          {list.isFetchingNextPage ? 'Loading...' : 'Show older'}
        </Button>
      )}
      {list.isError && <ActionError error={list.error} />}
    </div>
  )
}

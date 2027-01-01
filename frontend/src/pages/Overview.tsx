import { Link } from 'react-router'

import { useRepositories } from '../api/queries'
import { useUser } from '../api/user'
import { PageHeading } from '../components/PageHeading'
import { LoadError, Loading } from '../components/states'
import { Button } from '../components/ui/button'
import { Card, CardTitle } from '../components/ui/card'
import { formatDateTime } from '../lib/format'
import { NoRepositories } from './Repositories'

export function Overview() {
  const me = useUser()
  return (
    <div className="space-y-6">
      <div>
        <PageHeading title="Overview">
          Hello, {me.user.name?.trim() || me.user.login}
        </PageHeading>
        <p className="mt-1 text-sm text-muted">
          You are signed in until {formatDateTime(me.session.expires_at)} at the latest.
        </p>
      </div>
      <Numbers />
      <Card>
        <CardTitle>How a repository gets reviews</CardTitle>
        <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-muted">
          <li>The CodeSage app is installed for the repository at GitHub.</li>
          <li>An administrator of the repository reads the consent text and agrees.</li>
          <li>An administrator switches the reviews on.</li>
          <li>The next pull request that is opened or changed is reviewed.</li>
        </ol>
      </Card>
    </div>
  )
}

function Numbers() {
  const list = useRepositories()
  if (list.data === undefined) {
    return list.isError ? (
      <LoadError error={list.error} onRetry={() => void list.refetch()} />
    ) : (
      <Loading what="your repositories" />
    )
  }
  const repositories = list.data.pages.flatMap((page) => page.repositories)
  if (repositories.length === 0) {
    return <NoRepositories page={list.data.pages[0]} />
  }
  // There may be more than were loaded. Then the numbers say so.
  const more = list.hasNextPage ? '+' : ''
  const on = repositories.filter((one) => one.reviews_enabled).length
  return (
    <Card className="flex flex-wrap items-end gap-x-10 gap-y-4">
      <dl className="flex flex-wrap gap-x-10 gap-y-4">
        <Number name="Repositories you can see" value={`${repositories.length}${more}`} />
        <Number name="With reviews switched on" value={`${on}${more}`} />
      </dl>
      <Button asChild variant="outline" className="sm:ml-auto">
        <Link to="/repositories">Show repositories</Link>
      </Button>
    </Card>
  )
}

function Number({ name, value }: { name: string; value: string }) {
  return (
    <div className="flex flex-col-reverse">
      <dt className="text-sm text-muted">{name}</dt>
      <dd className="text-3xl font-semibold">{value}</dd>
    </div>
  )
}

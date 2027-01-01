import { Link } from 'react-router'

import { PageHeading } from '../components/PageHeading'
import { Button } from '../components/ui/button'

export function NotFound() {
  return (
    <div className="space-y-4">
      <PageHeading title="Not found">There is nothing here</PageHeading>
      <p className="text-muted">
        This page does not exist, or you have no access to it at GitHub.
      </p>
      <Button asChild variant="outline">
        <Link to="/">To the start page</Link>
      </Button>
    </div>
  )
}

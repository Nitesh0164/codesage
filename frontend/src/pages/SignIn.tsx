import { Navigate, useSearchParams } from 'react-router'

import { useMe } from '../api/queries'
import { PageHeading } from '../components/PageHeading'
import { Button } from '../components/ui/button'
import { Card } from '../components/ui/card'

// LoginFailure in backend/src/app/services/login.py.
const FAILURES = new Map([
  ['state_invalid', 'This sign-in was too old or was started elsewhere. Please try again.'],
  ['access_denied', 'You cancelled the sign-in at GitHub.'],
  ['github_error', 'GitHub did not complete the sign-in. Please try again.'],
  ['unavailable', 'GitHub could not be reached. Please try again in a moment.'],
  [
    'signups_closed',
    'New accounts are closed at the moment. No account was created for you. Whoever has signed in here before still can.',
  ],
])

const START_PAGE = '/overview'

export function SignIn() {
  const [query] = useSearchParams()
  const me = useMe().data
  const error = query.get('error')

  if (me) {
    return <Navigate to={START_PAGE} replace />
  }
  // The API checks it again and only accepts a path of its own.
  const next = query.get('next') ?? START_PAGE
  return (
    <Card className="mx-auto max-w-md space-y-4">
      <PageHeading title="Sign in">Sign in</PageHeading>
      {error !== null && (
        <p role="alert" className="rounded-lg bg-critical-soft p-3 text-sm text-critical">
          {FAILURES.get(error) ?? 'The sign-in did not work. Please try again.'}
        </p>
      )}
      <p className="text-sm text-muted">
        CodeSage uses your GitHub account to find out which repositories you may see. It
        gets no password.
      </p>
      {/* A real link and no route: the API answers with the way to GitHub. */}
      <Button asChild className="w-full">
        <a href={`/auth/github/login?next=${encodeURIComponent(next)}`}>
          Continue with GitHub
        </a>
      </Button>
    </Card>
  )
}

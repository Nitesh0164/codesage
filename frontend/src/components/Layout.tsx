import { Link, NavLink, Outlet, useNavigate } from 'react-router'

import { useMe, useSignOut } from '../api/queries'
import type { Me } from '../api/types'
import { cn } from '../lib/utils'
import { ActionError } from './states'
import { Button } from './ui/button'

const PAGES = [
  { to: '/overview', name: 'Overview' },
  { to: '/repositories', name: 'Repositories' },
  { to: '/usage', name: 'My usage' },
]

/** Only the way there. Who is one is decided by the API, for every request. */
const ADMIN = { to: '/admin', name: 'Administration' }

export function Layout() {
  const me = useMe().data
  return (
    <div className="flex min-h-dvh flex-col">
      <a
        href="#content"
        className="sr-only bg-surface text-peach-ink focus:not-sr-only focus:absolute focus:z-10 focus:m-2 focus:rounded-lg focus:p-2"
      >
        Skip to content
      </a>
      <header className="border-b bg-surface">
        <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-x-6 gap-y-2 px-4 py-3">
          <Link to="/" className="rounded text-lg font-semibold text-ink">
            Code<span className="text-peach-ink">Sage</span>
          </Link>
          {me ? <SignedIn me={me} /> : <SignedOut />}
        </div>
      </header>
      <main id="content" tabIndex={-1} className="mx-auto w-full max-w-5xl flex-1 px-4 py-8 outline-none">
        <Outlet />
      </main>
      <footer className="border-t bg-subtle">
        <p className="mx-auto max-w-5xl px-4 py-4 text-sm text-muted">
          CodeSage is a demo project. Its reviews are written by an AI and may be wrong.
        </p>
      </footer>
    </div>
  )
}

function SignedOut() {
  return (
    <Link to="/login" className="ml-auto rounded text-sm font-medium text-peach-ink underline">
      Sign in
    </Link>
  )
}

function SignedIn({ me }: { me: Me }) {
  const signOut = useSignOut()
  const navigate = useNavigate()
  return (
    <>
      <nav aria-label="Main" className="flex flex-wrap gap-1">
        {(me.is_admin ? [...PAGES, ADMIN] : PAGES).map(({ to, name }) => (
          <NavLink
            key={to}
            to={to}
            className={({ isActive }) =>
              cn(
                'rounded-lg px-3 py-2 text-sm font-medium',
                isActive ? 'bg-peach-100 text-peach-ink' : 'text-muted hover:bg-subtle',
              )
            }
          >
            {name}
          </NavLink>
        ))}
      </nav>
      <div className="ml-auto flex items-center gap-3">
        <span className="max-w-32 truncate text-sm text-muted">{me.user.login}</span>
        <Button
          variant="outline"
          disabled={signOut.isPending}
          onClick={() =>
            signOut.mutate(me, { onSuccess: () => void navigate('/') })
          }
        >
          Sign out
        </Button>
      </div>
      {signOut.isError && (
        <div className="w-full">
          <ActionError error={signOut.error} />
        </div>
      )}
    </>
  )
}

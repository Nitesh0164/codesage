import { NavLink, Outlet, useLocation } from 'react-router'

import { useUser } from '../../api/user'
import { cn } from '../../lib/utils'
import { NotFound } from '../../pages/NotFound'
import { ErrorBoundary } from '../ErrorBoundary'
import { EmergencyStop } from './EmergencyStop'

const PAGES = [
  { to: '/admin', name: 'State and budget' },
  { to: '/admin/switches', name: 'Switches' },
  { to: '/admin/accounts', name: 'Accounts' },
  { to: '/admin/sandbox', name: 'Sandbox' },
  { to: '/admin/users', name: 'Users' },
  { to: '/admin/audit-log', name: 'Audit log' },
]

/** For administrators. This only hides what would not work: the API decides, and for
    everybody else these addresses do not exist. */
export function AdminLayout() {
  const { is_admin } = useUser()
  const { pathname } = useLocation()
  if (!is_admin) {
    return <NotFound />
  }
  return (
    <div className="space-y-6">
      <nav aria-label="Administration" className="flex flex-wrap gap-1 border-b pb-3">
        {PAGES.map(({ to, name }) => (
          <NavLink
            key={to}
            to={to}
            end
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
      <EmergencyStop />
      {/* A mistake in one page must not take the stop away. */}
      <ErrorBoundary
        key={pathname}
        fallback={
          <p role="alert" className="text-sm">
            This page has a problem. Load it again, or go to another one.
          </p>
        }
      >
        <Outlet />
      </ErrorBoundary>
    </div>
  )
}

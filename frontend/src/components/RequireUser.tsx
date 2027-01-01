import { Navigate, Outlet, useLocation } from 'react-router'

import { useMe } from '../api/queries'
import { UserContext } from '../api/user'
import { LoadError, Loading } from './states'

/** Everything below is only for somebody who is signed in. This is for convenience:
    what a user may see is decided by the API, for every request. */
export function RequireUser() {
  const me = useMe()
  const location = useLocation()

  if (me.data) {
    return (
      <UserContext.Provider value={me.data}>
        <Outlet />
      </UserContext.Provider>
    )
  }
  if (me.data === null) {
    const next = encodeURIComponent(location.pathname)
    return <Navigate to={`/login?next=${next}`} replace />
  }
  if (me.isError) {
    return <LoadError error={me.error} onRetry={() => void me.refetch()} />
  }
  return <Loading what="your account" />
}

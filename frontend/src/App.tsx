import { QueryClientProvider, type QueryClient } from '@tanstack/react-query'
import { Route, Routes } from 'react-router'

import { AdminLayout } from './components/admin/AdminLayout'
import { ErrorBoundary } from './components/ErrorBoundary'
import { Layout } from './components/Layout'
import { RequireUser } from './components/RequireUser'
import { Accounts } from './pages/admin/Accounts'
import { AdminOverview } from './pages/admin/AdminOverview'
import { AuditLog } from './pages/admin/AuditLog'
import { Sandbox } from './pages/admin/Sandbox'
import { Switches } from './pages/admin/Switches'
import { Users } from './pages/admin/Users'
import { Landing } from './pages/Landing'
import { NotFound } from './pages/NotFound'
import { Overview } from './pages/Overview'
import { Repositories } from './pages/Repositories'
import { RepositoryDetail } from './pages/RepositoryDetail'
import { RunDetail } from './pages/RunDetail'
import { SignIn } from './pages/SignIn'
import { Usage } from './pages/Usage'

/** Everything but the router, so that a test can begin at any address. */
export default function App({ client }: { client: QueryClient }) {
  return (
    <ErrorBoundary>
      <QueryClientProvider client={client}>
        <Routes>
          <Route element={<Layout />}>
            <Route index element={<Landing />} />
            {/* The API sends the browser here after a sign-in that failed. */}
            <Route path="login" element={<SignIn />} />
            <Route element={<RequireUser />}>
              <Route path="overview" element={<Overview />} />
              <Route path="repositories" element={<Repositories />} />
              <Route path="repositories/:id" element={<RepositoryDetail />} />
              <Route path="repositories/:id/runs/:runId" element={<RunDetail />} />
              <Route path="usage" element={<Usage />} />
              <Route path="admin" element={<AdminLayout />}>
                <Route index element={<AdminOverview />} />
                <Route path="switches" element={<Switches />} />
                <Route path="accounts" element={<Accounts />} />
                <Route path="sandbox" element={<Sandbox />} />
                <Route path="users" element={<Users />} />
                <Route path="audit-log" element={<AuditLog />} />
                <Route path="*" element={<NotFound />} />
              </Route>
            </Route>
            <Route path="*" element={<NotFound />} />
          </Route>
        </Routes>
      </QueryClientProvider>
    </ErrorBoundary>
  )
}

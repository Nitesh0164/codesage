import { useAdminPages } from '../../api/admin'
import { PagedList } from '../../components/admin/PagedList'
import { Table } from '../../components/admin/Table'
import { PageHeading } from '../../components/PageHeading'
import { formatDateTime, visible } from '../../lib/format'

export function Users() {
  const users = useAdminPages('users')
  return (
    <div className="space-y-6">
      <div>
        <PageHeading title="Users">Users</PageHeading>
        <p className="mt-1 text-sm text-muted">Who has signed in to CodeSage.</p>
      </div>
      <PagedList query={users} what="users" empty="No users yet" items={(page) => page.users}>
        {(all) => (
          <Table label="Users" columns={['Number', 'GitHub name', 'First sign-in', 'Last sign-in']}>
            {all.map((one) => (
              <tr key={one.id}>
                <td className="px-4 py-3">{one.id}</td>
                <th scope="row" className="px-4 py-3 font-medium wrap-anywhere">
                  {visible(one.login)}
                </th>
                <td className="px-4 py-3">{formatDateTime(one.created_at)}</td>
                <td className="px-4 py-3">{formatDateTime(one.last_sign_in_at)}</td>
              </tr>
            ))}
          </Table>
        )}
      </PagedList>
    </div>
  )
}

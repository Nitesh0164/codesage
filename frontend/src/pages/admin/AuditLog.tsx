import { useId, useState } from 'react'

import { useAdminPages } from '../../api/admin'
import type { AuditEntry } from '../../api/admin-types'
import { PagedList } from '../../components/admin/PagedList'
import { Table } from '../../components/admin/Table'
import { PageHeading } from '../../components/PageHeading'
import { formatDateTime, formatUsd } from '../../lib/format'

export function AuditLog() {
  const [changesOnly, setChangesOnly] = useState(true)
  const log = useAdminPages('audit-log', changesOnly ? 'changes_only=true' : undefined)
  const box = useId()
  return (
    <div className="space-y-6">
      <div>
        <PageHeading title="Audit log">Audit log</PageHeading>
        <p className="mt-1 text-sm text-muted">
          Newest first. Every request of an administrator is recorded, also those that only
          read or were refused. A change that was made has an entry of its own, with the old
          and the new value.
        </p>
      </div>
      <div className="flex items-center gap-3">
        <input
          id={box}
          type="checkbox"
          className="size-5 shrink-0 accent-peach-ink"
          checked={changesOnly}
          onChange={(event) => setChangesOnly(event.target.checked)}
        />
        <label htmlFor={box} className="text-sm">
          Only changes with an old and a new value
        </label>
      </div>
      <PagedList
        query={log}
        what="entries"
        empty={changesOnly ? 'No change is recorded yet' : 'Nothing is recorded yet'}
        items={(page) => page.entries}
      >
        {(all) => (
          <Table label="Audit log" columns={['When', 'What', 'About', 'Before', 'After', 'Who']}>
            {all.map((one) => (
              <Row key={one.id} entry={one} />
            ))}
          </Table>
        )}
      </PagedList>
    </div>
  )
}

/** The changes that have values (admin_actions.py). Other entries show their word. */
const CHANGES = new Map([
  ['admin.ai_switch.changed', 'AI switched'],
  ['admin.sandbox_switch.changed', 'Sandbox switched'],
  ['admin.signups_switch.changed', 'New accounts switched'],
  ['admin.emergency_stop.changed', 'Emergency stop'],
  ['admin.day_limit.changed', 'Limit of the day'],
  ['admin.month_limit.changed', 'Limit of the month'],
  ['admin.account_limit.changed', 'Monthly limit of an account'],
  ['admin.quota.changed', 'Quota of an account'],
  ['admin.sandbox_approval.changed', 'Sandbox approval'],
  ['system.repository.became_public', 'Became public, sandbox approval'],
])

const TARGETS = new Map([
  ['github_account', 'GitHub account'],
  ['repository', 'Repository'],
])

function Row({ entry }: { entry: AuditEntry }) {
  const isChange = entry.new_value !== null
  return (
    <tr>
      <td className="px-4 py-3 whitespace-nowrap">{formatDateTime(entry.occurred_at)}</td>
      <th scope="row" className={isChange ? 'px-4 py-3 font-semibold' : 'px-4 py-3 font-normal'}>
        {CHANGES.get(entry.action) ?? entry.action}
      </th>
      <td className="px-4 py-3">
        {entry.target_type === null
          ? '-'
          : `${TARGETS.get(entry.target_type) ?? entry.target_type} ${entry.target_id}`}
      </td>
      <td className="px-4 py-3 whitespace-nowrap">{valueText(entry.old_value)}</td>
      <td className="px-4 py-3 whitespace-nowrap">{valueText(entry.new_value)}</td>
      <td className="px-4 py-3">
        {/* 0: nobody asked for it, CodeSage did it by itself. */}
        {entry.actor_user_id === 0 ? 'CodeSage' : `User ${entry.actor_user_id}`}
      </td>
    </tr>
  )
}

/** "on", "off", "0.40000000" or "10/30": the only forms there are. */
function valueText(value: string | null): string {
  if (value === null) {
    return '-'
  }
  const quota = /^(\d+)\/(\d+)$/.exec(value)
  if (quota) {
    return `${quota[1]} a day, ${quota[2]} a month`
  }
  return /^\d+\.\d+$/.test(value) ? formatUsd(value) : value
}

import { useEffect, useRef, useState, type ReactNode } from 'react'

import { useAdminPages } from '../../api/admin'
import type { AdminRepository } from '../../api/admin-types'
import { ConfirmDialog } from '../../components/admin/ConfirmDialog'
import { Notice } from '../../components/admin/Notice'
import { PagedList } from '../../components/admin/PagedList'
import { PageHeading } from '../../components/PageHeading'
import { Badge } from '../../components/ui/badge'
import { visible } from '../../lib/format'

export function Sandbox() {
  const approvals = useAdminPages('sandbox-approvals')
  const repositories = useAdminPages('repositories')
  const [notice, setNotice] = useState('')
  const title = useRef<HTMLHeadingElement>(null)
  // The button that was pressed goes away with its row, a moment later.
  const wasChanged = useRef(false)
  useEffect(() => {
    if (wasChanged.current && document.activeElement === document.body) {
      wasChanged.current = false
      title.current?.focus()
    }
  }, [approvals.data, repositories.data])

  function done(text: string) {
    wasChanged.current = true
    setNotice(text)
  }

  return (
    <div className="space-y-8">
      <div>
        <PageHeading title="Sandbox">Sandbox approvals</PageHeading>
        <p className="mt-1 text-sm text-muted">
          Code is run only for the repositories in the first list, and only while the sandbox
          is switched on.
        </p>
      </div>
      <Notice text={notice} />

      <section aria-labelledby="approved" className="space-y-3">
        <h2
          id="approved"
          ref={title}
          tabIndex={-1}
          className="text-lg font-semibold outline-none"
        >
          Approved
        </h2>
        <PagedList
          query={approvals}
          what="approved repositories"
          empty="No repository is approved"
          items={(page) => page.repositories}
        >
          {(all) => (
            <ul className="divide-y rounded-2xl border bg-surface">
              {all.map((one) => (
                <Row key={one.id} {...one}>
                  <Withdraw id={one.id} name={visible(one.full_name)} onDone={done} />
                </Row>
              ))}
            </ul>
          )}
        </PagedList>
      </section>

      <section aria-labelledby="all" className="space-y-3">
        <h2 id="all" className="text-lg font-semibold">
          All repositories
        </h2>
        <PagedList
          query={repositories}
          what="repositories"
          empty="No repositories yet"
          items={(page) => page.repositories}
        >
          {(all) => (
            <ul className="divide-y rounded-2xl border bg-surface">
              {all.map((one) => (
                <Row key={one.id} {...one}>
                  <Approve repository={one} onDone={done} />
                </Row>
              ))}
            </ul>
          )}
        </PagedList>
      </section>
    </div>
  )
}

function Row({
  full_name,
  account_login,
  private: isPrivate,
  children,
}: {
  full_name: string
  account_login: string
  private: boolean
  children: ReactNode
}) {
  return (
    <li className="flex flex-wrap items-center gap-3 p-4 text-sm">
      <div className="flex-1 basis-64">
        <p className="font-medium wrap-anywhere">{visible(full_name)}</p>
        <p className="wrap-anywhere text-muted">
          {isPrivate ? 'private' : 'public'}, account {visible(account_login)}
        </p>
      </div>
      {children}
    </li>
  )
}

interface DoneProps {
  onDone: (text: string) => void
}

function Withdraw({ id, name, onDone }: { id: number; name: string } & DoneProps) {
  return (
    <ConfirmDialog
      trigger="Withdraw"
      triggerLabel={`Withdraw the approval of ${name}`}
      variant="danger"
      title={`Withdraw the approval of ${name}?`}
      confirm="Withdraw"
      change={{ kind: 'approval', repositoryId: id, approved: false }}
      onDone={() => onDone(`The approval of ${name} was withdrawn.`)}
    >
      <p>No new test of this repository is run. It can be approved again later.</p>
    </ConfirmDialog>
  )
}

function Approve({ repository, onDone }: { repository: AdminRepository } & DoneProps) {
  if (repository.sandbox_approved) {
    return <Badge tone="peach">Approved</Badge>
  }
  const reason = whyNot(repository)
  if (reason !== null) {
    return <p className="text-muted">{reason}</p>
  }
  const name = visible(repository.full_name)
  return (
    <ConfirmDialog
      trigger="Approve"
      triggerLabel={`Approve ${name}`}
      variant="outline"
      title={`Approve ${name} for the sandbox?`}
      confirm="Approve"
      change={{ kind: 'approval', repositoryId: repository.id, approved: true }}
      onDone={() => onDone(`${name} was approved.`)}
    >
      <p>
        Code of this repository is then run on the server of CodeSage, in containers without a
        network, while the sandbox is switched on. Approve only code that you know.
      </p>
    </ConfirmDialog>
  )
}

/** The same conditions as in the API, which checks them again. */
function whyNot(repository: AdminRepository): string | null {
  if (repository.removed || repository.installation_uninstalled) {
    return 'No longer installed'
  }
  if (repository.installation_suspended) {
    return 'The app is suspended'
  }
  if (!repository.private) {
    return 'Public, so never run'
  }
  return repository.reviews_enabled ? null : 'Reviews are not on'
}

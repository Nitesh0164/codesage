import { useState } from 'react'

import { useAdminPages } from '../../api/admin'
import type { Account } from '../../api/admin-types'
import { FormDialog, type Checked } from '../../components/admin/FormDialog'
import { LimitDialog } from '../../components/admin/LimitDialog'
import { Notice } from '../../components/admin/Notice'
import { PagedList } from '../../components/admin/PagedList'
import { PageHeading } from '../../components/PageHeading'
import { Badge } from '../../components/ui/badge'
import { formatNumber, formatUsd, visible } from '../../lib/format'
import { units } from '../../lib/money'

/** MAX_REVIEW_QUOTA of the API. */
const MOST_REVIEWS = 10_000

export function Accounts() {
  const accounts = useAdminPages('accounts')
  const [notice, setNotice] = useState('')
  return (
    <div className="space-y-6">
      <div>
        <PageHeading title="Accounts">Accounts</PageHeading>
        <p className="mt-1 text-sm text-muted">
          Every GitHub account that has or had the app, with what it may use and what it did
          use.
        </p>
      </div>
      <Notice text={notice} />
      <PagedList
        query={accounts}
        what="accounts"
        empty="No accounts yet"
        items={(page) => page.accounts}
      >
        {(all) => (
          <ul className="divide-y rounded-2xl border bg-surface">
            {all.map((one) => (
              <Row key={one.github_account_id} account={one} onDone={setNotice} />
            ))}
          </ul>
        )}
      </PagedList>
    </div>
  )
}

function Row({ account, onDone }: { account: Account; onDone: (text: string) => void }) {
  const name = visible(account.account_login)
  const { quota, budget_month: budget } = account
  return (
    <li className="space-y-3 p-4 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="font-medium wrap-anywhere">{name}</h2>
        {quota.is_default && <Badge>Quota as usual</Badge>}
        {units(budget.left_usd) === 0n && <Badge tone="warning">Budget used up</Badge>}
      </div>
      <p>
        Reviews: {formatNumber(account.reviews_today)} of {formatNumber(quota.reviews_per_day)}{' '}
        today, {formatNumber(account.reviews_this_month)} of{' '}
        {formatNumber(quota.reviews_per_month)} this month.
      </p>
      <p>
        Cost this month: {formatUsd(budget.spent_usd)} of {formatUsd(budget.limit_usd)}
        {units(budget.reserved_usd) !== 0n &&
          `, and ${formatUsd(budget.reserved_usd)} set aside for open calls`}
        .
      </p>
      <div className="flex flex-wrap gap-3">
        <QuotaDialog
          account={account}
          name={name}
          onDone={() => onDone(`The quota of ${name} was changed.`)}
        />
        <LimitDialog
          what={`the monthly limit of ${name}`}
          current={budget.limit_usd}
          next="The next month begins with the usual limit again."
          change={(limitUsd) => ({
            kind: 'account-limit',
            accountId: account.github_account_id,
            limitUsd,
          })}
          onDone={() => onDone(`The monthly limit of ${name} was lowered.`)}
        />
      </div>
    </li>
  )
}

function QuotaDialog({
  account,
  name,
  onDone,
}: {
  account: Account
  name: string
  onDone: () => void
}) {
  const hint = `A whole number from 0 to ${formatNumber(MOST_REVIEWS)}. 0: no reviews.`
  return (
    <FormDialog
      trigger="Change the quota"
      triggerLabel={`Change the quota of ${name}`}
      title={`Quota of ${name}`}
      fields={[
        {
          name: 'day',
          label: 'Reviews a day',
          hint,
          start: String(account.quota.reviews_per_day),
          inputMode: 'numeric',
        },
        {
          name: 'month',
          label: 'Reviews a month',
          hint: `${hint} Not less than a day.`,
          start: String(account.quota.reviews_per_month),
          inputMode: 'numeric',
        },
      ]}
      check={(values) => checkQuota(account.github_account_id, values)}
      onDone={onDone}
    >
      <p>
        How many reviews this account gets. This can go up and down, and it stays until it is
        changed again.
      </p>
    </FormDialog>
  )
}

function checkQuota(accountId: number, values: Record<string, string>): Checked {
  const [perDay, perMonth] = [values.day, values.month].map((text) =>
    text !== undefined && /^\d{1,5}$/.test(text) && Number(text) <= MOST_REVIEWS
      ? Number(text)
      : null,
  )
  const problem = `Write a whole number from 0 to ${formatNumber(MOST_REVIEWS)}.`
  if (perDay == null) {
    return { field: 'day', problem }
  }
  if (perMonth == null) {
    return { field: 'month', problem }
  }
  if (perDay > perMonth) {
    return { field: 'month', problem: 'A month cannot have fewer reviews than a day.' }
  }
  return { kind: 'quota', accountId, perDay, perMonth }
}

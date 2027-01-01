import { useState, type ReactNode } from 'react'

import { useAdminBudget, useAdminPages, useAdminSettings } from '../../api/admin'
import type { AdminSettings, Reservation, Spending } from '../../api/admin-types'
import { LimitDialog } from '../../components/admin/LimitDialog'
import { Notice } from '../../components/admin/Notice'
import { PagedList } from '../../components/admin/PagedList'
import { aiState } from '../../components/admin/state'
import { PageHeading } from '../../components/PageHeading'
import { Part } from '../../components/Part'
import { Badge } from '../../components/ui/badge'
import { Button } from '../../components/ui/button'
import { Card } from '../../components/ui/card'
import { formatDateTime, formatUsd } from '../../lib/format'
import { percent, units } from '../../lib/money'

export function AdminOverview() {
  const settings = useAdminSettings()
  const budget = useAdminBudget()
  const reservations = useAdminPages('reservations')
  const [notice, setNotice] = useState('')
  const parts = [settings, budget, reservations]
  const isBusy = parts.some((part) => part.isFetching)
  return (
    <div className="space-y-8">
      <div className="flex flex-wrap items-center gap-3">
        <PageHeading title="Administration">State and budget</PageHeading>
        <Button
          variant="outline"
          className="ml-auto"
          disabled={isBusy}
          onClick={() => parts.forEach((part) => void part.refetch())}
        >
          {isBusy ? 'Loading...' : 'Load again'}
        </Button>
      </div>
      <Notice text={notice} />

      <Part title="State" id="state" query={settings}>
        {(data) => <State settings={data} />}
      </Part>

      <Part title="Budget of all users together" id="budget" query={budget}>
        {({ day, month, defaults }) => (
          <div className="grid gap-4 md:grid-cols-2">
            <BudgetCard name="Today" spending={day}>
              <LimitDialog
                what="the limit of today"
                current={day.limit_usd}
                next={`Tomorrow begins with ${formatUsd(defaults.day_usd)} again. Days are counted in UTC.`}
                change={(limitUsd) => ({ kind: 'limit', period: 'day', limitUsd })}
                onDone={() => setNotice('The limit of today was lowered.')}
              />
            </BudgetCard>
            <BudgetCard name="This month" spending={month}>
              <LimitDialog
                what="the limit of this month"
                current={month.limit_usd}
                next={`The next month begins with ${formatUsd(defaults.month_usd)} again.`}
                change={(limitUsd) => ({ kind: 'limit', period: 'month', limitUsd })}
                onDone={() => setNotice('The limit of this month was lowered.')}
              />
            </BudgetCard>
          </div>
        )}
      </Part>

      <section aria-labelledby="reservations" className="space-y-3">
        <h2 id="reservations" className="text-lg font-semibold">
          Money set aside right now
        </h2>
        <p className="text-sm text-muted">
          Before each question to the AI its highest possible cost is set aside.
          {reservations.dataUpdatedAt > 0 &&
            ` Loaded on ${formatDateTime(new Date(reservations.dataUpdatedAt).toISOString())}.`}
        </p>
        <PagedList
          query={reservations}
          what="reservations"
          empty="Nothing is set aside"
          items={(page) => page.reservations}
        >
          {(all) => (
            <ul className="divide-y rounded-2xl border bg-surface">
              {all.map((one) => (
                <ReservationRow key={one.id} reservation={one} />
              ))}
            </ul>
          )}
        </PagedList>
      </section>
    </div>
  )
}

function State({ settings }: { settings: AdminSettings }) {
  const { price, emergency_stop: stop } = settings
  const [line, canCost] = aiState(settings)
  return (
    <Card className="space-y-4">
      <p className={canCost ? 'text-sm font-medium text-medium' : 'text-sm font-medium'}>{line}</p>
      <dl className="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-2">
        <Fact name="AI">
          <Badge tone={settings.ai_enabled ? 'peach' : 'neutral'}>
            {settings.ai_enabled ? 'On' : 'Off'}
          </Badge>
        </Fact>
        <Fact name="Emergency stop">
          <Badge tone={stop.on ? 'danger' : 'neutral'}>{stop.on ? 'On' : 'Off'}</Badge>
        </Fact>
        <Fact name="Sandbox">
          <Badge tone={settings.sandbox_enabled ? 'peach' : 'neutral'}>
            {settings.sandbox_enabled ? 'On' : 'Off'}
          </Badge>
        </Fact>
        <Fact name="New accounts">
          <Badge tone={settings.signups_enabled ? 'peach' : 'neutral'}>
            {settings.signups_enabled ? 'On' : 'Off'}
          </Badge>
        </Fact>
        <Fact name="Real calls (OPENAI_LIVE, only on the server)">
          {settings.openai_live ? 'Allowed' : 'Not allowed'}
        </Fact>
        <Fact name="Model">{settings.model}</Fact>
        <Fact name="Reasoning effort">
          {settings.reasoning_effort_review} for reviews, {settings.reasoning_effort_tests} for
          tests
        </Fact>
        <Fact name="Price for a million tokens">
          {price === null ? (
            'None in force, so no call is possible.'
          ) : (
            <>
              {formatUsd(price.input_usd)} in, {formatUsd(price.cached_input_usd)} in from the
              cache, {formatUsd(price.cache_write_usd)} written to the cache,{' '}
              {formatUsd(price.output_usd)} out. Since {formatDateTime(price.effective_from)}.
              {!price.covers_longest_call &&
                ' It does not cover the longest call, so AI cannot be switched on.'}
            </>
          )}
        </Fact>
      </dl>
    </Card>
  )
}

function Fact({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div>
      <dt className="text-muted">{name}</dt>
      <dd className="mt-0.5 wrap-anywhere">{children}</dd>
    </div>
  )
}

function BudgetCard({
  name,
  spending,
  children,
}: {
  name: string
  spending: Spending
  children: ReactNode
}) {
  const left = units(spending.left_usd)
  return (
    <Card className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="font-medium">{name}</h3>
        {left === 0n && <Badge tone="warning">Used up</Badge>}
        <p className="ml-auto font-semibold">
          {formatUsd(spending.spent_usd)} of {formatUsd(spending.limit_usd)}
        </p>
      </div>
      {/* The same as the text, for the eye. */}
      <div aria-hidden className="h-2 overflow-hidden rounded-full border bg-subtle">
        <div
          className="h-full bg-primary"
          style={{ width: `${percent(spending.spent_usd, spending.limit_usd)}%` }}
        />
      </div>
      <p className="text-sm text-muted">
        Set aside for open calls: {formatUsd(spending.reserved_usd)}. Left:{' '}
        {formatUsd(spending.left_usd)}.
      </p>
      {children}
    </Card>
  )
}

const STATUS = new Map([
  ['reserved', 'Not sent yet'],
  ['dispatched', 'Sent, the cost is not known yet'],
])

function ReservationRow({ reservation }: { reservation: Reservation }) {
  return (
    <li className="flex flex-wrap items-baseline gap-x-3 gap-y-1 p-4 text-sm">
      <span className="font-medium">{formatUsd(reservation.reserved_usd)}</span>
      <span>{STATUS.get(reservation.status) ?? reservation.status}</span>
      <span className="text-muted sm:ml-auto">
        {reservation.review_run_id !== null && `Review ${reservation.review_run_id}, `}
        since {formatDateTime(reservation.created_at)}, until{' '}
        {formatDateTime(reservation.expires_at)} at the latest
      </span>
    </li>
  )
}

import type { ReactNode } from 'react'

import { useOwnUsage } from '../api/queries'
import type { OwnUsage } from '../api/types'
import { PageHeading } from '../components/PageHeading'
import { ActionError, LoadError, Loading } from '../components/states'
import { Badge } from '../components/ui/badge'
import { Card, CardTitle } from '../components/ui/card'
import { formatDateTime, formatNumber, formatUsd } from '../lib/format'

export function Usage() {
  const usage = useOwnUsage()
  return (
    <div className="space-y-6">
      <PageHeading title="My usage">My usage</PageHeading>
      {usage.data ? (
        <>
          {usage.isError && <ActionError error={usage.error} />}
          <Numbers usage={usage.data} />
        </>
      ) : usage.isError ? (
        <LoadError error={usage.error} onRetry={() => void usage.refetch()} />
      ) : (
        <Loading what="your usage" />
      )}
    </div>
  )
}

function Numbers({ usage }: { usage: OwnUsage }) {
  const isReserved = Number(usage.reserved_usd) > 0
  return (
    <>
      <p className="text-sm wrap-anywhere text-muted">
        What was done for the repositories of {usage.account_login}, whoever opened the pull
        request. Reviews for an organisation count for the organisation and are not shown here.
      </p>
      <Card className="space-y-5">
        <CardTitle>Reviews</CardTitle>
        {usage.reviews_per_day === 0 ? (
          <p className="text-sm">This account gets no reviews at the moment.</p>
        ) : (
          <>
            <Meter
              name="Today"
              used={usage.reviews_today}
              limit={usage.reviews_per_day}
              text={`${formatNumber(usage.reviews_today)} of ${formatNumber(usage.reviews_per_day)}`}
            >
              Begins again on {formatDateTime(usage.day_ends_at)}.
            </Meter>
            <Meter
              name="This month"
              used={usage.reviews_this_month}
              limit={usage.reviews_per_month}
              text={`${formatNumber(usage.reviews_this_month)} of ${formatNumber(usage.reviews_per_month)}`}
            >
              Begins again on {formatDateTime(usage.month_ends_at)}.
            </Meter>
          </>
        )}
      </Card>
      <Card className="space-y-5">
        <CardTitle>Cost of the AI</CardTitle>
        <Meter
          name="This month"
          used={Number(usage.spent_usd)}
          limit={Number(usage.limit_usd)}
          text={`${formatUsd(usage.spent_usd)} of ${formatUsd(usage.limit_usd)}`}
        >
          {isReserved && `Reviews under way can add up to ${formatUsd(usage.reserved_usd)}. `}
          CodeSage pays this, not you. At the limit there are no more reviews until{' '}
          {formatDateTime(usage.month_ends_at)}. All users together have a limit as well, so
          reviews can stop earlier.
        </Meter>
      </Card>
    </>
  )
}

interface MeterProps {
  name: string
  /** Numbers for the length of the bar only. What is read is `text`. */
  used: number
  limit: number
  text: string
  children: ReactNode
}

function Meter({ name, used, limit, text, children }: MeterProps) {
  const share = limit > 0 ? Math.min(used / limit, 1) : 1
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-x-3">
        <h3 className="text-sm text-muted">{name}</h3>
        {share === 1 && <Badge tone="warning">Used up</Badge>}
        <p className="ml-auto font-semibold">{text}</p>
      </div>
      {/* The same as the text above, for the eye. */}
      <div aria-hidden className="h-2 overflow-hidden rounded-full border bg-subtle">
        <div className="h-full bg-primary" style={{ width: `${share * 100}%` }} />
      </div>
      <p className="text-sm text-muted">{children}</p>
    </div>
  )
}

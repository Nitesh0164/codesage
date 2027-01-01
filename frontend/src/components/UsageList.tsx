import type { ModelCall, RunUsage } from '../api/types'
import { formatDateTime, formatDuration, formatNumber, formatUsd } from '../lib/format'
import { Empty } from './states'
import { CALL_OUTCOMES, CALL_TASKS } from './trace'

/** What the review did cost, question by question. */
export function UsageList({ usage }: { usage: RunUsage }) {
  if (usage.calls.length === 0) {
    return <Empty title="The AI was not asked">So this review did cost nothing.</Empty>
  }
  const isExact = usage.calls.every((call) => call.cost_usd === null || call.cost_is_exact)
  return (
    <>
      <p className="text-sm">
        <span className="font-medium">
          Total: {!isExact && 'at most '}
          {formatUsd(usage.total_usd)}
          {!usage.total_is_final && ' so far'}
        </span>
        {!usage.total_is_final && (
          <span className="text-muted"> A call is still open. Its cost is not in this yet.</span>
        )}
        {!isExact && (
          <span className="text-muted">
            {' '}
            Where the real cost is not known, the most it can be is counted.
          </span>
        )}
      </p>
      <ol className="divide-y rounded-2xl border bg-surface">
        {usage.calls.map((call, index) => (
          // They come in the order of time and none is ever taken out.
          <li key={index} className="p-4 text-sm">
            <OneCall call={call} />
          </li>
        ))}
      </ol>
    </>
  )
}

function OneCall({ call }: { call: ModelCall }) {
  return (
    <>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-medium">
          {(call.task && CALL_TASKS[call.task]) ?? 'Question to the AI'}
        </span>
        <span className="text-muted">{outcomeOf(call)}</span>
        <span className="font-medium sm:ml-auto">{costOf(call)}</span>
      </div>
      <p className="mt-1 text-muted">
        {[
          formatDateTime(call.at),
          call.model,
          call.reasoning_effort && `effort ${call.reasoning_effort}`,
          tokensOf(call),
          call.duration_ms !== null && formatDuration(call.duration_ms),
        ]
          .filter(Boolean)
          .join(', ')}
      </p>
    </>
  )
}

function costOf(call: ModelCall): string {
  if (call.simulated) {
    return 'no cost'
  }
  if (call.cost_usd === null) {
    return 'still open'
  }
  return call.cost_is_exact
    ? formatUsd(call.cost_usd)
    : `at most ${formatUsd(call.cost_usd)}`
}

function outcomeOf(call: ModelCall): string {
  if (call.simulated) {
    return 'simulated, no AI was asked'
  }
  if (call.outcome === null) {
    return call.cost_usd === null ? 'under way' : 'nobody knows how it ended'
  }
  return CALL_OUTCOMES[call.outcome] ?? 'unknown'
}

function tokensOf(call: ModelCall): string | null {
  if (call.simulated) {
    return null
  }
  if (call.input_tokens === null || call.output_tokens === null) {
    return 'tokens not known'
  }
  const cached = call.cached_input_tokens
    ? ` (${formatNumber(call.cached_input_tokens)} cached)`
    : ''
  return `${formatNumber(call.input_tokens)} tokens in${cached}, ${formatNumber(call.output_tokens)} out`
}

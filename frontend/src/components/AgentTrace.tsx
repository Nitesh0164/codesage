import type { ToolCall } from '../api/types'
import { formatDuration, place } from '../lib/format'
import { Empty } from './states'
import { TOOL_OUTCOMES, TOOLS } from './trace'
import { Badge } from './ui/badge'

/** Where the model looked. What it saw there is not stored, so it is not here. */
export function AgentTrace({ calls }: { calls: ToolCall[] }) {
  if (calls.length === 0) {
    return (
      <Empty title="The AI used no tools">It got the change itself and asked for no more.</Empty>
    )
  }
  return (
    <>
      <p className="text-sm text-muted">
        Only the places are stored, not what was read there.
      </p>
      <ol className="divide-y rounded-2xl border bg-surface">
        {calls.map((call) => {
          const outcome: (typeof TOOL_OUTCOMES)['ok'] | undefined = TOOL_OUTCOMES[call.outcome]
          return (
            <li key={call.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 p-4 text-sm">
              <span className="text-muted">Step {call.step}</span>
              <span className="font-medium">{TOOLS[call.tool] ?? TOOLS.unknown}</span>
              <Badge tone={outcome?.tone ?? 'neutral'}>{outcome?.label ?? 'Unknown'}</Badge>
              <span className="text-muted sm:ml-auto">{formatDuration(call.duration_ms)}</span>
              {call.path !== null && (
                <span className="w-full font-mono wrap-anywhere text-muted">
                  {place(call.path, call.line_start, call.line_end)}
                </span>
              )}
            </li>
          )
        })}
      </ol>
    </>
  )
}

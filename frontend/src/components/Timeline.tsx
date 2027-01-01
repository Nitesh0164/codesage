import type { ReactNode } from 'react'

import { isOpen } from '../api/queries'
import type { Run } from '../api/types'
import { formatDateTime, formatDuration, gitHubUrl } from '../lib/format'

/** When what happened. What did not happen says so, or is not there. */
export function Timeline({ run, fullName }: { run: Run; fullName: string }) {
  const open = isOpen(run)
  return (
    <section aria-labelledby="timeline-title" className="space-y-3">
      <h2 id="timeline-title" className="text-lg font-semibold">
        Timeline
      </h2>
      <ol className="space-y-3 border-l-2 pl-4 text-sm">
        <Step name="Pull request arrived" at={run.created_at} />
        {(run.started_at !== null || open) && (
          <Step name="Review began" at={run.started_at}>
            {run.head_sha !== null && (
              <>
                {run.base_sha !== null && (
                  <>
                    from <Commit fullName={fullName} sha={run.base_sha} />{' '}
                  </>
                )}
                to <Commit fullName={fullName} sha={run.head_sha} />
              </>
            )}
          </Step>
        )}
        {(run.finished_at !== null || open) && (
          <Step name="Ended" at={run.finished_at}>
            {took(run)}
          </Step>
        )}
      </ol>
    </section>
  )
}

function Step({ name, at, children }: { name: string; at: string | null; children?: ReactNode }) {
  return (
    <li>
      <span className="font-medium">{name}</span>{' '}
      <span className="text-muted">
        {at === null ? 'not yet' : <time dateTime={at}>{formatDateTime(at)}</time>} {children}
      </span>
    </li>
  )
}

function Commit({ fullName, sha }: { fullName: string; sha: string }) {
  return (
    <a
      href={gitHubUrl(fullName, 'commit', sha)}
      rel="noreferrer"
      className="rounded font-mono text-peach-ink underline"
    >
      {sha.slice(0, 7)}
    </a>
  )
}

function took(run: Run): string | null {
  if (run.started_at === null || run.finished_at === null) {
    return null
  }
  const ms = Date.parse(run.finished_at) - Date.parse(run.started_at)
  return ms >= 0 ? `after ${formatDuration(ms)}` : null
}

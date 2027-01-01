import { Link } from 'react-router'

import type { Run } from '../api/types'
import { count, formatDateTime, gitHubUrl } from '../lib/format'
import { describeRun } from './runs'
import { Empty } from './states'
import { Badge } from './ui/badge'

/** The pull requests of one repository and what became of them, newest first. */
export function RunList({
  repositoryId,
  fullName,
  runs,
}: {
  repositoryId: string
  fullName: string
  runs: Run[]
}) {
  if (runs.length === 0) {
    return (
      <Empty title="No pull requests yet">
        The next one that is opened or changed appears here.
      </Empty>
    )
  }
  return (
    <ul className="divide-y rounded-2xl border bg-surface">
      {runs.map((run) => {
        const { label, tone, text } = describeRun(run)
        return (
          <li key={run.id} className="p-4">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <Link
                to={`/repositories/${repositoryId}/runs/${run.id}`}
                className="rounded font-medium text-peach-ink underline"
              >
                Pull request #{run.pull_request_number}
              </Link>
              <Badge tone={tone}>{label}</Badge>
              <time dateTime={run.created_at} className="text-sm text-muted sm:ml-auto">
                {formatDateTime(run.created_at)}
              </time>
            </div>
            <p className="mt-1 text-sm text-muted">
              {text}
              {run.files_reviewed !== null &&
                ` ${count(run.files_reviewed, 'file')} reviewed, ${run.files_left_out ?? 0} left out.`}{' '}
              <a
                href={gitHubUrl(fullName, 'pull', run.pull_request_number)}
                aria-label={`Open #${run.pull_request_number} at GitHub`}
                rel="noreferrer"
                className="rounded text-peach-ink underline"
              >
                open at GitHub
              </a>
            </p>
          </li>
        )
      })}
    </ul>
  )
}

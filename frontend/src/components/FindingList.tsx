import type { Finding, Run } from '../api/types'
import { count, formatDateTime, gitHubUrl, place, visible } from '../lib/format'
import { CodeBlock } from './CodeBlock'
import { CATEGORIES, SEVERITIES, SOURCES, worstFirst } from './findings'
import { isPartial } from './runs'
import { Empty } from './states'
import { Badge } from './ui/badge'

interface Props {
  run: Run
  fullName: string
  findings: Finding[]
}

export function FindingList({ run, fullName, findings }: Props) {
  if (findings.length === 0) {
    return <Nothing run={run} />
  }
  return (
    <ul className="space-y-3">
      {worstFirst(findings).map((finding) => (
        <li key={finding.id} className="space-y-3 rounded-2xl border bg-surface p-4 sm:p-5">
          <OneFinding finding={finding} run={run} fullName={fullName} />
        </li>
      ))}
    </ul>
  )
}

/** Why there is nothing. Only a complete review may say that it found nothing. */
function Nothing({ run }: { run: Run }) {
  if (run.status !== 'completed') {
    return (
      <Empty title="No findings">
        This review was not finished, so this says nothing about the code.
      </Empty>
    )
  }
  if (isPartial(run)) {
    return (
      <Empty title="Nothing found in the part that was reviewed">
        This says nothing about the rest: {count(run.files_left_out ?? 0, 'file')} not seen
        completely.
      </Empty>
    )
  }
  if (!run.files_reviewed) {
    return (
      <Empty title="No findings">
        No file was reviewed, so this says nothing about the code.
      </Empty>
    )
  }
  return (
    <Empty title="Nothing found">
      In {count(run.files_reviewed, 'file')}. A review can miss things: this is no proof that
      there are none.
    </Empty>
  )
}

function OneFinding({ finding, run, fullName }: { finding: Finding; run: Run; fullName: string }) {
  const severity: (typeof SEVERITIES)['low'] | undefined = SEVERITIES[finding.severity]
  const where = place(finding.path, finding.line, finding.end_line)
  const address = addressOf(finding, run, fullName)
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={severity?.tone ?? 'danger'}>{severity?.label ?? 'Unknown'}</Badge>
        <span className="text-sm text-muted">
          {CATEGORIES[finding.category] ?? 'Other'}, found by{' '}
          {SOURCES[finding.source] ?? 'an unknown tool'}
          {finding.rule !== null && ` (${visible(finding.rule)})`}
          {finding.source === 'model' && `, ${Math.round(finding.confidence * 100)}% sure`}
        </span>
      </div>
      <h3 className="font-medium wrap-anywhere">
        {finding.title === null ? 'The text was deleted' : visible(finding.title)}
      </h3>
      <p className="font-mono text-sm wrap-anywhere text-muted">
        {address === null ? (
          where
        ) : (
          <a href={address} rel="noreferrer" className="rounded text-peach-ink underline">
            {where}
          </a>
        )}
      </p>
      {finding.code_purged_at !== null && (
        <p className="text-sm text-muted">
          Text and code of a finding are kept for 30 days. These were deleted on{' '}
          {formatDateTime(finding.code_purged_at)}.
        </p>
      )}
      {finding.message !== null && (
        <p className="text-sm wrap-anywhere whitespace-pre-wrap">{visible(finding.message)}</p>
      )}
      {finding.snippet !== null && (
        <CodeBlock name={`Code at ${where}`} code={finding.snippet} />
      )}
      {finding.suggestion !== null && (
        <div className="space-y-1">
          <p className="text-sm font-medium">Suggestion</p>
          <CodeBlock name={`Suggestion for ${where}`} code={finding.suggestion} />
        </div>
      )}
    </>
  )
}

/** The lines at GitHub, in exactly the commit that was reviewed. */
function addressOf(finding: Finding, run: Run, fullName: string): string | null {
  const parts = finding.path.split('/')
  // The browser would walk up with "..", to an address that is something else.
  if (run.head_sha === null || parts.some((part) => /^\.{0,2}$/.test(part))) {
    return null
  }
  const file = gitHubUrl(fullName, 'blob', run.head_sha, ...parts)
  return `${file}#L${finding.line}-L${finding.end_line}`
}

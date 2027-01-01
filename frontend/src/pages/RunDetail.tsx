import { Link, useParams } from 'react-router'

import { ApiError } from '../api/client'
import {
  isOpen,
  useFindings,
  useRepository,
  useRun,
  useRunTests,
  useRunUsage,
  useToolCalls,
} from '../api/queries'
import type { Repository, Run } from '../api/types'
import { AgentTrace } from '../components/AgentTrace'
import { FindingList } from '../components/FindingList'
import { GeneratedTests } from '../components/GeneratedTests'
import { PageHeading } from '../components/PageHeading'
import { Part } from '../components/Part'
import { RerunButton } from '../components/RerunButton'
import { describeRun, isPartial } from '../components/runs'
import { ActionError, LoadError, Loading } from '../components/states'
import { Timeline } from '../components/Timeline'
import { Badge } from '../components/ui/badge'
import { UsageList } from '../components/UsageList'
import { count, gitHubUrl } from '../lib/format'
import { NotFound } from './NotFound'

const IS_ID = /^[1-9]\d{0,18}$/

export function RunDetail() {
  const { id = '', runId = '' } = useParams()
  return IS_ID.test(id) && IS_ID.test(runId) ? (
    <Detail key={`${id}/${runId}`} id={id} runId={runId} />
  ) : (
    <NotFound />
  )
}

function Detail({ id, runId }: { id: string; runId: string }) {
  const repository = useRepository(id)
  const run = useRun(id, runId)
  const errors = [repository.error, run.error]

  // Also when it was there a moment ago: then it is not for this reader any more.
  if (errors.some((error) => error instanceof ApiError && error.status === 404)) {
    return <NotFound />
  }
  const title = run.data ? `Pull request #${run.data.pull_request_number}` : 'Review'
  const loaded = repository.data && run.data
  return (
    <div className="space-y-8">
      <div>
        <Link to={`/repositories/${id}`} className="rounded text-sm text-peach-ink underline">
          {repository.data?.full_name ?? 'Back to the repository'}
        </Link>
        <PageHeading title={title}>{title}</PageHeading>
      </div>
      {loaded ? (
        <>
          <Outcome run={run.data!} repository={repository.data!} />
          {run.isError && <ActionError error={run.error} />}
          <Timeline run={run.data!} fullName={repository.data!.full_name} />
          <Parts id={id} run={run.data!} fullName={repository.data!.full_name} />
        </>
      ) : repository.isError || run.isError ? (
        <LoadError
          error={repository.error ?? run.error}
          onRetry={() => {
            for (const query of [repository, run]) {
              if (query.isError) {
                void query.refetch()
              }
            }
          }}
        />
      ) : (
        <Loading what="the review" />
      )}
    </div>
  )
}

function Outcome({ run, repository }: { run: Run; repository: Repository }) {
  const { label, tone, text } = describeRun(run)
  return (
    <div className="space-y-3">
      {/* Read out when it changes: the page asks again while the review is open. */}
      <div role="status" className="space-y-2">
        <Badge tone={tone}>{label}</Badge>
        <p>{text}</p>
      </div>
      {isPartial(run) && (
        <div className="rounded-lg border bg-medium-soft p-3 text-sm text-medium">
          <p className="font-medium">Not everything was reviewed</p>
          <p>
            {count(run.files_left_out ?? 0, 'file')} not seen, or not completely. There can be
            problems that are not listed here.
          </p>
        </div>
      )}
      <p className="text-sm text-muted">
        {run.files_reviewed !== null && `${count(run.files_reviewed, 'file')} reviewed. `}
        <a
          href={gitHubUrl(repository.full_name, 'pull', run.pull_request_number)}
          rel="noreferrer"
          className="rounded text-peach-ink underline"
        >
          open at GitHub
        </a>
      </p>
      <RerunButton repository={repository} run={run} />
    </div>
  )
}

function Parts({ id, run, fullName }: { id: string; run: Run; fullName: string }) {
  if (isOpen(run)) {
    return (
      <p className="text-sm text-muted">
        Findings, steps and costs appear here when the review has ended. While this page is
        visible it looks for that from time to time.
      </p>
    )
  }
  // Never begun: nothing was read, asked or paid for.
  return run.started_at === null ? null : <Results id={id} run={run} fullName={fullName} />
}

function Results({ id, run, fullName }: { id: string; run: Run; fullName: string }) {
  const runId = String(run.id)
  const findings = useFindings(id, runId)
  const trace = useToolCalls(id, runId)
  const tests = useRunTests(id, runId)
  const usage = useRunUsage(id, runId)
  return (
    <>
      <Part title="Findings" id="findings-title" query={findings}>
        {(data) => <FindingList run={run} fullName={fullName} findings={data.findings} />}
      </Part>
      <Part title="What the AI looked at" id="trace-title" query={trace}>
        {(data) => <AgentTrace calls={data.tool_calls} />}
      </Part>
      <Part title="Generated tests" id="tests-title" query={tests}>
        {(data) => <GeneratedTests run={run} {...data} />}
      </Part>
      <Part title="Usage" id="usage-title" query={usage}>
        {(data) => <UsageList usage={data} />}
      </Part>
    </>
  )
}

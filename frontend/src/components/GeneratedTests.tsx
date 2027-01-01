import type { GeneratedTest, Run, RunTests, TestAttempt } from '../api/types'
import { formatDateTime, formatDuration, place, visible } from '../lib/format'
import { CodeBlock } from './CodeBlock'
import { NO_TEST_WORDS, OUTCOME_WORDS, REASON_WORDS } from './generated-tests'
import { Empty } from './states'
import { Badge, type Tone } from './ui/badge'

export function GeneratedTests({ run, tests, writing_enabled }: RunTests & { run: Run }) {
  if (tests.length === 0) {
    return <Empty title="No tests were written">{whyNone(run, writing_enabled)}</Empty>
  }
  return (
    <>
      <p className="rounded-lg border bg-subtle p-3 text-sm">
        <strong>These are suggestions. Nothing was committed.</strong> The AI wrote them.
        Read a test before you copy it into your repository.
      </p>
      <ul className="space-y-3">
        {tests.map((test) => (
          <Test key={test.id} test={test} />
        ))}
      </ul>
    </>
  )
}

/** Only what is known. Which switch was on at the time of the review is not. */
function whyNone(run: Run, isEnabled: boolean): string {
  if (run.status !== 'completed') {
    return 'Tests are only written after a review that was finished.'
  }
  return isEnabled
    ? 'There was no changed function to write one for, or the AI could not be used for it.'
    : 'Writing tests is switched off in CodeSage at the moment.'
}

function Test({ test }: { test: GeneratedTest }) {
  const name = visible(test.name)
  const { label, tone } = state(test)
  return (
    <li className="space-y-3 rounded-2xl border bg-surface p-4 sm:p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-mono font-medium wrap-anywhere">{name}</h3>
        <Badge tone={tone}>{label}</Badge>
      </div>
      <p className="font-mono text-sm wrap-anywhere text-muted">
        {place(test.path, test.line, null)}
      </p>
      {test.status === 'not_generated' && (
        <p className="text-sm">
          {(test.reason && NO_TEST_WORDS[test.reason]) ?? 'There is no test.'}
        </p>
      )}
      {test.code !== null && <CodeBlock name={`Test for ${name}`} code={test.code} />}
      {test.code_purged_at !== null && (
        <p className="text-sm text-muted">
          The code of a test is kept for 30 days. This one was deleted on{' '}
          {formatDateTime(test.code_purged_at)}.
        </p>
      )}
      {test.attempts.length > 0 ? (
        <ol aria-label={`Runs of the test for ${name}`} className="space-y-3">
          {test.attempts.map((one) => (
            <Attempt key={one.attempt} attempt={one} name={name} />
          ))}
        </ol>
      ) : (
        test.status === 'generated' && (
          <p className="text-sm text-muted">
            CodeSage did not run it. Tests are only run for private repositories that an
            administrator of CodeSage has approved.
          </p>
        )
      )}
    </li>
  )
}

/** The last attempt decides. */
function state(test: GeneratedTest): { label: string; tone: Tone } {
  const last = test.attempts.at(-1)
  if (last !== undefined) {
    return wordsOf(last)
  }
  return test.status === 'generated'
    ? { label: 'Not run', tone: 'neutral' }
    : { label: 'No test', tone: 'neutral' }
}

/** Whatever comes: an outcome that is added later must not break the page. */
function wordsOf(attempt: TestAttempt): (typeof OUTCOME_WORDS)[keyof typeof OUTCOME_WORDS] {
  const words: (typeof OUTCOME_WORDS)['kept'] | undefined = OUTCOME_WORDS[attempt.outcome]
  return (
    words ?? {
      label: 'Unknown',
      tone: 'neutral',
      text: 'This page does not know this result.',
    }
  )
}

function Attempt({ attempt, name }: { attempt: TestAttempt; name: string }) {
  const which = attempt.attempt === 1 ? 'First run' : 'After the repair'
  const reason = attempt.reason && REASON_WORDS[attempt.reason]
  return (
    <li className="space-y-2 border-t pt-3">
      <p className="text-sm">
        <span className="font-medium">{which}:</span> {wordsOf(attempt).text}
        {reason && ` ${reason}`}
      </p>
      <p className="text-sm text-muted">
        {formatDateTime(attempt.finished_at ?? attempt.created_at)}
        {attempt.duration_ms !== null && `, ${formatDuration(attempt.duration_ms)}`}
        {attempt.install_ms !== null &&
          `, and ${formatDuration(attempt.install_ms)} for the packages`}
      </p>
      {attempt.code !== null && (
        <CodeBlock name={`Repaired test for ${name}`} code={attempt.code} />
      )}
      {attempt.output !== null && (
        <>
          <p className="text-sm font-medium">What pytest said</p>
          <CodeBlock name={`${which} of ${name}: what pytest said`} code={attempt.output} />
        </>
      )}
      {attempt.purged_at !== null && (
        <p className="text-sm text-muted">
          What pytest said was deleted on {formatDateTime(attempt.purged_at)}.
        </p>
      )}
    </li>
  )
}

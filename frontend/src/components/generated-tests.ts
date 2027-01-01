import type { NoTestReason, SandboxOutcome, SandboxReason } from '../api/types'
import type { Tone } from './ui/badge'

// The words of backend/src/app/models/{generated_test,sandbox_execution}.py. A test
// compares them with those files.

export const NO_TEST_WORDS: Record<NoTestReason, string> = {
  no_room: 'The limit of this review was used up, or the function is too long.',
  no_answer: 'The AI gave no answer.',
  not_asked: 'The AI was not asked: an earlier question had already failed.',
  simulated: 'This was a simulation. No AI was asked.',
  unusable: 'The answer of the AI could not be used.',
  declined: 'The AI said that it cannot write a useful test for this function.',
  rejected: 'The AI wrote a test that did not pass the safety check, so it was thrown away.',
}

export const OUTCOME_WORDS: Record<
  SandboxOutcome,
  { label: string; tone: Tone; text: string }
> = {
  started: { label: 'Running', tone: 'peach', text: 'The test is being run.' },
  interrupted: {
    label: 'Result not known',
    tone: 'warning',
    text: 'The run was stopped before it had a result. It is not tried again.',
  },
  repaired: {
    label: 'Failed, then repaired',
    tone: 'neutral',
    text: 'The test failed, and the AI changed it once.',
  },
  kept: {
    label: 'Passed',
    tone: 'peach',
    text: 'The test passed in the sandbox. That does not prove that it checks the right thing.',
  },
  regression_candidate: {
    label: 'May have found a bug',
    tone: 'warning',
    text: 'The test failed. The changed code can be wrong, or the test. Look at both.',
  },
  discarded: {
    label: 'Not usable',
    tone: 'neutral',
    text: 'The test gave no useful result.',
  },
}

export const REASON_WORDS: Record<SandboxReason, string> = {
  passed: 'Everything in it passed.',
  expectation_not_met: 'The code gave another result than the test expects.',
  code_crashed: 'The code under test ended with an error.',
  test_broken: 'The test itself does not work.',
  missing_in_sandbox:
    'It needs a file, a package or a network that is not there in the sandbox.',
  timed_out: 'It took too long.',
  out_of_memory: 'It needed too much memory.',
  odd_report: 'The report about it could not be trusted.',
  packages_failed: 'The packages of the repository could not be fetched.',
  not_runnable: 'The file of this function cannot be put into the sandbox.',
  not_repaired: 'It failed, and the AI gave no better version.',
  not_allowed:
    'It was not allowed any more: the consent, the approval or a switch had changed.',
  engine_failed: 'The sandbox did not work.',
  no_source: 'GitHub did not give CodeSage the files of the repository.',
}

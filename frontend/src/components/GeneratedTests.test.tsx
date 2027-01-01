import { render, screen } from '@testing-library/react'
import { expect, test } from 'vitest'

import testModel from '../../../backend/src/app/models/generated_test.py?raw'
import sandboxModel from '../../../backend/src/app/models/sandbox_execution.py?raw'
import type {
  GeneratedTest,
  NoTestReason,
  Run,
  SandboxOutcome,
  SandboxReason,
} from '../api/types'
import { attempt, generatedTest, run } from '../test/api'
import { NO_TEST_WORDS, OUTCOME_WORDS, REASON_WORDS } from './generated-tests'
import { GeneratedTests } from './GeneratedTests'

function show(tests: GeneratedTest[], isEnabled = true, changes: Partial<Run> = {}) {
  return render(
    <GeneratedTests tests={tests} writing_enabled={isEnabled} run={run(changes)} />,
  )
}

test.each([
  ['NoTestReason', testModel, NO_TEST_WORDS],
  ['SandboxOutcome', sandboxModel, OUTCOME_WORDS],
  ['SandboxReason', sandboxModel, REASON_WORDS],
])('there are words for every %s the backend knows', (name, model, words) => {
  const body = model.split(`class ${name}(StrEnum):`)[1]!.split(/\n\S/)[0]!
  const values = [...body.matchAll(/^ {4}[A-Z_]+ = "([a-z_]+)"$/gm)].map((one) => one[1]!)
  expect(values.length).toBeGreaterThan(1)
  expect(Object.keys(words).sort()).toEqual(values.sort())
})

test('a test is shown as text, as a suggestion, and not as one that passed', () => {
  show([generatedTest()])
  expect(screen.getByRole('region', { name: 'Test for Shop.total' }).textContent).toBe(
    generatedTest().code,
  )
  expect(document.querySelector('b')).toBeNull()
  expect(screen.getByText('Not run')).toBeTruthy()
  expect(screen.getByText(/Nothing was committed/)).toBeTruthy()
  expect(screen.getByText(/CodeSage did not run it/)).toBeTruthy()
  expect(screen.queryByRole('list', { name: /^Runs of/ })).toBeNull()
})

test.each(Object.keys(NO_TEST_WORDS) as NoTestReason[])('the reason %s is explained', (reason) => {
  show([generatedTest({ status: 'not_generated', reason, code: null })])
  expect(screen.getByText(NO_TEST_WORDS[reason])).toBeTruthy()
  expect(screen.getByText('No test')).toBeTruthy()
  expect(screen.queryByText(/did not run it/)).toBeNull()
})

test.each(Object.keys(OUTCOME_WORDS) as SandboxOutcome[])('the outcome %s is explained', (outcome) => {
  show([generatedTest({ attempts: [attempt({ outcome, reason: null })] })])
  expect(screen.getByText(OUTCOME_WORDS[outcome].label)).toBeTruthy()
  expect(screen.getByRole('list', { name: /^Runs of/ }).textContent).toContain(
    OUTCOME_WORDS[outcome].text,
  )
})

test.each(Object.keys(REASON_WORDS) as SandboxReason[])('the result %s is explained', (reason) => {
  show([generatedTest({ attempts: [attempt({ outcome: 'discarded', reason })] })])
  expect(screen.getByRole('list', { name: /^Runs of/ }).textContent).toContain(
    REASON_WORDS[reason],
  )
})

test('the last run decides, and both are told with what pytest said', () => {
  show([
    generatedTest({
      attempts: [
        attempt({
          outcome: 'repaired',
          reason: 'test_broken',
          output: 'E <i>NameError</i>',
          install_ms: 3000,
        }),
        attempt({
          attempt: 2,
          outcome: 'regression_candidate',
          reason: 'expectation_not_met',
          output: 'E assert 1 == 2',
          code: 'def test_total(): ...',
        }),
      ],
    }),
  ])
  expect(screen.getByText('May have found a bug')).toBeTruthy()
  expect(screen.queryByText('Failed, then repaired')).toBeNull()
  const text = (name: string) => screen.getByRole('region', { name }).textContent
  expect(text('First run of Shop.total: what pytest said')).toBe('E <i>NameError</i>')
  expect(text('After the repair of Shop.total: what pytest said')).toBe('E assert 1 == 2')
  expect(text('Repaired test for Shop.total')).toBe('def test_total(): ...')
  expect(document.querySelector('i')).toBeNull()
  expect(screen.getByText(/1 s, and 3 s for the packages/)).toBeTruthy()
})

test('a word that is not known yet does not break the page', () => {
  const later = 'later' as never
  show([
    generatedTest({ attempts: [attempt({ outcome: later, reason: later })] }),
    generatedTest({ id: 2, status: 'not_generated', reason: later, code: null }),
  ])
  expect(screen.getByText('Unknown')).toBeTruthy()
  expect(screen.getByText('There is no test.')).toBeTruthy()
})

test('deleted code says so', () => {
  const at = '2027-02-01T00:00:00Z'
  show([generatedTest({ code: null, code_purged_at: at, attempts: [attempt({ purged_at: at })] })])
  expect(screen.getByText(/is kept for 30 days/)).toBeTruthy()
  expect(screen.getByText(/What pytest said was deleted/)).toBeTruthy()
})

test.each([
  [true, {}, /no changed function/],
  [false, {}, /switched off in CodeSage at the moment/],
  [true, { status: 'failed' }, /only written after a review that was finished/],
] as const)('without tests it says why (%s, %j)', (isEnabled, changes, text) => {
  show([], isEnabled, changes)
  expect(screen.getByText('No tests were written')).toBeTruthy()
  expect(screen.getByText(text)).toBeTruthy()
  expect(screen.queryByText(/Nothing was committed/)).toBeNull()
})

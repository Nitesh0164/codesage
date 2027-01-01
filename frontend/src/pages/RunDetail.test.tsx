import { act, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'

import findingModel from '../../../backend/src/app/review/findings.py?raw'
import toolModel from '../../../backend/src/app/models/tool_call.py?raw'
import usageModel from '../../../backend/src/app/models/usage_ledger.py?raw'
import type { RunEnd } from '../api/types'
import { CATEGORIES, SEVERITIES, SOURCES } from '../components/findings'
import { END_WORDS } from '../components/runs'
import { CALL_OUTCOMES, CALL_TASKS, TOOL_OUTCOMES, TOOLS } from '../components/trace'
import {
  attempt,
  CSRF,
  fails,
  fakeApi,
  finding,
  generatedTest,
  me,
  modelCall,
  ok,
  renderApp,
  repository,
  run,
  toolCall,
} from '../test/api'

const REPO = 'GET /api/v1/repos/7'
const RUN = 'GET /api/v1/repos/7/runs/5'
const FINDINGS = `${RUN}/findings`
const TRACE = `${RUN}/tool-calls`
const TESTS = `${RUN}/tests`
const USAGE = `${RUN}/usage`
const RERUN = 'POST /api/v1/repos/7/runs/5/rerun'

const DONE = run({
  id: 5,
  started_at: '2027-01-01T10:01:00Z',
  finished_at: '2027-01-01T10:03:05Z',
  head_sha: 'a'.repeat(40),
  base_sha: 'b'.repeat(40),
  files_reviewed: 2,
  files_left_out: 0,
})

type Routes = Parameters<typeof fakeApi>[0]

function open(changes: Partial<typeof DONE> = {}, routes: Routes = {}) {
  const api = fakeApi({
    'GET /api/v1/me': ok(me()),
    [REPO]: ok(repository()),
    [RUN]: ok({ ...DONE, ...changes }),
    [FINDINGS]: ok({ findings: [] }),
    [TRACE]: ok({ tool_calls: [] }),
    [TESTS]: ok({ tests: [], writing_enabled: true }),
    [USAGE]: ok({ calls: [], total_usd: '0', total_is_final: true }),
    ...routes,
  })
  renderApp('/repositories/7/runs/5')
  return api
}

function part(name: string) {
  return screen.findByRole('region', { name })
}

/** The values of a StrEnum in the source of the backend. */
function valuesOf(source: string, name: string): string[] {
  const body = source.split(`class ${name}(StrEnum):`)[1]!.split(/\n\S/)[0]!
  return [...body.matchAll(/^ {4}[A-Z_]+ = "([a-z_]+)"$/gm)].map((found) => found[1]!).sort()
}

test.each([
  ['Severity', findingModel, SEVERITIES],
  ['Category', findingModel, CATEGORIES],
  ['Source', findingModel, SOURCES],
  ['ToolName', toolModel, TOOLS],
  ['ToolOutcome', toolModel, TOOL_OUTCOMES],
  ['LlmTask', usageModel, CALL_TASKS],
  ['LlmOutcome', usageModel, CALL_OUTCOMES],
])('there are words for every %s the backend knows', (name, source, words) => {
  expect(valuesOf(source, name).length).toBeGreaterThan(1)
  expect(Object.keys(words).sort()).toEqual(valuesOf(source, name))
})

// --- How it went --------------------------------------------------------------------

test('a finished review says what it is about and when', async () => {
  open()
  expect(await screen.findByRole('heading', { level: 1, name: 'Pull request #12' })).toBeTruthy()
  expect(screen.getByText('Reviewed')).toBeTruthy()
  expect(screen.getByRole('link', { name: 'octo/shop' }).getAttribute('href')).toBe(
    '/repositories/7',
  )
  const timeline = await part('Timeline')
  expect(within(timeline).getAllByRole('listitem')).toHaveLength(3)
  expect(timeline.textContent).toContain('after 2 min 5 s')
  expect(
    within(timeline).getByRole('link', { name: 'aaaaaaa' }).getAttribute('href'),
  ).toBe(`https://github.com/octo/shop/commit/${'a'.repeat(40)}`)
  expect(document.title).toBe('Pull request #12 - CodeSage')
})

test.each(Object.keys(END_WORDS) as RunEnd[])('the reason %s is explained', async (end_reason) => {
  open({ status: 'not_reviewed', end_reason, started_at: null })
  expect(await screen.findByText(END_WORDS[end_reason])).toBeTruthy()
})

test('a review that was never begun has no results, and nobody asks for them', async () => {
  const api = open({ status: 'skipped_no_consent', started_at: null, finished_at: null })
  expect(await screen.findByText('Skipped')).toBeTruthy()
  expect(within(await part('Timeline')).getAllByRole('listitem')).toHaveLength(1)
  expect(screen.queryByRole('region', { name: 'Findings' })).toBeNull()
  expect(api.asked.filter(({ route }) => route.startsWith(`${RUN}/`))).toEqual([])
})

test('files that were left out are never a clean result', async () => {
  open({ files_reviewed: 3, files_left_out: 1 })
  expect(await screen.findByText('Reviewed in part')).toBeTruthy()
  expect(screen.queryByText('Reviewed')).toBeNull()
  expect(screen.getByText('Not everything was reviewed')).toBeTruthy()
  expect(screen.getByText(/1 file not seen, or not completely/)).toBeTruthy()
  expect(await screen.findByText('Nothing found in the part that was reviewed')).toBeTruthy()
  expect(screen.queryByText('Nothing found')).toBeNull()
})

test.each([
  [{}, 'Nothing found'],
  [{ files_reviewed: 0 }, 'No findings'],
  [{ files_reviewed: null, files_left_out: null }, 'No findings'],
  [{ status: 'failed', end_reason: 'timed_out' }, 'No findings'],
] as const)('no findings with %j is called "%s"', async (changes, title) => {
  open(changes)
  const findings = await part('Findings')
  expect(await within(findings).findByRole('heading', { name: title })).toBeTruthy()
})

// --- Findings -----------------------------------------------------------------------

test('a finding shows what, where and what to do', async () => {
  open({}, { [FINDINGS]: ok({ findings: [finding()] }) })
  const findings = await part('Findings')
  expect(await within(findings).findByRole('heading', { name: 'A wrong sign' })).toBeTruthy()
  expect(within(findings).getByText('High').className).toContain('text-high')
  expect(findings.textContent).toContain('Bug, found by AI, 75% sure')
  expect(within(findings).getByRole('link', { name: 'src/app.py:3-4' }).getAttribute('href')).toBe(
    `https://github.com/octo/shop/blob/${'a'.repeat(40)}/src/app.py#L3-L4`,
  )
  const code = within(findings).getByRole('region', { name: 'Code at src/app.py:3-4' })
  expect(code.textContent).toBe('total = a + b')
  // It can be scrolled without a mouse.
  expect(code.tabIndex).toBe(0)
  expect(
    within(findings).getByRole('region', { name: 'Suggestion for src/app.py:3-4' }).textContent,
  ).toBe('total = a - b')
})

test('the worst comes first, and what is not known before all', async () => {
  const severities = ['low', 'critical', 'medium', 'high', 'later'] as never[]
  open(
    {},
    {
      [FINDINGS]: ok({
        findings: severities.map((severity, id) => finding({ id, severity, title: severity })),
      }),
    },
  )
  const findings = await part('Findings')
  await within(findings).findByRole('heading', { name: 'low' })
  expect(
    within(findings).getAllByRole('heading', { level: 3 }).map((one) => one.textContent),
  ).toEqual(['later', 'critical', 'high', 'medium', 'low'])
})

test('a finding whose text was deleted says so', async () => {
  const gone = { title: null, message: null, suggestion: null, snippet: null }
  open(
    {},
    { [FINDINGS]: ok({ findings: [finding({ ...gone, code_purged_at: '2027-02-01T00:00:00Z' })] }) },
  )
  expect(await screen.findByRole('heading', { name: 'The text was deleted' })).toBeTruthy()
  expect(screen.getByText(/are kept for 30 days/)).toBeTruthy()
  expect(screen.queryByText('Suggestion')).toBeNull()
  expect(screen.getByRole('link', { name: 'src/app.py:3-4' })).toBeTruthy()
})

test('what comes from a repository stays text', async () => {
  const evil = '<img src=x onerror="alert(1)"><script>alert(1)</script>'
  const path = 'a/../../../evil/repo/x.py'
  open(
    {},
    {
      [FINDINGS]: ok({
        findings: [
          finding({ path, title: evil, message: evil, snippet: evil, suggestion: evil, rule: evil }),
          finding({ id: 2, path: 'a b/#?.py', snippet: `x${String.fromCodePoint(0x202e)}y` }),
        ],
      }),
      [TRACE]: ok({ tool_calls: [toolCall({ path: evil })] }),
    },
  )
  expect(await screen.findByRole('heading', { name: evil })).toBeTruthy()
  await screen.findByText('Read a part of a file')
  expect(document.querySelector('img, script, [onerror]')).toBeNull()
  // A path that walks out of the repository is no link.
  expect(screen.queryByRole('link', { name: `${path}:3-4` })).toBeNull()
  expect(screen.getByRole('link', { name: 'a b/#?.py:3-4' }).getAttribute('href')).toBe(
    `https://github.com/octo/shop/blob/${'a'.repeat(40)}/a%20b/%23%3F.py#L3-L4`,
  )
  expect(screen.getByText('x[U+202E]y')).toBeTruthy()
})

// --- Trace and usage ----------------------------------------------------------------

test('the trace tells where the model looked and how that went', async () => {
  open(
    {},
    {
      [TRACE]: ok({
        tool_calls: [
          toolCall(),
          toolCall({ id: 2, step: 2, outcome: 'refused', line_start: null, line_end: null }),
          toolCall({ id: 3, step: 3, tool: 'later' as never, outcome: 'later' as never, path: null }),
        ],
      }),
    },
  )
  const trace = await part('What the AI looked at')
  const [first, second, third] = await within(trace).findAllByRole('listitem')
  expect(first!.textContent).toBe('Step 1Read a part of a fileDone12 mssrc/app.py:1-60')
  expect(second!.textContent).toContain('Refused')
  expect(second!.textContent).toMatch(/src\/app\.py$/)
  expect(third!.textContent).toContain('Unknown')
})

test('exact costs are told as they are', async () => {
  open(
    {},
    {
      [USAGE]: ok({
        calls: [
          modelCall({ cached_input_tokens: 2000 }),
          modelCall({
            simulated: true,
            cost_usd: '0',
            input_tokens: null,
            output_tokens: null,
            cached_input_tokens: null,
          }),
        ],
        total_usd: '0.00123000',
        total_is_final: true,
      }),
    },
  )
  const usage = await part('Usage')
  const [real, simulated] = await within(usage).findAllByRole('listitem')
  expect(usage.textContent).toContain('Total: $0.00123')
  expect(usage.textContent).not.toMatch(/at most|still open|so far/)
  expect(real!.textContent).toContain('12,000 tokens in (2,000 cached), 800 out')
  expect(simulated!.textContent).toContain('no cost')
  expect(simulated!.textContent).not.toContain('tokens')
})

test('a cost nobody knows is "at most", and an open one is open', async () => {
  const unknown = { input_tokens: null, output_tokens: null, cost_is_exact: false }
  open(
    {},
    {
      [USAGE]: ok({
        calls: [
          modelCall({ ...unknown, outcome: 'timeout', cost_usd: '0.00400000' }),
          modelCall({ ...unknown, outcome: null, cost_usd: null }),
          modelCall({ ...unknown, outcome: null, task: null, cost_usd: '0.00400000' }),
        ],
        total_usd: '0.00800000',
        total_is_final: false,
      }),
    },
  )
  const usage = await part('Usage')
  const [timeout, under, lost] = await within(usage).findAllByRole('listitem')
  expect(usage.textContent).toContain('Total: at most $0.008 so far')
  expect(usage.textContent).toContain('A call is still open')
  expect(timeout!.textContent).toContain('at most $0.004')
  expect(timeout!.textContent).toContain('tokens not known')
  expect(under!.textContent).toContain('still open')
  expect(lost!.textContent).toContain('nobody knows how it ended')
})

// --- Generated tests ----------------------------------------------------------------

test('the tests of the run are on its page, as suggestions', async () => {
  open({}, { [TESTS]: ok({ tests: [generatedTest()], writing_enabled: true }) })
  const tests = await part('Generated tests')
  expect(await within(tests).findByRole('heading', { name: 'Shop.total' })).toBeTruthy()
  expect(tests.textContent).toContain('These are suggestions. Nothing was committed.')
})

// --- Review again -------------------------------------------------------------------

const again = () => screen.queryByRole('button', { name: 'Review again' })

async function confirmRerun() {
  fireEvent.click(await screen.findByRole('button', { name: 'Review again' }))
  const dialog = await screen.findByRole('dialog')
  expect(dialog.textContent).toContain('uses one review of the daily and monthly quota')
  fireEvent.click(within(dialog).getByRole('button', { name: 'Start the review' }))
  return dialog
}

test.each([
  ['write', { status: 'failed' }, true],
  ['maintain', { files_left_out: 1 }, true],
  ['admin', { status: 'failed' }, true],
  ['read', { status: 'failed' }, false],
  ['triage', { status: 'failed' }, false],
  ['admin', {}, false],
  ['admin', { status: 'running', files_left_out: 1 }, false],
  ['admin', { status: 'not_reviewed' }, false],
] as const)('with %s and %j it can be repeated: %s', async (permission, changes, expected) => {
  open(changes, { [REPO]: ok(repository({ permission })) })
  await screen.findByRole('heading', { level: 1, name: 'Pull request #12' })
  expect(again() !== null).toBe(expected)
})

test('nothing is asked before the answer in the dialog, and then once', async () => {
  const api = open(
    { status: 'failed' },
    {
      [RERUN]: ok({ run_id: 9 }),
      'GET /api/v1/repos/7/runs/9': ok(run({ id: 9, status: 'queued', pull_request_number: 12 })),
    },
  )
  fireEvent.click(await screen.findByRole('button', { name: 'Review again' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
  expect(api.of(RERUN)).toHaveLength(0)
  await confirmRerun()
  // The page of the new run.
  expect(await screen.findByText('Waiting')).toBeTruthy()
  expect(screen.queryByRole('dialog')).toBeNull()
  const [sent] = api.of(RERUN)
  expect(api.of(RERUN)).toHaveLength(1)
  expect(new Headers(sent!.init.headers).get('X-CSRF-Token')).toBe(CSRF)
  expect(sent!.init.body).toBeUndefined()
})

test.each([
  [409, 'run_not_repeatable', /a newer change has arrived/],
  [409, 'consent_required', /no consent for this repository/],
  [409, 'reviews_off', /switched off for this repository/],
  [409, 'quota_used_up', /no review left .* Nothing was started/],
  [409, 'conflict', /Wait a moment and try again/],
  [404, 'not_found', /You need write permission/],
  [429, 'rate_limited', /too many requests/],
])('the refusal %i %s is explained in the dialog', async (status, code, text) => {
  const api = open({ status: 'failed' }, { [RERUN]: fails(status, code) })
  const dialog = await confirmRerun()
  expect((await within(dialog).findByRole('alert')).textContent).toMatch(text)
  expect(dialog.textContent).not.toContain('message of')
  expect(dialog.textContent).not.toContain('It is not known')
  expect(api.of(RERUN)).toHaveLength(1)
})

test('without an answer it says that it is not known, and a second try is safe', async () => {
  open({ status: 'failed' }, { [RERUN]: fails(503, 'unavailable') })
  const dialog = await confirmRerun()
  await within(dialog).findByRole('alert')
  expect(dialog.textContent).toContain('never repeated twice')
})

// --- Loading, errors, 404 -----------------------------------------------------------

test.each([REPO, RUN])('without %s there is nothing here', async (route) => {
  open({}, { [route]: fails(404, 'not_found') })
  expect(await screen.findByRole('heading', { name: 'There is nothing here' })).toBeTruthy()
})

test.each(['0', 'x', '5%2Ffindings', '1'.repeat(20)])('"%s" is no run', async (value) => {
  const api = fakeApi({ 'GET /api/v1/me': ok(me()) })
  renderApp(`/repositories/7/runs/${value}`)
  expect(await screen.findByRole('heading', { name: 'There is nothing here' })).toBeTruthy()
  expect(api.asked).toHaveLength(1)
})

test('a run that could not be loaded can be tried again', async () => {
  open({}, { [RUN]: [fails(409, 'conflict', 'Busy.'), ok(DONE)] })
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByText('Reviewed')).toBeTruthy()
})

test('one part that fails does not take the others with it', async () => {
  open(
    {},
    {
      [FINDINGS]: [fails(409, 'conflict', 'Busy.'), ok({ findings: [finding()] })],
      [TRACE]: ok({ tool_calls: [toolCall()] }),
    },
  )
  const findings = await part('Findings')
  expect((await within(findings).findByRole('alert')).textContent).toContain('Busy.')
  // Not loaded is not the same as none.
  expect(within(findings).queryByText('Nothing found')).toBeNull()
  expect(await screen.findByText('Read a part of a file')).toBeTruthy()
  fireEvent.click(within(findings).getByRole('button', { name: 'Try again' }))
  expect(await within(findings).findByRole('heading', { name: 'A wrong sign' })).toBeTruthy()
})

// --- While it is open ---------------------------------------------------------------

function seen(state: 'visible' | 'hidden') {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state)
  act(() => void window.dispatchEvent(new Event('visibilitychange')))
}

const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

/** First who is signed in, then the page. */
async function loaded() {
  await wait(20)
  await wait(20)
}

afterEach(() => vi.restoreAllMocks())

test('an open review is asked about slowly, and no more when it has ended', async () => {
  vi.useFakeTimers()
  const running = { ...DONE, status: 'running' as const, finished_at: null }
  const api = open({}, { [RUN]: [ok(running), ok(running), ok(DONE)] })
  await loaded()
  expect(screen.getByText('In progress')).toBeTruthy()
  expect(screen.getByText('not yet')).toBeTruthy()
  // What is there so far is not complete, so it is not shown.
  expect(api.of(FINDINGS)).toHaveLength(0)
  await wait(14_000)
  expect(api.of(RUN)).toHaveLength(1)
  await wait(1_100)
  expect(api.of(RUN)).toHaveLength(2)
  await wait(15_100)
  expect(screen.getByText('Reviewed')).toBeTruthy()
  expect(api.of(RUN)).toHaveLength(3)
  expect(api.of(FINDINGS)).toHaveLength(1)
  await wait(120_000)
  expect(api.of(RUN)).toHaveLength(3)
})

test('a test that is still running is asked about until it has a result', async () => {
  vi.useFakeTimers()
  const tests = (outcome: 'started' | 'kept') =>
    ok({
      tests: [
        generatedTest({
          attempts: [
            attempt(
              outcome === 'started' ? { outcome, reason: null, finished_at: null } : { outcome },
            ),
          ],
        }),
      ],
      writing_enabled: true,
    })
  const api = open({}, { [TESTS]: [tests('started'), tests('kept')] })
  await loaded()
  await wait(20)
  expect(screen.getByText('Running')).toBeTruthy()
  await wait(15_100)
  expect(screen.getByText('Passed')).toBeTruthy()
  await wait(120_000)
  expect(api.of(TESTS)).toHaveLength(2)
})

test('nobody is asked while the tab is hidden', async () => {
  vi.useFakeTimers()
  const api = open({ status: 'queued', started_at: null, finished_at: null })
  await loaded()
  expect(screen.getByText('Waiting')).toBeTruthy()
  seen('hidden')
  await wait(120_000)
  expect(api.of(RUN)).toHaveLength(1)
  seen('visible')
  await wait(15_100)
  expect(api.of(RUN).length).toBeGreaterThan(1)
})

test('after an error it does not go on by itself', async () => {
  vi.useFakeTimers()
  const api = open({}, {
    [RUN]: [ok({ ...DONE, status: 'running', finished_at: null }), fails(409, 'conflict', 'Busy.')],
  })
  await loaded()
  await wait(15_100)
  expect(screen.getByRole('alert').textContent).toContain('Busy.')
  expect(screen.getByText('In progress')).toBeTruthy()
  await wait(120_000)
  expect(api.of(RUN)).toHaveLength(2)
})

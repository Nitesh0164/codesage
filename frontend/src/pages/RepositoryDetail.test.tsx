import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { expect, test } from 'vitest'

import {
  CSRF,
  consent,
  consentText,
  fails,
  fakeApi,
  me,
  ok,
  page,
  renderApp,
  repository,
  run,
  runPage,
} from '../test/api'

const ME = 'GET /api/v1/me'
const REPO = 'GET /api/v1/repos/7'
const CONSENT = 'GET /api/v1/repos/7/consent'
const RUNS = 'GET /api/v1/repos/7/runs'
const TEXT = 'GET /api/v1/consent-text'
const GIVE = 'POST /api/v1/repos/7/consent'
const WITHDRAW = 'DELETE /api/v1/repos/7/consent'
const SWITCH = 'PUT /api/v1/repos/7/reviews'

const GIVEN = {
  active: true,
  granted_at: '2027-01-01T10:00:00Z',
  granted_by_you: true,
}

type Routes = Parameters<typeof fakeApi>[0]

function open(state: Parameters<typeof consent>[0], routes: Routes = {}) {
  const api = fakeApi({
    [ME]: ok(me()),
    [REPO]: ok(repository()),
    [CONSENT]: ok(consent(state)),
    [TEXT]: ok(consentText()),
    [RUNS]: ok(runPage({ runs: [] })),
    'GET /api/v1/repos': ok(page()),
    ...routes,
  })
  renderApp('/repositories/7')
  return api
}

function button(name: string | RegExp) {
  return screen.findByRole<HTMLButtonElement>('button', { name })
}

async function openText() {
  fireEvent.click(await button('Read the consent text'))
  return screen.findByRole<HTMLInputElement>('checkbox')
}

// --- The page -----------------------------------------------------------------------

test('a repository shows what it is and whether it is reviewed', async () => {
  open({})
  expect(await screen.findByRole('heading', { level: 1, name: 'octo/shop' })).toBeTruthy()
  expect(await screen.findByText(/no consent for the current text \(v1\)/)).toBeTruthy()
  expect(screen.getByText('Off')).toBeTruthy()
  expect(screen.getByRole('link', { name: 'open at GitHub' }).getAttribute('href')).toBe(
    'https://github.com/octo/shop',
  )
  expect(await screen.findByText('No pull requests yet')).toBeTruthy()
})

test('the pull requests are shown, older ones on request', async () => {
  const api = open(
    {},
    {
      [RUNS]: ok(runPage({ runs: [run({ id: 9, pull_request_number: 12 })], next_before: 9 })),
      [`${RUNS}?before=9`]: [
        fails(409, 'conflict', 'Busy.'),
        ok(runPage({ runs: [run({ id: 3, pull_request_number: 11, status: 'queued' })] })),
      ],
    },
  )
  expect(await screen.findByRole('link', { name: 'Pull request #12' })).toBeTruthy()
  fireEvent.click(await button('Show older'))
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  // What was there stays there.
  expect(screen.getByRole('link', { name: 'Pull request #12' })).toBeTruthy()
  fireEvent.click(await button('Show older'))

  expect(await screen.findByRole('link', { name: 'Pull request #11' })).toBeTruthy()
  expect(
    screen.getAllByRole('link', { name: /^Pull request/ }).map((one) => one.textContent),
  ).toEqual(['Pull request #12', 'Pull request #11'])
  expect(screen.queryByRole('button', { name: 'Show older' })).toBeNull()
  expect(api.of(RUNS)).toHaveLength(1)
})

test('pull requests that cannot be loaded are not taken for none', async () => {
  open({}, { [RUNS]: [fails(409, 'conflict', 'Busy.'), ok(runPage())] })
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  expect(screen.queryByText('No pull requests yet')).toBeNull()
  fireEvent.click(await button('Try again'))
  expect(await screen.findByRole('link', { name: 'Pull request #12' })).toBeTruthy()
})

test('what is not yours is not there', async () => {
  open({}, { [REPO]: fails(404, 'not_found'), [CONSENT]: fails(404, 'not_found') })
  expect(await screen.findByRole('heading', { name: 'There is nothing here' })).toBeTruthy()
})

test.each(['0', 'x', '7abc', '-1', '1e3', '..%2Fme', '9'.repeat(20)])(
  'no request is made for an address that is no id: %s',
  async (id) => {
    const api = fakeApi({ [ME]: ok(me()) })
    renderApp(`/repositories/${id}`)
    expect(
      await screen.findByRole('heading', { name: 'There is nothing here' }),
    ).toBeTruthy()
    expect(api.asked.map((one) => one.route)).toEqual([ME])
  },
)

test('a part that cannot be loaded says so', async () => {
  open({}, { [CONSENT]: [fails(409, 'conflict', 'Busy.'), ok(consent())] })
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  fireEvent.click(await button('Try again'))
  expect(await button('Read the consent text')).toBeTruthy()
})

test('the page itself can fail as well', async () => {
  open({}, { [REPO]: fails(409, 'conflict', 'Busy.') })
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
})

test('whoever may not change it is told why', async () => {
  open(
    { ...GIVEN, granted_by_you: false, reviews_enabled: true, can_change: false },
    { [REPO]: ok(repository({ permission: 'write' })) },
  )
  expect(await screen.findByText(/Only an administrator .* is “write”/)).toBeTruthy()
  expect(screen.getByText(/by another administrator/)).toBeTruthy()
  expect(screen.getByText('On')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /consent|reviews/i })).toBeNull()
})

// --- To give consent ----------------------------------------------------------------

test('the text is read, agreed to, and its version is sent', async () => {
  const api = open({}, { [GIVE]: ok(consent(GIVEN)) })
  const box = await openText()

  const window = screen.getByRole('dialog', { name: consentText().title })
  // At the beginning of the text, and not at the box below it.
  expect(document.activeElement).toBe(window)
  const dialog = within(window)
  expect(dialog.getAllByRole('listitem').map((one) => one.textContent)).toEqual([
    'It sends code.',
    'It writes comments.',
  ])
  // Plain text, whatever is in it.
  expect(dialog.getByText('<b>Last</b> part.')).toBeTruthy()
  expect(dialog.getByText(/Version v1/)).toBeTruthy()

  const agree = await button('I agree')
  expect([box.checked, agree.disabled]).toEqual([false, true])
  // Also not with the Enter key.
  fireEvent.submit(agree.closest('form')!)
  expect(api.of(GIVE)).toHaveLength(0)
  fireEvent.click(box)
  fireEvent.click(agree)

  expect(await button('Switch reviews on')).toBeTruthy()
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByText(/was given on .* by you/)).toBeTruthy()
  const [call, ...more] = api.of(GIVE)
  expect(more).toEqual([])
  expect(call!.init.headers).toMatchObject({ 'X-CSRF-Token': CSRF })
  expect(JSON.parse(call!.init.body as string)).toEqual({
    consent_text_version: 'v1',
    accepted: true,
  })
  // The reviews are another decision.
  expect(api.of(SWITCH)).toEqual([])
  await waitFor(() =>
    expect(document.activeElement).toBe(
      screen.getByRole('heading', { name: 'AI reviews' }),
    ),
  )
})

test('a text that has changed has to be read and agreed to again', async () => {
  const api = open(
    {},
    {
      [TEXT]: [
        ok(consentText()),
        ok(consentText({ version: 'v2', body: 'Something new.' })),
      ],
      [GIVE]: [fails(409, 'consent_text_mismatch'), ok(consent(GIVEN))],
    },
  )
  fireEvent.click(await openText())
  fireEvent.click(await button('I agree'))

  expect(await screen.findByText('Something new.')).toBeTruthy()
  expect(screen.getByRole('alert').textContent).toContain('has changed')
  const box = screen.getByRole<HTMLInputElement>('checkbox')
  expect(box.checked).toBe(false)
  expect((await button('I agree')).disabled).toBe(true)
  fireEvent.click(box)
  fireEvent.click(await button('I agree'))

  expect(await button('Switch reviews on')).toBeTruthy()
  const versions = api
    .of(GIVE)
    .map((one) => JSON.parse(one.init.body as string).consent_text_version)
  expect(versions).toEqual(['v1', 'v2'])
})

test('a dialog that is opened again begins without a yes', async () => {
  const api = open({})
  fireEvent.click(await openText())
  fireEvent.click(await button('Cancel'))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

  expect((await openText()).checked).toBe(false)
  expect(api.of(TEXT)).toHaveLength(2)
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await waitFor(async () =>
    expect(document.activeElement).toBe(await button('Read the consent text')),
  )
})

test.each([
  [fails(404, 'not_found'), /did not confirm that you are an administrator/],
  [fails(503, 'service_unavailable', 'Later.', { 'Retry-After': '30' }), /Later\. Try again in 30 s/],
  [fails(503, 'consent_text_not_in_force', 'Not in force.'), /Not in force/],
  [fails(409, 'conflict', 'Busy.'), /Busy/],
  [fails(403, 'csrf_failed'), /try once more/],
  [fails(500, 'internal_error'), /not your fault/],
])('if it does not work, nothing looks as if it did (%#)', async (answer, text) => {
  const api = open({}, { [GIVE]: answer })
  fireEvent.click(await openText())
  fireEvent.click(await button('I agree'))

  expect((await screen.findByRole('alert')).textContent).toMatch(text)
  expect(screen.getByRole('dialog')).toBeTruthy()
  // Never a second time by itself.
  expect(api.of(GIVE)).toHaveLength(1)
})

test('without the text there is nothing to agree to', async () => {
  open({}, { [TEXT]: [fails(409, 'conflict', 'No text.'), ok(consentText())] })
  fireEvent.click(await button('Read the consent text'))
  expect((await screen.findByRole('alert')).textContent).toContain('No text.')
  expect(screen.queryByRole('checkbox')).toBeNull()
  fireEvent.click(await button('Try again'))
  expect(await screen.findByRole('checkbox')).toBeTruthy()
})

// --- The switch, and to withdraw ----------------------------------------------------

test.each([
  [false, 'Switch reviews on', 'Switch reviews off'],
  [true, 'Switch reviews off', 'Switch reviews on'],
])('reviews are switched from %s', async (now, name, after) => {
  const api = open(
    { ...GIVEN, reviews_enabled: now },
    { [SWITCH]: ok(consent({ ...GIVEN, reviews_enabled: !now })) },
  )
  fireEvent.click(await button(name))

  expect(await button(after)).toBeTruthy()
  expect(JSON.parse(api.of(SWITCH)[0]!.init.body as string)).toEqual({ enabled: !now })
})

test('a switch that did not work asks how things are', async () => {
  const api = open(GIVEN, {
    [CONSENT]: [ok(consent(GIVEN)), ok(consent())],
    [SWITCH]: fails(409, 'consent_required', 'Accept the text first.'),
  })
  fireEvent.click(await button('Switch reviews on'))

  expect((await screen.findByRole('alert')).textContent).toContain('Accept the text')
  expect(await button('Read the consent text')).toBeTruthy()
  expect(api.of(CONSENT)).toHaveLength(2)
})

test('to withdraw is asked once more, and then done', async () => {
  const api = open({ ...GIVEN, reviews_enabled: true }, { [WITHDRAW]: ok(consent()) })
  fireEvent.click(await button('Withdraw consent'))
  expect(screen.getByRole('dialog').textContent).toContain('cannot be called back')
  expect(api.of(WITHDRAW)).toHaveLength(0)
  fireEvent.click(await button('Withdraw'))

  expect(await button('Read the consent text')).toBeTruthy()
  expect(screen.getByText('Off')).toBeTruthy()
  const [call] = api.of(WITHDRAW)
  expect(call!.init.headers).toMatchObject({ 'X-CSRF-Token': CSRF })
  expect(call!.init.body).toBeUndefined()
})

test('a withdrawal that failed is not taken for one', async () => {
  const api = open(GIVEN, { [WITHDRAW]: fails(409, 'conflict', 'Busy.') })
  fireEvent.click(await button('Withdraw consent'))
  fireEvent.click(await button('Withdraw'))
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  fireEvent.click(await button('Keep it'))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(screen.getByText(/was given on/)).toBeTruthy()
  expect(api.of(WITHDRAW)).toHaveLength(1)
})

test('after a refused CSRF token the next try has the new one', async () => {
  const api = open(GIVEN, {
    [ME]: [ok(me()), ok(me({ csrf_token: 'new-one' }))],
    [SWITCH]: [
      fails(403, 'csrf_failed'),
      ok(consent({ ...GIVEN, reviews_enabled: true })),
    ],
  })
  fireEvent.click(await button('Switch reviews on'))
  await screen.findByRole('alert')
  await waitFor(() => expect(api.of(ME)).toHaveLength(2))
  // The new token has to arrive in the page first.
  await new Promise((done) => setTimeout(done, 0))
  fireEvent.click(await button('Switch reviews on'))

  expect(await button('Switch reviews off')).toBeTruthy()
  expect(api.of(SWITCH).map((one) => new Headers(one.init.headers).get('X-CSRF-Token'))).toEqual(
    [CSRF, 'new-one'],
  )
})

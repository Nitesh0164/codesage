import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { expect, test, vi } from 'vitest'

import { CSRF, fails, fakeApi, me, ok, page, renderApp } from '../../test/api'
import {
  ADMIN,
  STOPPED,
  STOPPED_AT,
  account,
  adminRepository,
  budget,
  entry,
  openAdmin,
  settings,
  spending,
} from '../../test/admin'

const ME = 'GET /api/v1/me'
const SETTINGS = `GET ${ADMIN}/settings`
const STOP = `POST ${ADMIN}/emergency-stop`
const LIFT = `POST ${ADMIN}/emergency-stop/lift`
const AI = `PUT ${ADMIN}/switches/ai`
const PAGES = ['', '/switches', '/accounts', '/sandbox', '/users', '/audit-log']

type Api = ReturnType<typeof fakeApi>

const button = (name: string | RegExp) =>
  screen.findByRole<HTMLButtonElement>('button', { name })

async function press(name: string | RegExp) {
  fireEvent.click(await button(name))
}

async function dialog() {
  return within(await screen.findByRole('dialog'))
}

/** The only request of this route: its proof and its body. */
function sent(api: Api, route: string): unknown {
  const all = api.of(route)
  expect(all).toHaveLength(1)
  expect(all[0]!.init.headers).toMatchObject({ 'X-CSRF-Token': CSRF })
  const { body } = all[0]!.init
  return body === undefined ? undefined : JSON.parse(body as string)
}

const closed = () => waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

// --- Who gets in ----------------------------------------------------------------------

test.each([...PAGES, '/nothing'])('nobody else finds /admin%s', async (path) => {
  const api = fakeApi({ [ME]: ok(me()) })
  renderApp(`/admin${path}`)

  expect(await screen.findByRole('heading', { name: 'There is nothing here' })).toBeTruthy()
  expect(screen.queryByRole('link', { name: 'Administration' })).toBeNull()
  expect(screen.queryByRole('button', { name: /Stop/ })).toBeNull()
  // Nothing was asked, so nothing was refused.
  expect(api.asked.map(({ route }) => route)).toEqual([ME])
})

test('an administrator finds the way there', async () => {
  openAdmin('/repositories', { 'GET /api/v1/repos': ok(page()) })

  fireEvent.click(await screen.findByRole('link', { name: 'Administration' }))

  expect(await screen.findByRole('heading', { level: 1, name: 'State and budget' })).toBeTruthy()
})

test('whoever is none any more sees what everybody sees', async () => {
  openAdmin('/admin/users', { [`GET ${ADMIN}/users`]: fails(404, 'not_found', 'Not Found') })

  expect(await screen.findByRole('heading', { name: 'There is nothing here' })).toBeTruthy()
  expect(screen.queryByRole('link', { name: 'Administration' })).toBeNull()
})

test('an unknown page below is not found', async () => {
  openAdmin('/admin/nothing')
  expect(await screen.findByRole('heading', { name: 'There is nothing here' })).toBeTruthy()
})

// --- The emergency stop ---------------------------------------------------------------

test.each(PAGES)('the stop works on /admin%s when nothing else does', async (path) => {
  const broken = fails(503, 'unavailable', 'Down.', { 'Retry-After': '60' })
  const names = ['budget', 'reservations', 'accounts', 'sandbox-approvals', 'repositories']
  const api = openAdmin(`/admin${path}`, {
    [SETTINGS]: broken,
    ...Object.fromEntries(
      [...names, 'users', 'audit-log?changes_only=true'].map((name) => [`GET ${ADMIN}/${name}`, broken]),
    ),
    [STOP]: ok(settings({ emergency_stop: STOPPED })),
  })
  await screen.findAllByRole('alert')
  expect(screen.getByText(/state is not known/)).toBeTruthy()

  await press('Stop all AI calls')
  const ask = await dialog()
  expect(ask.getByText(/asks the AI nothing/)).toBeTruthy()
  fireEvent.click(ask.getByRole('button', { name: 'Stop now' }))

  await closed()
  expect(sent(api, STOP)).toBeUndefined()
  expect((await screen.findAllByText(/The AI is asked nothing/)).length).toBeGreaterThan(0)
})

test('the stop can be pressed while the page still loads, and while it is on', async () => {
  const api = openAdmin('/admin', {
    [SETTINGS]: () => new Promise<Response>(() => {}),
    [STOP]: ok(settings({ emergency_stop: STOPPED })),
  })

  for (const times of [1, 2]) {
    await press('Stop all AI calls')
    fireEvent.click((await dialog()).getByRole('button', { name: 'Stop now' }))
    await closed()
    expect(api.of(STOP)).toHaveLength(times)
  }
})

test('the stop is not disabled while it is on its way', async () => {
  openAdmin('/admin/users', { [STOP]: () => new Promise<Response>(() => {}) })
  await press('Stop all AI calls')

  const now = (await dialog()).getByRole('button', { name: 'Stop now' })
  fireEvent.click(now)

  await waitFor(() => expect(now.textContent).toBe('One moment...'))
  expect((now as HTMLButtonElement).disabled).toBe(false)
})

test('an old proof does not cost a second press of the stop', async () => {
  const api = openAdmin('/admin/users', {
    [ME]: [ok(me({ is_admin: true })), ok(me({ is_admin: true, csrf_token: 'new' }))],
    [STOP]: [fails(403, 'csrf_failed'), ok(settings({ emergency_stop: STOPPED }))],
  })
  await press('Stop all AI calls')
  fireEvent.click((await dialog()).getByRole('button', { name: 'Stop now' }))

  await closed()
  const tokens = api.of(STOP).map(({ init }) => new Headers(init.headers).get('X-CSRF-Token'))
  expect(tokens).toEqual([CSRF, 'new'])
})

test('a stop that failed says so, also when the dialog is closed', async () => {
  openAdmin('/admin/users', { [STOP]: fails(500, 'internal_error') })
  await press('Stop all AI calls')
  fireEvent.click((await dialog()).getByRole('button', { name: 'Stop now' }))
  expect((await screen.findByRole('alert')).textContent).toMatch(/went wrong at CodeSage/)
  expect(screen.getByText(/not known whether the change was made/)).toBeTruthy()

  fireEvent.click((await dialog()).getByRole('button', { name: 'Cancel' }))

  await closed()
  expect(screen.getByRole('alert').textContent).toMatch(/went wrong at CodeSage/)
  expect((await button('Stop all AI calls')).disabled).toBe(false)
})

test('a page that breaks leaves the stop', async () => {
  // React writes the error to the console.
  vi.spyOn(console, 'error').mockImplementation(() => {})
  openAdmin('/admin', { [`GET ${ADMIN}/budget`]: ok({}) })

  expect((await screen.findByRole('alert')).textContent).toMatch(/This page has a problem/)
  expect((await button('Stop all AI calls')).disabled).toBe(false)
  vi.restoreAllMocks()
})

test('the stop that is shown is lifted, by its exact time', async () => {
  const api = openAdmin('/admin/users', {
    [SETTINGS]: ok(settings({ emergency_stop: STOPPED })),
    [LIFT]: ok(settings()),
  })
  expect(await screen.findByText(/switched on by an administrator/)).toBeTruthy()
  await press('Lift the stop')
  fireEvent.click((await dialog()).getByRole('button', { name: 'Lift it' }))

  await closed()
  expect(sent(api, LIFT)).toEqual({ stopped_at: STOPPED_AT })
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Lift the stop' })).toBeNull())
  // The button is gone. The focus is not.
  await waitFor(() => expect(document.activeElement?.textContent).toMatch(/^Emergency stop/))
})

// --- The switches ---------------------------------------------------------------------

test('AI on: it can cost money, and cancel sends nothing', async () => {
  const api = openAdmin('/admin/switches', { [AI]: ok(settings({ ai_enabled: true })) })
  await press('Switch AI on')
  let ask = await dialog()
  expect(ask.getByRole('heading').textContent).toMatch(/can cost money/)
  expect(ask.getByText(/does not allow real calls/)).toBeTruthy()
  fireEvent.click(ask.getByRole('button', { name: 'Cancel' }))
  await closed()
  expect(api.of(AI)).toHaveLength(0)

  await press('Switch AI on')
  ask = await dialog()
  fireEvent.click(ask.getByRole('button', { name: /^Switch on/ }))

  await closed()
  expect(sent(api, AI)).toEqual({ on: true })
  expect(await button('Switch AI off')).toBeTruthy()
})

test('with real calls the question leaves the stand-in out', async () => {
  openAdmin('/admin/switches', { [SETTINGS]: ok(settings({ openai_live: true })) })
  await press('Switch AI on')
  const ask = await dialog()
  expect(ask.getByText(/pays for each question/)).toBeTruthy()
  expect(ask.queryByText(/stand-in/)).toBeNull()
})

test.each([
  ['Switch AI off', 'ai', false],
  ['Switch the sandbox off', 'sandbox', false],
  ['Switch the sandbox on', 'sandbox', true],
  ['Switch new accounts off', 'signups', false],
  ['Switch new accounts on', 'signups', true],
])('%s', async (name, which, on) => {
  const before = settings({
    ai_enabled: !on,
    sandbox_enabled: !on,
    signups_enabled: !on,
  })
  const route = `PUT ${ADMIN}/switches/${which}`
  const api = openAdmin('/admin/switches', {
    [SETTINGS]: ok(before),
    [route]: ok({ ...before, [`${which}_enabled`]: on }),
  })
  await press(name)
  fireEvent.click((await dialog()).getByRole('button', { name: /^Switch (on|off)/ }))

  await closed()
  expect(sent(api, route)).toEqual({ on })
  expect(await button(name.replace(/o(n|ff)$/, on ? 'off' : 'on'))).toBeTruthy()
})

test.each([
  ['emergency_stop', /Lift it first/],
  ['stop_changed', /Nothing was lifted/],
  ['ai_still_on', /Switch it off first/],
  ['no_price', /no price/],
  ['budget_used_up', /Nothing is left/],
  ['limit_only_lower', /only go down/],
  ['not_for_sandbox', /cannot be approved/],
  ['repository_busy', /Wait a moment/],
  // Not one of them: what the API says.
  ['constructor', /message of constructor/],
])('the refusal %s has its own sentence', async (code, sentence) => {
  const api = openAdmin('/admin/switches', { [AI]: fails(409, code) })
  await press('Switch AI on')
  fireEvent.click((await dialog()).getByRole('button', { name: /^Switch on/ }))

  expect((await screen.findByRole('alert')).textContent).toMatch(sentence)
  // Something is different from what is shown.
  await waitFor(() => expect(api.of(SETTINGS)).toHaveLength(2))
})

test('a change without a connection is not kept for later', async () => {
  const api = openAdmin('/admin/switches', { [AI]: () => Promise.reject(new TypeError()) })
  await press('Switch AI on')
  fireEvent.click((await dialog()).getByRole('button', { name: /^Switch on/ }))

  expect((await screen.findByRole('alert')).textContent).toMatch(/could not be reached/)
  expect(api.of(AI)).toHaveLength(1)
})

// --- State and budget -----------------------------------------------------------------

async function section(name: string): Promise<HTMLElement> {
  return (await screen.findByRole('heading', { level: 2, name })).closest('section')!
}

test.each([
  [settings(), /switched off/],
  [settings({ emergency_stop: STOPPED, ai_enabled: true, openai_live: true }), /stop is on/],
  [settings({ ai_enabled: true }), /nothing is spent/],
  [settings({ ai_enabled: true, openai_live: true }), /for real. This costs money/],
])('what the states mean together (%#)', async (data, text) => {
  openAdmin('/admin', { [SETTINGS]: ok(data) })
  expect(await within(await section('State')).findByText(text)).toBeTruthy()
})

test('model, effort and price are shown', async () => {
  openAdmin('/admin')
  await screen.findByText('gpt-6-luna')
  const { textContent } = await section('State')
  expect(textContent).toContain('low for reviews, medium for tests')
  expect(textContent).toContain('New accountsOn')
  expect(textContent).toContain('$0.25 in, $0.025 in from the cache')
  expect(textContent).toContain('$2.00 out')
})

test.each([
  [null, /None in force/],
  [{ ...settings().price!, covers_longest_call: false }, /does not cover the longest call/],
])('a price that is missing or too short is told (%#)', async (price, text) => {
  openAdmin('/admin', { [SETTINGS]: ok(settings({ price })) })
  expect(await screen.findByText(text)).toBeTruthy()
})

test('the budget and what is set aside, to the last place', async () => {
  const one = {
    id: 5,
    review_run_id: 12,
    status: 'dispatched',
    reserved_usd: '0.01100000',
    created_at: '2027-01-01T10:00:00Z',
    expires_at: '2027-01-01T10:10:00Z',
  }
  const list = `GET ${ADMIN}/reservations`
  const api = openAdmin('/admin', {
    [`GET ${ADMIN}/budget`]: ok(
      budget({ month: spending({ limit_usd: '0.05000000', left_usd: '0.00000000' }) }),
    ),
    [list]: ok({ reservations: [one], next_after: 5 }),
    [`${list}?after=5`]: ok({
      reservations: [{ ...one, id: 6, review_run_id: null, status: 'reserved' }],
      next_after: null,
    }),
  })
  const today = (await screen.findByRole('heading', { level: 3, name: 'Today' })).closest('section')!
  expect(today.textContent).toContain('$0.10000001 of $0.40')
  expect(today.textContent).toContain('$0.011. Left: $0.28899999')
  expect(today.textContent).not.toContain('Used up')
  expect(screen.getByText('Used up')).toBeTruthy()

  expect(await screen.findByText(/Review 12, since/)).toBeTruthy()
  expect(screen.getByText(/cost is not known yet/)).toBeTruthy()
  await press('Show more reservations')
  expect(await screen.findByText('Not sent yet')).toBeTruthy()

  // Nothing is asked again by itself: each question is an entry in the audit log.
  expect(api.of(SETTINGS)).toHaveLength(1)
  await press('Load again')
  await waitFor(() => expect(api.of(SETTINGS)).toHaveLength(2))
})

test('one part that fails leaves the others', async () => {
  openAdmin('/admin', { [`GET ${ADMIN}/budget`]: fails(409, 'conflict', 'Busy.') })
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  expect(await screen.findByText('gpt-6-luna')).toBeTruthy()
  expect(await screen.findByText('Nothing is set aside')).toBeTruthy()
})

test.each([
  ['the limit of today', 'day'],
  ['the limit of this month', 'month'],
] as const)('%s is lowered', async (what, period) => {
  const route = `PUT ${ADMIN}/budget/${period}`
  const now = spending({ limit_usd: '0.20000000' })
  const api = openAdmin('/admin', { [route]: ok(budget({ [period]: now })) })
  await press(`Lower ${what}`)
  const ask = await dialog()
  const field = ask.getByLabelText('New limit in US dollars')
  // What is next to the field is read with it.
  const hint = document.getElementById(field.getAttribute('aria-describedby')!)
  expect(hint!.textContent).toMatch(/^Limits only go down/)

  fireEvent.change(field, { target: { value: '4.1' } })
  fireEvent.click(ask.getByRole('button', { name: 'Save' }))
  expect((await ask.findByRole('alert')).textContent).toMatch(/lower than the present one/)
  expect(field.getAttribute('aria-invalid')).toBe('true')
  expect(document.activeElement).toBe(field)
  expect(api.of(route)).toHaveLength(0)

  fireEvent.change(field, { target: { value: ' 0.2 ' } })
  fireEvent.click(ask.getByRole('button', { name: 'Save' }))
  await closed()
  // The text that was typed, not a number.
  expect(sent(api, route)).toEqual({ limit_usd: '0.2' })
  expect(await screen.findByText(/of \$0\.20$/)).toBeTruthy()
  expect(screen.getByText(/this month was lowered|today was lowered/)).toBeTruthy()
})

// --- Accounts -------------------------------------------------------------------------

test('accounts in pages, and a changed one is replaced where it is', async () => {
  const list = `GET ${ADMIN}/accounts`
  const quota = `PUT ${ADMIN}/accounts/9002/quota`
  const other = account({ github_account_id: 9002, account_login: '<b>evil</b>\u202e' })
  const api = openAdmin('/admin/accounts', {
    [list]: ok({ accounts: [account()], next_after: 9001 }),
    [`${list}?after=9001`]: ok({ accounts: [other], next_after: null }),
    [quota]: ok({
      ...other,
      quota: { reviews_per_day: 0, reviews_per_month: 40, is_default: false },
    }),
  })
  expect(await screen.findByText(/2 of 10 today, 12 of 30 this month/)).toBeTruthy()
  await press('Show more accounts')
  // A name of a stranger stays a text, and what hides in it is seen.
  expect(await screen.findByRole('heading', { name: '<b>evil</b>[U+202E]' })).toBeTruthy()

  await press(/^Change the quota of <b>evil/)
  const ask = await dialog()
  const day = ask.getByLabelText<HTMLInputElement>('Reviews a day')
  const month = ask.getByLabelText<HTMLInputElement>('Reviews a month')
  expect([day.value, month.value]).toEqual(['10', '30'])
  for (const [values, problem, field] of [
    [['x', '30'], /whole number/, day],
    [['1', '10001'], /whole number/, month],
    [['5', '4'], /fewer reviews/, month],
  ] as const) {
    fireEvent.change(day, { target: { value: values[0] } })
    fireEvent.change(month, { target: { value: values[1] } })
    fireEvent.click(ask.getByRole('button', { name: 'Save' }))
    expect((await ask.findByRole('alert')).textContent).toMatch(problem)
    expect(document.activeElement).toBe(field)
  }
  fireEvent.change(day, { target: { value: '0' } })
  fireEvent.change(month, { target: { value: '40' } })
  fireEvent.click(ask.getByRole('button', { name: 'Save' }))

  await closed()
  expect(sent(api, quota)).toEqual({ reviews_per_day: 0, reviews_per_month: 40 })
  expect(await screen.findByText(/2 of 0 today, 12 of 40 this month/)).toBeTruthy()
  expect(screen.getByText(/2 of 10 today/)).toBeTruthy()
  expect(api.of(list)).toHaveLength(1)
})

test('the monthly limit of an account is lowered, and a refusal is told', async () => {
  const route = `PUT ${ADMIN}/accounts/9001/budget`
  const now = account({ budget_month: spending({ limit_usd: '0.00000001', left_usd: '0' }) })
  const api = openAdmin('/admin/accounts', {
    [route]: [fails(409, 'limit_only_lower'), ok(now)],
  })
  await press('Lower the monthly limit of octo')
  const ask = await dialog()
  fireEvent.change(ask.getByLabelText('New limit in US dollars'), {
    target: { value: '0.00000001' },
  })
  fireEvent.click(ask.getByRole('button', { name: 'Save' }))
  expect((await ask.findByRole('alert')).textContent).toMatch(/already lower/)
  fireEvent.click(ask.getByRole('button', { name: 'Save' }))

  await closed()
  expect(api.of(route)[1]!.init.body).toBe('{"limit_usd":"0.00000001"}')
  expect(await screen.findByText(/of \$0\.00000001/)).toBeTruthy()
  expect(screen.getByText('Budget used up')).toBeTruthy()
})

// --- Sandbox --------------------------------------------------------------------------

test('a repository is approved, and the approval withdrawn', async () => {
  const route = `PUT ${ADMIN}/repositories/7/sandbox-approval`
  const none = ok({ repositories: [], next_after: null })
  const one = { id: 7, full_name: 'octo/shop', private: true, account_login: 'octo' }
  const open = ok({ repositories: [adminRepository()], next_after: null })
  const api = openAdmin('/admin/sandbox', {
    [`GET ${ADMIN}/sandbox-approvals`]: [
      none,
      ok({ repositories: [one], next_after: null }),
      none,
    ],
    [`GET ${ADMIN}/repositories`]: [
      open,
      ok({ repositories: [adminRepository({ sandbox_approved: true })], next_after: null }),
      open,
    ],
    [route]: ok({ repository_id: 7, sandbox_approved: true }),
  })
  expect(await screen.findByText('No repository is approved')).toBeTruthy()
  await press('Approve octo/shop')
  fireEvent.click((await dialog()).getByRole('button', { name: 'Approve' }))
  await closed()
  expect(sent(api, route)).toEqual({ approved: true })
  expect(await screen.findByText('octo/shop was approved.')).toBeTruthy()

  await press('Withdraw the approval of octo/shop')
  fireEvent.click((await dialog()).getByRole('button', { name: 'Withdraw' }))
  await closed()
  expect(api.of(route)[1]!.init.body).toBe('{"approved":false}')
  expect(await screen.findByText('No repository is approved')).toBeTruthy()
  await waitFor(() => expect(document.activeElement?.textContent).toBe('Approved'))
})

test.each([
  [{ private: false }, 'Public, so never run'],
  [{ removed: true }, 'No longer installed'],
  [{ installation_uninstalled: true }, 'No longer installed'],
  [{ installation_suspended: true }, 'The app is suspended'],
  [{ reviews_enabled: false }, 'Reviews are not on'],
])('what cannot be approved has a reason instead of a button (%#)', async (changes, text) => {
  openAdmin('/admin/sandbox', {
    [`GET ${ADMIN}/repositories`]: ok({
      repositories: [adminRepository(changes)],
      next_after: null,
    }),
  })
  expect(await screen.findByText(text)).toBeTruthy()
  expect(screen.queryByRole('button', { name: /^Approve/ })).toBeNull()
})

// --- Users and the audit log ------------------------------------------------------------

test('users in pages', async () => {
  const list = `GET ${ADMIN}/users`
  const user = {
    id: 1,
    login: 'octo',
    created_at: '2027-01-01T10:00:00Z',
    last_sign_in_at: '2027-01-02T10:00:00Z',
  }
  openAdmin('/admin/users', {
    [list]: ok({ users: [user], next_after: 1 }),
    [`${list}?after=1`]: ok({ users: [{ ...user, id: 2, login: '<i>x</i>' }], next_after: null }),
  })
  expect(await screen.findByRole('rowheader', { name: 'octo' })).toBeTruthy()
  await press('Show more users')
  expect(await screen.findByRole('rowheader', { name: '<i>x</i>' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: /Show more/ })).toBeNull()
})

test('the audit log shows what was before and after', async () => {
  const list = `GET ${ADMIN}/audit-log?changes_only=true`
  const changed = { target_type: 'github_account', target_id: 9001 }
  openAdmin('/admin/audit-log', {
    [list]: ok({
      entries: [
        entry({ id: 9, action: 'admin.ai_switch.changed', old_value: 'off', new_value: 'on' }),
        entry({
          id: 8,
          action: 'admin.account_limit.changed',
          old_value: '0.50000000',
          new_value: '0.00000001',
          ...changed,
        }),
      ],
      next_before: 8,
    }),
    [`${list}&before=8`]: ok({
      entries: [
        entry({
          id: 7,
          action: 'admin.quota.changed',
          old_value: '10/30',
          new_value: '0/40',
          ...changed,
        }),
        entry({
          id: 6,
          action: 'system.repository.became_public',
          actor_user_id: 0,
          target_type: 'repository',
          target_id: 7,
          old_value: 'on',
          new_value: 'off',
        }),
      ],
      next_before: null,
    }),
  })
  await press('Show more entries')
  await screen.findByText('CodeSage', { selector: 'td' })
  const rows = screen
    .getAllByRole('row')
    .slice(1)
    .map((row) => [...row.children].slice(1).map((cell) => cell.textContent))
  expect(rows).toEqual([
    ['AI switched', '-', 'off', 'on', 'User 3'],
    ['Monthly limit of an account', 'GitHub account 9001', '$0.50', '$0.00000001', 'User 3'],
    [
      'Quota of an account',
      'GitHub account 9001',
      '10 a day, 30 a month',
      '0 a day, 40 a month',
      'User 3',
    ],
    ['Became public, sandbox approval', 'Repository 7', 'on', 'off', 'CodeSage'],
  ])
})

test('the audit log shows changes first, and everything on request', async () => {
  const all = `GET ${ADMIN}/audit-log`
  const api = openAdmin('/admin/audit-log', {
    [all]: ok({ entries: [entry({ id: 6 })], next_before: 6 }),
    [`${all}?before=6`]: ok({ entries: [], next_before: null }),
  })
  expect(await screen.findByText('No change is recorded yet')).toBeTruthy()
  const box = screen.getByRole<HTMLInputElement>('checkbox', { name: /^Only changes/ })
  expect(box.checked).toBe(true)
  expect(api.of(all)).toHaveLength(0)
  fireEvent.click(box)
  expect(await screen.findByText('admin.budget.read')).toBeTruthy()
  await press('Show more entries')
  await vi.waitFor(() => expect(api.of(`${all}?before=6`)).toHaveLength(1))
})

test.each(PAGES)('/admin%s has one main heading and is marked in the menu', async (path) => {
  openAdmin(`/admin${path}`)
  const menu = within(await screen.findByRole('navigation', { name: 'Administration' }))
  expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1)
  const here = menu.getAllByRole('link').filter((one) => one.getAttribute('aria-current'))
  expect(here.map((one) => one.getAttribute('href'))).toEqual([`/admin${path}`])
})

import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { expect, test, vi } from 'vitest'

import { CSRF, fails, fakeApi, me, ok, page, renderApp, repository } from '../test/api'

const ME = 'GET /api/v1/me'
const REPOS = 'GET /api/v1/repos'
const NOBODY = fails(401, 'unauthorized')

// --- Nobody is signed in ------------------------------------------------------------

test('the landing page needs no account', async () => {
  fakeApi({ [ME]: NOBODY })
  renderApp('/')

  expect(screen.getByRole('heading', { level: 1 })).toBeTruthy()
  const main = within(screen.getByRole('main'))
  expect(main.getByRole('link', { name: 'Sign in' }).getAttribute('href')).toBe('/login')
  expect(document.title).toBe('AI reviews for pull requests - CodeSage')
})

test('the sign-in goes to the API and comes back to the overview', async () => {
  fakeApi({ [ME]: NOBODY })
  renderApp('/login')

  const link = screen.getByRole('link', { name: 'Continue with GitHub' })
  expect(link.getAttribute('href')).toBe('/auth/github/login?next=%2Foverview')
  expect(screen.queryByRole('alert')).toBeNull()
})

test.each([
  ['access_denied', /cancelled/],
  ['state_invalid', /too old/],
  ['github_error', /did not complete/],
  ['unavailable', /could not be reached/],
  ['signups_closed', /New accounts are closed at the moment/],
  ['<b>x</b>', /did not work/],
  ['constructor', /did not work/],
])('a sign-in that failed says why: %s', (error, text) => {
  fakeApi({ [ME]: NOBODY })
  renderApp(`/login?error=${encodeURIComponent(error)}`)
  expect(screen.getByRole('alert').textContent).toMatch(text)
})

test.each(['/overview', '/repositories', '/repositories/7'])(
  '%s asks for the sign-in first and is where one comes back to',
  async (path) => {
    const api = fakeApi({ [ME]: NOBODY })
    renderApp(path)

    const link = await screen.findByRole('link', { name: 'Continue with GitHub' })
    expect(link.getAttribute('href')).toBe(
      `/auth/github/login?next=${encodeURIComponent(path)}`,
    )
    // Nothing else was asked without a user.
    expect(api.asked.map((one) => one.route)).toEqual([ME])
  },
)

test('an address that does not exist says so', () => {
  fakeApi({ [ME]: NOBODY })
  renderApp('/nothing')
  expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('There is nothing here')
})

// --- Signed in ----------------------------------------------------------------------

test('whoever is signed in does not sign in again', async () => {
  fakeApi({ [ME]: ok(me()), [REPOS]: ok(page()) })
  renderApp('/login')
  expect(await screen.findByRole('heading', { name: 'Hello, Octo Cat' })).toBeTruthy()
})

test('the overview counts what was loaded and says if there is more', async () => {
  const repositories = [repository({ reviews_enabled: true }), repository({ id: 8 })]
  fakeApi({ [ME]: ok(me()), [REPOS]: ok(page({ repositories, next_after: 8 })) })
  renderApp('/overview')

  expect((await screen.findByText('2+')).tagName).toBe('DD')
  expect(screen.getByText('1+')).toBeTruthy()
  // No picture is loaded from another site.
  expect(document.querySelector('img')).toBeNull()
})

test('without a name the login is used', async () => {
  const user = { ...me().user, name: ' ' }
  fakeApi({ [ME]: ok(me({ user })), [REPOS]: ok(page()) })
  renderApp('/overview')
  expect(await screen.findByRole('heading', { name: 'Hello, octo' })).toBeTruthy()
})

test('the repositories come page by page', async () => {
  const api = fakeApi({
    [ME]: ok(me()),
    [REPOS]: ok(page({ next_after: 7 })),
    'GET /api/v1/repos?after=7': ok(
      page({
        repositories: [
          repository({
            id: 8,
            full_name: 'octo/blog',
            private: false,
            permission: 'read',
            reviews_enabled: true,
          }),
        ],
      }),
    ),
  })
  renderApp('/repositories')

  const first = await screen.findByRole('link', { name: 'octo/shop' })
  expect(first.getAttribute('href')).toBe('/repositories/7')
  expect(screen.getByText('private, your role: admin')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Show more' }))

  expect(await screen.findByRole('link', { name: 'octo/blog' })).toBeTruthy()
  expect(screen.getByText('public, your role: read')).toBeTruthy()
  expect(screen.getByText('Reviews on')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull()
  expect(api.of(REPOS)).toHaveLength(1)
})

test('if the next page fails, the first one stays', async () => {
  fakeApi({
    [ME]: ok(me()),
    [REPOS]: ok(page({ next_after: 7 })),
    'GET /api/v1/repos?after=7': fails(404, 'not_found', 'Gone.'),
  })
  renderApp('/repositories')
  fireEvent.click(await screen.findByRole('button', { name: 'Show more' }))

  expect((await screen.findByRole('alert')).textContent).toContain('Gone.')
  expect(screen.getByRole('link', { name: 'octo/shop' })).toBeTruthy()
})

test.each([
  [[], 'Install the app at GitHub'],
  [[repository()], 'Install the app for another repository'],
])('the app can be installed from here, if its address is known', async (repositories, name) => {
  for (const github_app_slug of ['our-app', null]) {
    fakeApi({
      'GET /api/v1/me': ok(me({ github_app_slug })),
      'GET /api/v1/repos': ok(page({ repositories })),
    })
    const { unmount } = renderApp('/repositories')
    await screen.findByText(repositories.length ? 'octo/shop' : 'No repositories yet')
    expect(screen.queryByRole('link', { name })?.getAttribute('href')).toBe(
      github_app_slug === null
        ? undefined
        : 'https://github.com/apps/our-app/installations/new',
    )
    unmount()
  }
})

test('no repositories at all is not the same as none confirmed', async () => {
  const none = { repositories: [] }
  fakeApi({ [ME]: ok(me()), [REPOS]: ok(page(none)) })
  const first = renderApp('/repositories')
  expect(await screen.findByText('No repositories yet')).toBeTruthy()
  first.unmount()

  fakeApi({ [ME]: ok(me()), [REPOS]: ok(page({ ...none, access_is_fresh: false })) })
  renderApp('/repositories')
  expect(await screen.findByText(/has not confirmed your access lately/)).toBeTruthy()
})

test('right after the sign-in the list fills by itself', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const waiting = { repositories: [], access_is_fresh: false, access_synced_at: null }
  const api = fakeApi({ [ME]: ok(me()), [REPOS]: [ok(page(waiting)), ok(page())] })
  renderApp('/repositories')
  expect(await screen.findByText(/is asking GitHub/)).toBeTruthy()

  await act(() => vi.advanceTimersByTimeAsync(3_100))
  expect(await screen.findByRole('link', { name: 'octo/shop' })).toBeTruthy()

  await act(() => vi.advanceTimersByTimeAsync(20_000))
  expect(api.of(REPOS)).toHaveLength(2)
})

test('it does not ask for ever', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const waiting = page({ repositories: [], access_is_fresh: false })
  const api = fakeApi({ [ME]: ok(me()), [REPOS]: ok(waiting) })
  renderApp('/repositories')
  await screen.findByText('Your repositories are not confirmed yet')

  await act(() => vi.advanceTimersByTimeAsync(120_000))
  expect(api.of(REPOS)).toHaveLength(10)
})

// --- When it goes wrong -------------------------------------------------------------

test('too many requests: the button waits as long as the API says', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const api = fakeApi({
    [ME]: ok(me()),
    [REPOS]: [fails(429, 'rate_limited', 'x', { 'Retry-After': '3' }), ok(page())],
  })
  renderApp('/repositories')

  const button = await screen.findByRole('button', { name: /Try again in 3 s/ })
  expect(button).toHaveProperty('disabled', true)
  expect(screen.getByRole('alert').textContent).toContain('too many requests')
  await act(() => vi.advanceTimersByTimeAsync(4_000))
  // It is for the reader to decide.
  expect(api.of(REPOS)).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }))

  expect(await screen.findByRole('link', { name: 'octo/shop' })).toBeTruthy()
})

test('a mistake at the server is tried once more and then shown', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const api = fakeApi({ [ME]: ok(me()), [REPOS]: fails(500, 'internal_error') })
  renderApp('/repositories')
  await waitFor(() => expect(api.of(REPOS)).toHaveLength(1))
  await act(() => vi.advanceTimersByTimeAsync(5_000))

  expect((await screen.findByRole('alert')).textContent).toContain('not your fault')
  expect(api.of(REPOS)).toHaveLength(2)
})

test('if nobody can say who is signed in, nobody is sent away', async () => {
  fakeApi({
    [ME]: [
      fails(503, 'service_unavailable', 'Not now.', { 'Retry-After': '120' }),
      ok(me()),
    ],
  })
  renderApp('/overview')
  expect((await screen.findByRole('alert')).textContent).toContain('Not now.')
  expect(screen.getByRole('button', { name: 'Try again in 2 minutes' })).toBeTruthy()
})

test('a session that ends leads to the sign-in and leaves nothing behind', async () => {
  fakeApi({ [ME]: ok(me()), [REPOS]: fails(401, 'unauthorized') })
  renderApp('/repositories')

  expect(await screen.findByRole('link', { name: 'Continue with GitHub' })).toBeTruthy()
  expect(screen.queryByText('octo')).toBeNull()
})

test('a mistake in the page itself is not an empty page', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => undefined)
  fakeApi({ [ME]: ok(me()), [REPOS]: ok({ pages: 'something else' }) })
  renderApp('/repositories')
  expect(await screen.findByRole('heading', { name: 'Something went wrong' })).toBeTruthy()
  vi.restoreAllMocks()
})

// --- Around the pages ---------------------------------------------------------------

test('to sign out is a change, and ends at the start page', async () => {
  const api = fakeApi({
    [ME]: ok(me()),
    [REPOS]: ok(page()),
    'POST /auth/logout': () => new Response(null, { status: 204 }),
  })
  renderApp('/repositories')
  await screen.findByRole('link', { name: 'octo/shop' })
  fireEvent.click(screen.getByRole('button', { name: 'Sign out' }))

  expect(await screen.findByRole('heading', { name: /AI reviews for your/ })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Sign out' })).toBeNull()
  const [call] = api.of('POST /auth/logout')
  expect(call!.init.headers).toMatchObject({ 'X-CSRF-Token': CSRF })
  expect(api.of(ME)).toHaveLength(1)
})

test('a sign-out that failed says so: one is still signed in', async () => {
  fakeApi({
    [ME]: ok(me()),
    [REPOS]: ok(page()),
    'POST /auth/logout': fails(403, 'csrf_failed'),
  })
  renderApp('/overview')
  fireEvent.click(await screen.findByRole('button', { name: 'Sign out' }))
  expect((await screen.findByRole('alert')).textContent).toContain('try once more')
  expect(screen.getByRole('button', { name: 'Sign out' })).toBeTruthy()
})

test('after a change of page the heading has the focus', async () => {
  fakeApi({ [ME]: ok(me()), [REPOS]: ok(page()) })
  renderApp('/overview')
  const first = await screen.findByRole('heading', { level: 1 })
  expect(document.activeElement).not.toBe(first)

  fireEvent.click(screen.getByRole('link', { name: 'Repositories' }))

  const heading = await screen.findByRole('heading', { level: 1, name: 'Repositories' })
  await waitFor(() => expect(document.activeElement).toBe(heading))
  expect(screen.getByRole('link', { name: 'Repositories' }).getAttribute('aria-current')).toBe(
    'page',
  )
  expect(document.title).toBe('Repositories - CodeSage')
})

test('the first link skips what is the same on every page', () => {
  fakeApi({ [ME]: NOBODY })
  renderApp('/')
  const [first] = screen.getAllByRole('link')
  expect(first!.getAttribute('href')).toBe('#content')
  expect(screen.getByRole('main').id).toBe('content')
})

import { expect, test, vi } from 'vitest'

import { ApiError, change, get } from './client'

function answers(response: Response | Error | DOMException) {
  const asked: [string, RequestInit][] = []
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    asked.push([path, init])
    if (!(response instanceof Response)) {
      throw response
    }
    return response
  })
  return asked
}

async function errorOf(response: Response | Error): Promise<ApiError> {
  answers(response)
  const error = await get('/api/v1/me').catch((caught: unknown) => caught)
  expect(error).toBeInstanceOf(ApiError)
  return error as ApiError
}

test('a question is sent to our own address with the cookie', async () => {
  const asked = answers(Response.json({ a: 1 }))

  expect(await get('/api/v1/me')).toEqual({ a: 1 })

  expect(asked).toEqual([
    [
      '/api/v1/me',
      expect.objectContaining({
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: { Accept: 'application/json' },
      }),
    ],
  ])
})

test('a change has the CSRF token, and JSON only if there is something to say', async () => {
  const asked = answers(new Response(null, { status: 204 }))

  expect(await change('DELETE', '/x', 'token')).toBeUndefined()
  await change('PUT', '/x', 'token', { enabled: false })

  expect(asked.map(([, init]) => [init.method, init.headers, init.body])).toEqual([
    ['DELETE', { Accept: 'application/json', 'X-CSRF-Token': 'token' }, undefined],
    [
      'PUT',
      {
        Accept: 'application/json',
        'X-CSRF-Token': 'token',
        'Content-Type': 'application/json',
      },
      '{"enabled":false}',
    ],
  ])
})

test('an error of the API keeps its code, its words and the wait', async () => {
  const error = await errorOf(
    Response.json(
      { error: { code: 'rate_limited', message: 'Slow down.' } },
      { status: 429, headers: { 'Retry-After': '12' } },
    ),
  )
  expect(error).toMatchObject({
    status: 429,
    code: 'rate_limited',
    message: 'Slow down.',
    retryAfterSeconds: 12,
  })
})

test.each([
  ['0', 1],
  ['999999', 3600],
  ['Wed, 21 Oct 2026 07:28:00 GMT', null],
  ['-5', null],
  ['1e3', null],
])('a wait of "%s" is %s', async (value, seconds) => {
  const error = await errorOf(
    new Response('', { status: 503, headers: { 'Retry-After': value } }),
  )
  expect(error.retryAfterSeconds).toBe(seconds)
})

test.each(['<html>Bad gateway</html>', 'null', '[]', '{"error":5}', '{"error":{"code":1}}'])(
  'an error that is not from the API is still one: %s',
  async (body) => {
    const error = await errorOf(new Response(body, { status: 502 }))
    expect(error).toMatchObject({ status: 502, code: 'http_error' })
  },
)

test('no answer at all has the status 0', async () => {
  expect(await errorOf(new TypeError('failed to fetch'))).toMatchObject({
    status: 0,
    code: 'no_answer',
  })
})

test('an answer that is no JSON is an error', async () => {
  expect(await errorOf(new Response('<html>'))).toMatchObject({ code: 'unreadable' })
})

test('a question that was called off is not reported as an error of the network', async () => {
  const stop = new AbortController()
  stop.abort()
  const reason = new DOMException('stopped', 'AbortError')
  answers(reason)
  await expect(get('/x', { signal: stop.signal })).rejects.toBe(reason)
})

/** The only place that talks to the API: same address, session cookie, CSRF header,
    one kind of error. Nothing it gets is written to the storage of the browser. */

/** The longest wait the API asks for (MAX_RETRY_AFTER_SECONDS). */
const MAX_RETRY_AFTER_SECONDS = 3600

export class ApiError extends Error {
  constructor(
    /** 0: there was no answer at all. */
    readonly status: number,
    /** The fixed word of the API for this error, such as "consent_required". */
    readonly code: string,
    message: string,
    readonly retryAfterSeconds: number | null = null,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

interface Options {
  signal?: AbortSignal
}

export async function get<T>(path: string, options: Options = {}): Promise<T> {
  return (await send('GET', path, { signal: options.signal ?? null })) as T
}

/** `csrfToken`: of the session (`Me.csrf_token`). Without it the API refuses. */
export async function change<T>(
  method: 'POST' | 'PUT' | 'DELETE',
  path: string,
  csrfToken: string,
  body?: unknown,
): Promise<T> {
  const headers: Record<string, string> = { 'X-CSRF-Token': csrfToken }
  if (body === undefined) {
    return (await send(method, path, { headers })) as T
  }
  headers['Content-Type'] = 'application/json'
  return (await send(method, path, { headers, body: JSON.stringify(body) })) as T
}

async function send(
  method: string,
  path: string,
  init: RequestInit & { headers?: Record<string, string> },
): Promise<unknown> {
  let response: Response
  try {
    response = await fetch(path, {
      ...init,
      method,
      headers: { Accept: 'application/json', ...init.headers },
      credentials: 'same-origin',
      cache: 'no-store',
      // The API redirects nowhere. Whoever does is somebody else.
      redirect: 'error',
    })
  } catch (error) {
    if (init.signal?.aborted) {
      throw error
    }
    throw new ApiError(0, 'no_answer', 'CodeSage could not be reached.')
  }
  if (!response.ok) {
    throw await errorOf(response)
  }
  if (response.status === 204) {
    return undefined
  }
  try {
    return await response.json()
  } catch {
    throw new ApiError(response.status, 'unreadable', 'The answer was not readable.')
  }
}

async function errorOf(response: Response): Promise<ApiError> {
  let code = 'http_error'
  let message = 'The request did not work.'
  try {
    const body = (await response.json()) as {
      error?: { code?: unknown; message?: unknown }
    } | null
    if (typeof body?.error?.code === 'string') {
      code = body.error.code
    }
    if (typeof body?.error?.message === 'string') {
      message = body.error.message
    }
  } catch {
    // Not from the API, but from something in front of it. The status says enough.
  }
  return new ApiError(
    response.status,
    code,
    message,
    retryAfter(response.headers.get('Retry-After')),
  )
}

function retryAfter(value: string | null): number | null {
  if (value === null || !/^\d{1,9}$/.test(value)) {
    return null
  }
  return Math.min(Math.max(Number(value), 1), MAX_RETRY_AFTER_SECONDS)
}

import { render } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { vi } from 'vitest'

import { createQueryClient } from '../api/queries'
import type {
  ConsentState,
  ConsentText,
  Finding,
  GeneratedTest,
  Me,
  ModelCall,
  OwnUsage,
  Repository,
  RepositoryPage,
  Run,
  RunPage,
  TestAttempt,
  ToolCall,
} from '../api/types'
import App from '../App'

// --- What the API would say ---------------------------------------------------------

export const CSRF = 'csrf-of-this-session'

export function me(changes: Partial<Me> = {}): Me {
  return {
    user: {
      id: 1,
      github_user_id: 99,
      login: 'octo',
      name: 'Octo Cat',
      avatar_url: 'https://elsewhere.test/picture.png',
    },
    session: { expires_at: '2027-02-01T10:00:00Z' },
    csrf_token: CSRF,
    access_synced_at: '2027-01-01T10:00:00Z',
    is_admin: false,
    github_app_slug: null,
    ...changes,
  }
}

export function repository(changes: Partial<Repository> = {}): Repository {
  return {
    id: 7,
    github_repository_id: 700,
    full_name: 'octo/shop',
    private: true,
    permission: 'admin',
    reviews_enabled: false,
    ...changes,
  }
}

export function page(changes: Partial<RepositoryPage> = {}): RepositoryPage {
  return {
    repositories: [repository()],
    next_after: null,
    access_synced_at: '2027-01-01T10:00:00Z',
    access_is_fresh: true,
    ...changes,
  }
}

export function consent(changes: Partial<ConsentState> = {}): ConsentState {
  return {
    repository_id: 7,
    active: false,
    current_text_version: 'v1',
    granted_at: null,
    granted_by_you: false,
    reviews_enabled: false,
    can_change: true,
    ...changes,
  }
}

export function consentText(changes: Partial<ConsentText> = {}): ConsentText {
  return {
    version: 'v1',
    title: 'Allow AI reviews for this repository',
    body: 'First part.\n\nCodeSage does this:\n\n- It sends code.\n- It writes comments.\n\n<b>Last</b> part.',
    ...changes,
  }
}

export function run(changes: Partial<Run> = {}): Run {
  return {
    id: 1,
    pull_request_number: 12,
    status: 'completed',
    end_reason: null,
    created_at: '2027-01-01T10:00:00Z',
    started_at: null,
    finished_at: null,
    head_sha: null,
    base_sha: null,
    files_reviewed: null,
    files_left_out: null,
    ...changes,
  }
}

export function runPage(changes: Partial<RunPage> = {}): RunPage {
  return { runs: [run()], next_before: null, ...changes }
}

export function finding(changes: Partial<Finding> = {}): Finding {
  return {
    id: 1,
    path: 'src/app.py',
    line: 3,
    end_line: 4,
    severity: 'high',
    category: 'bug',
    source: 'model',
    confidence: 0.75,
    rule: null,
    title: 'A wrong sign',
    message: 'This adds.\nIt should subtract.',
    suggestion: 'total = a - b',
    snippet: 'total = a + b',
    code_purged_at: null,
    ...changes,
  }
}

export function toolCall(changes: Partial<ToolCall> = {}): ToolCall {
  return {
    id: 1,
    step: 1,
    tool: 'read_file',
    outcome: 'ok',
    path: 'src/app.py',
    line_start: 1,
    line_end: 60,
    duration_ms: 12,
    created_at: '2027-01-01T10:01:00Z',
    ...changes,
  }
}

export function generatedTest(changes: Partial<GeneratedTest> = {}): GeneratedTest {
  return {
    id: 1,
    path: 'src/app.py',
    name: 'Shop.total',
    line: 3,
    status: 'generated',
    reason: null,
    code: 'def test_total() -> None:\n    assert <b>1</b>',
    code_purged_at: null,
    attempts: [],
    ...changes,
  }
}

export function attempt(changes: Partial<TestAttempt> = {}): TestAttempt {
  return {
    attempt: 1,
    outcome: 'kept',
    reason: 'passed',
    limit_hit: null,
    duration_ms: 1200,
    install_ms: null,
    created_at: '2027-01-01T10:04:00Z',
    finished_at: '2027-01-01T10:05:00Z',
    output: null,
    code: null,
    purged_at: null,
    ...changes,
  }
}

export function modelCall(changes: Partial<ModelCall> = {}): ModelCall {
  return {
    at: '2027-01-01T10:01:00Z',
    simulated: false,
    outcome: 'answered',
    task: 'review',
    model: 'gpt-6-luna',
    reasoning_effort: 'low',
    duration_ms: 4000,
    input_tokens: 12000,
    cached_input_tokens: 0,
    output_tokens: 800,
    cost_usd: '0.00123000',
    cost_is_exact: true,
    ...changes,
  }
}

export function ownUsage(changes: Partial<OwnUsage> = {}): OwnUsage {
  return {
    account_login: 'octo',
    reviews_today: 2,
    reviews_per_day: 10,
    reviews_this_month: 30,
    reviews_per_month: 30,
    spent_usd: '0.12345678',
    reserved_usd: '0',
    limit_usd: '0.50000000',
    day_ends_at: '2027-01-02T00:00:00Z',
    month_ends_at: '2027-02-01T00:00:00Z',
    ...changes,
  }
}

// --- The API ------------------------------------------------------------------------

type Answer = () => Response | Promise<Response>

export function ok(body: unknown): Answer {
  return () => Response.json(body)
}

export function fails(
  status: number,
  code: string,
  message = `message of ${code}`,
  headers: Record<string, string> = {},
): Answer {
  return () => Response.json({ error: { code, message } }, { status, headers })
}

/** `fetch` for one test. The keys are "METHOD /path". Of a list each request takes one
    answer, and the last one stays. What is not there fails the test. */
export function fakeApi(routes: Record<string, Answer | Answer[]>) {
  const asked: { route: string; init: RequestInit }[] = []
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    const route = `${init.method} ${path}`
    asked.push({ route, init })
    const answer = routes[route]
    if (answer === undefined) {
      throw new Error(`not in this test: ${route}`)
    }
    if (typeof answer === 'function') {
      return answer()
    }
    const next = answer.length > 1 ? answer.shift() : answer[0]
    return next!()
  })
  return {
    asked,
    /** The requests of one route. */
    of: (route: string) => asked.filter((one) => one.route === route),
  }
}

export function renderApp(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App client={createQueryClient()} />
    </MemoryRouter>,
  )
}

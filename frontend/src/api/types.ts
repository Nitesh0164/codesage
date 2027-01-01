// What the API answers. The source are the response models in
// backend/src/app/api/routes/{me,repos,consent,runs,usage}.py.

export type Permission = 'read' | 'triage' | 'write' | 'maintain' | 'admin'

export interface Me {
  user: {
    id: number
    github_user_id: number
    login: string
    name: string | null
    avatar_url: string | null
  }
  session: { expires_at: string }
  /** Goes back as X-CSRF-Token with every request that changes something. */
  csrf_token: string
  /** null until the repositories were asked from GitHub for the first time. */
  access_synced_at: string | null
  /** Only says whether to show the admin menu. It allows nothing. */
  is_admin: boolean
  /** In the address of the GitHub App. null: not configured. */
  github_app_slug: string | null
}

export interface Repository {
  id: number
  github_repository_id: number
  full_name: string
  private: boolean
  permission: Permission
  reviews_enabled: boolean
}

export interface RepositoryPage {
  repositories: Repository[]
  /** Send as `after` for the next page. null: this is the last one. */
  next_after: number | null
  access_synced_at: string | null
  /** false: the list is empty because GitHub has not confirmed it lately. */
  access_is_fresh: boolean
}

export interface ConsentText {
  version: string
  title: string
  /** Plain text. Paragraphs are separated by an empty line, "- " starts an item. */
  body: string
}

export interface ConsentState {
  repository_id: number
  /** There is a consent for the current text that counts. */
  active: boolean
  current_text_version: string
  granted_at: string | null
  granted_by_you: boolean
  /** Switched on AND `active`. */
  reviews_enabled: boolean
  /** The stored permission is admin. GitHub is asked again when it matters. */
  can_change: boolean
}

// The words of backend/src/app/models/review_run.py. A test compares them with that
// file, so a new one there is noticed here.
export type RunStatus =
  | 'skipped_no_consent'
  | 'skipped_reviews_off'
  | 'quota_blocked'
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'superseded'
  | 'not_reviewed'

export type RunEnd =
  | 'not_authorized'
  | 'too_old'
  | 'pull_request_closed'
  | 'already_reviewed'
  | 'too_large'
  | 'nothing_to_review'
  | 'ai_off'
  | 'github_unavailable'
  | 'github_refused'
  | 'kept_changing'
  | 'timed_out'
  | 'internal_error'
  | 'interrupted'
  | 'no_reviewer'
  | 'ai_unavailable'
  | 'ai_failed'
  | 'not_published'

/** One pull request event, and what became of it. */
export interface Run {
  id: number
  pull_request_number: number
  status: RunStatus
  end_reason: RunEnd | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  /** The commits that were compared. */
  head_sha: string | null
  base_sha: string | null
  /** Both or none. */
  files_reviewed: number | null
  files_left_out: number | null
}

export interface RunPage {
  runs: Run[]
  /** Send as `before` for older ones. null: these were the last. */
  next_before: number | null
}

/** The words of backend/src/app/review/findings.py, compared by a test. */
export type Severity = 'critical' | 'high' | 'medium' | 'low'
export type Category = 'bug' | 'security' | 'performance' | 'maintainability'
export type FindingSource = 'model' | 'ruff' | 'bandit'

/** Every text and path in here comes from a repository or from a model. It is shown,
    and never anything else. */
export interface Finding {
  id: number
  path: string
  line: number
  end_line: number
  severity: Severity
  category: Category
  source: FindingSource
  /** From 0 to 1. */
  confidence: number
  rule: string | null
  title: string | null
  message: string | null
  suggestion: string | null
  /** At most 5 lines. */
  snippet: string | null
  /** When the four texts above were deleted. */
  code_purged_at: string | null
}

// backend/src/app/models/tool_call.py
export type ToolName =
  | 'get_diff'
  | 'read_file'
  | 'search_repo'
  | 'run_linter'
  | 'run_security_scan'
  | 'unknown'
export type ToolOutcome = 'ok' | 'refused' | 'failed' | 'timed_out'

/** What the model looked at. What it saw is stored nowhere. */
export interface ToolCall {
  id: number
  step: number
  tool: ToolName
  outcome: ToolOutcome
  path: string | null
  line_start: number | null
  line_end: number | null
  duration_ms: number
  created_at: string
}

// backend/src/app/models/usage_ledger.py
export type CallTask = 'review' | 'tests'
export type CallOutcome =
  | 'answered'
  | 'truncated'
  | 'http_error'
  | 'timeout'
  | 'connection_lost'
  | 'never_connected'
  | 'unusable'

/** One question to the model. */
export interface ModelCall {
  at: string
  /** No model was asked, and nothing was spent. */
  simulated: boolean
  /** null: still under way, or nobody wrote down how it went. */
  outcome: CallOutcome | null
  task: CallTask | null
  model: string | null
  reasoning_effort: string | null
  duration_ms: number | null
  /** null: not known. */
  input_tokens: number | null
  cached_input_tokens: number | null
  output_tokens: number | null
  /** An exact amount as text. null: under way. */
  cost_usd: string | null
  /** false: nobody knows the real cost, so the most it can be was counted. */
  cost_is_exact: boolean
}

export interface RunUsage {
  calls: ModelCall[]
  total_usd: string
  /** false: a call is still under way. */
  total_is_final: boolean
}

// backend/src/app/models/generated_test.py
export type NoTestReason =
  | 'no_room'
  | 'no_answer'
  | 'not_asked'
  | 'simulated'
  | 'unusable'
  | 'declined'
  | 'rejected'

// backend/src/app/models/sandbox_execution.py
export type SandboxOutcome =
  | 'started'
  | 'interrupted'
  | 'repaired'
  | 'kept'
  | 'regression_candidate'
  | 'discarded'

export type SandboxReason =
  | 'passed'
  | 'expectation_not_met'
  | 'code_crashed'
  | 'test_broken'
  | 'missing_in_sandbox'
  | 'timed_out'
  | 'out_of_memory'
  | 'odd_report'
  | 'packages_failed'
  | 'not_runnable'
  | 'not_repaired'
  | 'not_allowed'
  | 'engine_failed'
  | 'no_source'

/** One time that a test was run. */
export interface TestAttempt {
  /** 2: after the one repair. */
  attempt: number
  outcome: SandboxOutcome
  /** null: it has not ended, or nobody knows how. */
  reason: SandboxReason | null
  limit_hit: 'time' | 'memory' | null
  duration_ms: number | null
  /** Fetching the packages, once for all tests. */
  install_ms: number | null
  created_at: string
  finished_at: string | null
  /** What pytest said about what failed. */
  output: string | null
  /** The repaired test, of attempt 2 only. */
  code: string | null
  /** When `output` and `code` were deleted. */
  purged_at: string | null
}

/** What the AI wrote for one function. */
export interface GeneratedTest {
  id: number
  path: string
  name: string
  line: number
  status: 'generated' | 'not_generated'
  reason: NoTestReason | null
  code: string | null
  code_purged_at: string | null
  /** Empty: it was not run. */
  attempts: TestAttempt[]
}

export interface RunTests {
  tests: GeneratedTest[]
  /** As it is now. How it was at the time of the review is stored nowhere. */
  writing_enabled: boolean
}

/** What the GitHub account of the signed-in user has used (routes/usage.py). */
export interface OwnUsage {
  account_login: string
  reviews_today: number
  reviews_per_day: number
  reviews_this_month: number
  reviews_per_month: number
  spent_usd: string
  /** What calls under way can still cost at most. */
  reserved_usd: string
  limit_usd: string
  day_ends_at: string
  month_ends_at: string
}

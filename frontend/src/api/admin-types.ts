// What the administrator routes answer. The source are the response models in
// backend/src/app/api/routes/admin.py. Every amount is an exact text in US dollars.

export interface AdminSettings {
  ai_enabled: boolean
  emergency_stop: {
    on: boolean
    /** Goes back as it is, to lift this stop and no newer one. */
    stopped_at: string | null
    reason: string | null
  }
  sandbox_enabled: boolean
  /** Whether somebody who has never signed in gets in. */
  signups_enabled: boolean
  /** From the environment of the server. Nothing here changes it. */
  openai_live: boolean
  model: string
  reasoning_effort_review: string
  reasoning_effort_tests: string
  /** Per million tokens. null: no price in force, so no call is possible. */
  price: {
    id: number
    effective_from: string
    input_usd: string
    cached_input_usd: string
    cache_write_usd: string
    output_usd: string
    covers_longest_call: boolean
  } | null
}

export interface Spending {
  starts_on: string
  limit_usd: string
  spent_usd: string
  reserved_usd: string
  /** Never below zero. */
  left_usd: string
}

export interface AdminBudget {
  day: Spending
  month: Spending
  /** What the next day and month begin with. */
  defaults: { day_usd: string; month_usd: string; account_month_usd: string }
}

export interface Reservation {
  id: number
  review_run_id: number | null
  /** reserved: not sent yet. dispatched: sent, and the cost is not known yet. */
  status: string
  reserved_usd: string
  created_at: string
  expires_at: string
}

/** One GitHub account. */
export interface Account {
  github_account_id: number
  account_login: string
  quota: {
    reviews_per_day: number
    reviews_per_month: number
    /** Nothing was set for this account. */
    is_default: boolean
  }
  reviews_today: number
  reviews_this_month: number
  budget_month: Spending
}

export interface SandboxApproval {
  id: number
  full_name: string
  private: boolean
  account_login: string
}

export interface AdminRepository {
  id: number
  github_repository_id: number
  full_name: string
  private: boolean
  reviews_enabled: boolean
  sandbox_approved: boolean
  removed: boolean
  installation_id: number
  account_login: string
  installation_suspended: boolean
  installation_uninstalled: boolean
}

export interface AdminUser {
  id: number
  login: string
  created_at: string
  last_sign_in_at: string
}

export interface AuditEntry {
  id: number
  occurred_at: string
  actor_user_id: number
  actor_github_user_id: number
  action: string
  method: string
  route: string
  target_type: string | null
  target_id: number | null
  request_id: string
  /** Both for a change that was made, none for a request. */
  old_value: string | null
  new_value: string | null
}

interface After {
  next_after: number | null
}

/** The lists that come in pages, by the last part of their address. */
export interface AdminPages {
  reservations: After & { reservations: Reservation[] }
  accounts: After & { accounts: Account[] }
  'sandbox-approvals': After & { repositories: SandboxApproval[] }
  repositories: After & { repositories: AdminRepository[] }
  users: After & { users: AdminUser[] }
  'audit-log': { entries: AuditEntry[]; next_before: number | null }
}

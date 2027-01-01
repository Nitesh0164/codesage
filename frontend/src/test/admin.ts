import type {
  Account,
  AdminBudget,
  AdminPages,
  AdminRepository,
  AdminSettings,
  AuditEntry,
  Spending,
} from '../api/admin-types'
import { fakeApi, me, ok, renderApp } from './api'

// --- What the administrator routes would say --------------------------------------------

export const ADMIN = '/api/v1/admin'
export const STOPPED_AT = '2027-01-01T10:00:00.123456Z'

export const STOPPED = {
  on: true,
  stopped_at: STOPPED_AT,
  reason: 'switched on by an administrator',
}

export function settings(changes: Partial<AdminSettings> = {}): AdminSettings {
  return {
    ai_enabled: false,
    emergency_stop: { on: false, stopped_at: null, reason: null },
    sandbox_enabled: false,
    signups_enabled: true,
    openai_live: false,
    model: 'gpt-6-luna',
    reasoning_effort_review: 'low',
    reasoning_effort_tests: 'medium',
    price: {
      id: 1,
      effective_from: '2027-01-01T10:00:00Z',
      input_usd: '0.250000',
      cached_input_usd: '0.025000',
      cache_write_usd: '0.300000',
      output_usd: '2.000000',
      covers_longest_call: true,
    },
    ...changes,
  }
}

export function spending(changes: Partial<Spending> = {}): Spending {
  return {
    starts_on: '2027-01-01',
    limit_usd: '0.40000000',
    spent_usd: '0.10000001',
    reserved_usd: '0.01100000',
    left_usd: '0.28899999',
    ...changes,
  }
}

export function budget(changes: Partial<AdminBudget> = {}): AdminBudget {
  return {
    day: spending(),
    month: spending({ limit_usd: '4.00000000', left_usd: '3.88899999' }),
    defaults: {
      day_usd: '0.40000000',
      month_usd: '4.00000000',
      account_month_usd: '0.50000000',
    },
    ...changes,
  }
}

export function account(changes: Partial<Account> = {}): Account {
  return {
    github_account_id: 9001,
    account_login: 'octo',
    quota: { reviews_per_day: 10, reviews_per_month: 30, is_default: true },
    reviews_today: 2,
    reviews_this_month: 12,
    budget_month: spending({ limit_usd: '0.50000000' }),
    ...changes,
  }
}

export function adminRepository(changes: Partial<AdminRepository> = {}): AdminRepository {
  return {
    id: 7,
    github_repository_id: 700,
    full_name: 'octo/shop',
    private: true,
    reviews_enabled: true,
    sandbox_approved: false,
    removed: false,
    installation_id: 1,
    account_login: 'octo',
    installation_suspended: false,
    installation_uninstalled: false,
    ...changes,
  }
}

export function entry(changes: Partial<AuditEntry> = {}): AuditEntry {
  return {
    id: 1,
    occurred_at: '2027-01-01T10:00:00Z',
    actor_user_id: 3,
    actor_github_user_id: 99,
    action: 'admin.budget.read',
    method: 'GET',
    route: '/api/v1/admin/budget',
    target_type: null,
    target_id: null,
    request_id: 'request-0001',
    old_value: null,
    new_value: null,
    ...changes,
  }
}

const EMPTY: AdminPages = {
  reservations: { reservations: [], next_after: null },
  accounts: { accounts: [account()], next_after: null },
  'sandbox-approvals': { repositories: [], next_after: null },
  repositories: { repositories: [adminRepository()], next_after: null },
  users: { users: [], next_after: null },
  'audit-log': { entries: [], next_before: null },
}

/** An administrator opens a page. What `routes` does not say is as above. */
export function openAdmin(path: string, routes: Parameters<typeof fakeApi>[0] = {}) {
  const api = fakeApi({
    'GET /api/v1/me': ok(me({ is_admin: true })),
    [`GET ${ADMIN}/settings`]: ok(settings()),
    [`GET ${ADMIN}/budget`]: ok(budget()),
    ...Object.fromEntries(
      Object.entries(EMPTY).map(([name, page]) => [`GET ${ADMIN}/${name}`, ok(page)]),
    ),
    [`GET ${ADMIN}/audit-log?changes_only=true`]: ok(EMPTY['audit-log']),
    ...routes,
  })
  renderApp(path)
  return api
}

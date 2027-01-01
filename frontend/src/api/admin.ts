import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
} from '@tanstack/react-query'

import { ApiError, change, get } from './client'
import type { Account, AdminBudget, AdminPages, AdminSettings } from './admin-types'
import type { Me } from './types'
import { useUser } from './user'

const ADMIN = '/api/v1/admin'

// Every question to these routes is an entry in the audit log. So nothing here asks by
// itself every few seconds: there is a button instead.

function useOne<T>(name: string) {
  const { user } = useUser()
  return useQuery({
    queryKey: ['admin', user.id, name],
    queryFn: ({ signal }) => get<T>(`${ADMIN}/${name}`, { signal }),
  })
}

export const useAdminSettings = () => useOne<AdminSettings>('settings')
export const useAdminBudget = () => useOne<AdminBudget>('budget')

/** `filter`: more of the query, such as `changes_only=true`. */
export function useAdminPages<Name extends keyof AdminPages>(name: Name, filter?: string) {
  const { user } = useUser()
  // The audit log goes back in time, everything else forward.
  const cursor = name === 'audit-log' ? 'before' : 'after'
  return useInfiniteQuery({
    queryKey: ['admin', user.id, name, ...(filter ? [filter] : [])],
    queryFn: ({ pageParam, signal }) => {
      const query = [
        ...(filter ? [filter] : []),
        ...(pageParam === null ? [] : [`${cursor}=${encodeURIComponent(pageParam)}`]),
      ].join('&')
      return get<AdminPages[Name]>(`${ADMIN}/${name}${query && `?${query}`}`, { signal })
    },
    initialPageParam: null as number | null,
    getNextPageParam: (page) =>
      'next_before' in page ? page.next_before : page.next_after,
    // Would ask for every page again.
    refetchOnWindowFocus: false,
  })
}

export type AdminChange =
  | { kind: 'switch'; name: 'ai' | 'sandbox' | 'signups'; on: boolean }
  | { kind: 'stop' }
  | { kind: 'lift'; stoppedAt: string }
  | { kind: 'limit'; period: 'day' | 'month'; limitUsd: string }
  | { kind: 'account-limit'; accountId: number; limitUsd: string }
  | { kind: 'quota'; accountId: number; perDay: number; perMonth: number }
  | { kind: 'approval'; repositoryId: number; approved: boolean }

/** Asks for the change, and gives back how the new state gets into what is shown. */
async function send(wanted: AdminChange, csrf: string): Promise<Update> {
  switch (wanted.kind) {
    case 'switch':
      return settings(
        await change('PUT', `${ADMIN}/switches/${wanted.name}`, csrf, { on: wanted.on }),
      )
    case 'stop':
      return settings(await change('POST', `${ADMIN}/emergency-stop`, csrf))
    case 'lift':
      return settings(
        await change('POST', `${ADMIN}/emergency-stop/lift`, csrf, {
          stopped_at: wanted.stoppedAt,
        }),
      )
    case 'limit':
      return budget(
        await change('PUT', `${ADMIN}/budget/${wanted.period}`, csrf, {
          limit_usd: wanted.limitUsd,
        }),
      )
    case 'account-limit':
      return account(
        await change('PUT', `${ADMIN}/accounts/${wanted.accountId}/budget`, csrf, {
          limit_usd: wanted.limitUsd,
        }),
      )
    case 'quota':
      return account(
        await change('PUT', `${ADMIN}/accounts/${wanted.accountId}/quota`, csrf, {
          reviews_per_day: wanted.perDay,
          reviews_per_month: wanted.perMonth,
        }),
      )
    case 'approval': {
      await change(
        'PUT',
        `${ADMIN}/repositories/${wanted.repositoryId}/sandbox-approval`,
        csrf,
        { approved: wanted.approved },
      )
      return { names: ['sandbox-approvals', 'repositories'] }
    }
  }
}

interface Update {
  names: string[]
  /** What is shown next, from what was shown. Without it the API is asked again. */
  next?: (before: unknown) => unknown
}

const settings = (now: AdminSettings): Update => ({ names: ['settings'], next: () => now })
const budget = (now: AdminBudget): Update => ({ names: ['budget'], next: () => now })
const account = (now: Account): Update => ({
  names: ['accounts'],
  next: (before) => withAccount(before as Accounts | undefined, now),
})

type Accounts = InfiniteData<AdminPages['accounts'], number | null>

function withAccount(before: Accounts | undefined, now: Account): Accounts | undefined {
  return (
    before && {
      ...before,
      pages: before.pages.map((page) => ({
        ...page,
        accounts: page.accounts.map((one) =>
          one.github_account_id === now.github_account_id ? now : one,
        ),
      })),
    }
  )
}

export function useAdminChange() {
  const client = useQueryClient()
  const me = useUser()
  return useMutation({
    mutationFn: async (wanted: AdminChange) => {
      try {
        return await send(wanted, me.csrf_token)
      } catch (error) {
        // Signed in again in another tab. Everything else asks the person to press once
        // more. The stop must work at the first time, and twice is the same as once.
        if (wanted.kind !== 'stop' || codeOf(error) !== 'csrf_failed') {
          throw error
        }
        return send(wanted, (await newMe(client)).csrf_token)
      }
    },
    // Without a connection it fails at once. The default would keep it and send it
    // later, when nobody expects it any more.
    networkMode: 'always',
    onSuccess: async ({ names, next }) => {
      for (const name of names) {
        const queryKey = ['admin', me.user.id, name]
        // An older answer that is still on its way must not overwrite this one.
        await client.cancelQueries({ queryKey })
        if (next) {
          client.setQueryData(queryKey, next)
        } else {
          void client.invalidateQueries({ queryKey })
        }
      }
      void client.invalidateQueries({ queryKey: ['admin', me.user.id, 'audit-log'] })
    },
    onError: (error) => {
      // Something is different from what is on the screen, or nobody knows whether the
      // change was made. So the truth is asked for.
      if (
        error instanceof ApiError &&
        ![401, 422, 429].includes(error.status) &&
        error.code !== 'csrf_failed'
      ) {
        void client.invalidateQueries({ queryKey: ['admin', me.user.id] })
      }
    },
  })
}

async function newMe(client: QueryClient): Promise<Me> {
  const me = await get<Me>('/api/v1/me')
  client.setQueryData(['me'], me)
  return me
}

function codeOf(error: unknown): string | null {
  return error instanceof ApiError ? error.code : null
}

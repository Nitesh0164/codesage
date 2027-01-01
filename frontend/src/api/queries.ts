import {
  MutationCache,
  QueryCache,
  QueryClient,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'

import { ApiError, change, get } from './client'
import { useUser } from './user'
import type {
  ConsentState,
  ConsentText,
  Finding,
  Me,
  OwnUsage,
  Repository,
  RepositoryPage,
  Run,
  RunPage,
  RunTests,
  RunUsage,
  ToolCall,
} from './types'

const ME = ['me'] as const

/** While GitHub is being asked for the repositories, right after the sign-in. */
const SYNC_POLL_MS = 3_000
const SYNC_POLLS = 10

/** While a review is open. Nobody is asked while the tab is hidden (the library stops
    by itself), and a question that failed is not repeated. */
const OPEN_RUN_POLL_MS = 15_000

export function isOpen(run: Run): boolean {
  return run.status === 'queued' || run.status === 'running'
}

export function createQueryClient(): QueryClient {
  const onError = (error: unknown) => {
    if (!(error instanceof ApiError)) {
      return
    }
    if (error.status === 401) {
      forgetUser(client)
    } else if (error.code === 'csrf_failed') {
      // Most likely signed in again in another tab. The next try has the new token.
      void client.invalidateQueries({ queryKey: ME })
    }
  }
  const client: QueryClient = new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        onError(error)
        if (
          query.queryKey[0] === 'admin' &&
          error instanceof ApiError &&
          error.code === 'not_found'
        ) {
          // The server says that this user is no administrator (any more).
          client.setQueryData<Me | null>(ME, (me) => me && { ...me, is_admin: false })
        }
      },
    }),
    mutationCache: new MutationCache({ onError }),
    defaultOptions: {
      queries: {
        staleTime: 30_000,
        // Only what another try can change. A 4xx will be the same again, and
        // after a 429 or with a Retry-After the reader decides when.
        retry: (failures, error) =>
          failures < 1 &&
          error instanceof ApiError &&
          (error.status === 0 || error.status >= 500) &&
          error.retryAfterSeconds === null,
      },
      // A change is never sent twice.
      mutations: { retry: false },
    },
  })
  return client
}

/** Signed out: also everything that was loaded for this user is gone. */
function forgetUser(client: QueryClient): void {
  // What is still on its way was asked for somebody who has left.
  void client.cancelQueries()
  client.setQueryData(ME, null)
  client.removeQueries({ predicate: (query) => query.queryKey[0] !== ME[0] })
}

/** Who is signed in. null: nobody. */
export function useMe() {
  return useQuery({
    queryKey: ME,
    queryFn: async ({ signal }): Promise<Me | null> => {
      try {
        return await get<Me>('/api/v1/me', { signal })
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          return null
        }
        throw error
      }
    },
  })
}

export function useSignOut() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (me: Me) => change<undefined>('POST', '/auth/logout', me.csrf_token),
    onSuccess: () => forgetUser(client),
  })
}

// The id of the user is part of every key: what one of them has loaded is never
// shown to the next one in the same browser.

export function useRepositories() {
  const { user } = useUser()
  return useInfiniteQuery({
    queryKey: ['repositories', user.id],
    queryFn: ({ pageParam, signal }) =>
      get<RepositoryPage>(
        pageParam === null
          ? '/api/v1/repos'
          : `/api/v1/repos?after=${encodeURIComponent(pageParam)}`,
        { signal },
      ),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next_after,
    refetchInterval: ({ state }) =>
      state.data?.pages[0]?.access_is_fresh === false &&
      state.dataUpdateCount < SYNC_POLLS
        ? SYNC_POLL_MS
        : false,
  })
}

export function useRepository(id: string) {
  const { user } = useUser()
  return useQuery({
    queryKey: ['repository', user.id, id],
    queryFn: ({ signal }) => get<Repository>(`/api/v1/repos/${id}`, { signal }),
  })
}

/** The pull requests of a repository, newest first. */
export function useRuns(id: string) {
  const { user } = useUser()
  return useInfiniteQuery({
    queryKey: ['runs', user.id, id],
    queryFn: ({ pageParam, signal }) =>
      get<RunPage>(
        pageParam === null
          ? `/api/v1/repos/${id}/runs`
          : `/api/v1/repos/${id}/runs?before=${encodeURIComponent(pageParam)}`,
        { signal },
      ),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next_before,
  })
}

export function useRun(id: string, runId: string) {
  const { user } = useUser()
  return useQuery({
    queryKey: ['run', user.id, id, runId],
    queryFn: ({ signal }) => get<Run>(`/api/v1/repos/${id}/runs/${runId}`, { signal }),
    refetchInterval: ({ state }) =>
      state.error === null && state.data !== undefined && isOpen(state.data)
        ? OPEN_RUN_POLL_MS
        : false,
    refetchIntervalInBackground: false,
  })
}

// What belongs to a run. Asked for when the run is over: until then it is not complete.

function useRunPart<T>(id: string, runId: string, part: string) {
  const { user } = useUser()
  return useQuery({
    queryKey: ['run-part', user.id, id, runId, part],
    queryFn: ({ signal }) =>
      get<T>(`/api/v1/repos/${id}/runs/${runId}/${part}`, { signal }),
  })
}

export const useFindings = (id: string, runId: string) =>
  useRunPart<{ findings: Finding[] }>(id, runId, 'findings')

export const useToolCalls = (id: string, runId: string) =>
  useRunPart<{ tool_calls: ToolCall[] }>(id, runId, 'tool-calls')

export const useRunUsage = (id: string, runId: string) =>
  useRunPart<RunUsage>(id, runId, 'usage')

/** The sandbox begins when the review is over, so a test can still be running. */
export function useRunTests(id: string, runId: string) {
  const { user } = useUser()
  return useQuery({
    queryKey: ['run-part', user.id, id, runId, 'tests'],
    queryFn: ({ signal }) =>
      get<RunTests>(`/api/v1/repos/${id}/runs/${runId}/tests`, { signal }),
    refetchInterval: ({ state }) =>
      state.error === null &&
      state.data?.tests.some((test) =>
        test.attempts.some((attempt) => attempt.outcome === 'started'),
      )
        ? OPEN_RUN_POLL_MS
        : false,
    refetchIntervalInBackground: false,
  })
}

/** Ask for a review again. The same run asked for twice is one new run. */
export function useRerun(id: string, runId: string) {
  const client = useQueryClient()
  const me = useUser()
  return useMutation({
    mutationFn: () =>
      change<{ run_id: number }>(
        'POST',
        `/api/v1/repos/${id}/runs/${runId}/rerun`,
        me.csrf_token,
      ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['runs', me.user.id, id] })
      void client.invalidateQueries({ queryKey: ['own-usage', me.user.id] })
    },
  })
}

/** Of the user's own GitHub account. */
export function useOwnUsage() {
  const { user } = useUser()
  return useQuery({
    queryKey: ['own-usage', user.id],
    queryFn: ({ signal }) => get<OwnUsage>('/api/v1/usage', { signal }),
  })
}

export function useConsent(id: string) {
  const { user } = useUser()
  return useQuery({
    queryKey: ['consent', user.id, id],
    queryFn: ({ signal }) =>
      get<ConsentState>(`/api/v1/repos/${id}/consent`, { signal }),
  })
}

export function useConsentText() {
  const { user } = useUser()
  return useQuery({
    queryKey: ['consent-text', user.id],
    queryFn: ({ signal }) => get<ConsentText>('/api/v1/consent-text', { signal }),
    // Always the current one when the dialog opens, but never another one under the
    // eyes of somebody who is reading it.
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
}

export type ConsentChange =
  | { kind: 'give'; version: string }
  | { kind: 'withdraw' }
  | { kind: 'reviews'; enabled: boolean }

export function useChangeConsent(id: string) {
  const client = useQueryClient()
  const me = useUser()
  const path = `/api/v1/repos/${id}`
  return useMutation({
    mutationFn: (wanted: ConsentChange): Promise<ConsentState> => {
      switch (wanted.kind) {
        case 'give':
          return change('POST', `${path}/consent`, me.csrf_token, {
            consent_text_version: wanted.version,
            accepted: true,
          })
        case 'withdraw':
          return change('DELETE', `${path}/consent`, me.csrf_token)
        case 'reviews':
          return change('PUT', `${path}/reviews`, me.csrf_token, {
            enabled: wanted.enabled,
          })
      }
    },
    onSuccess: async (state) => {
      const key = ['consent', me.user.id, id]
      // An older answer that is still on its way must not overwrite this one.
      await client.cancelQueries({ queryKey: key })
      client.setQueryData(key, state)
      void client.invalidateQueries({ queryKey: ['repositories'] })
      void client.invalidateQueries({ queryKey: ['repository', me.user.id, id] })
    },
    onError: (error) => {
      // Something is different from what is on the screen, or nobody knows whether
      // the change was made. So the truth is asked for.
      if (
        error instanceof ApiError &&
        error.status !== 401 &&
        error.code !== 'csrf_failed'
      ) {
        void client.invalidateQueries({ queryKey: ['consent', me.user.id, id] })
      }
    },
  })
}

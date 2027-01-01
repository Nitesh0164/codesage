import type { UseQueryResult } from '@tanstack/react-query'
import type { ReactNode } from 'react'

import { ActionError, LoadError, Loading } from './states'

interface Props<T> {
  title: string
  /** For the address and for the screen reader. */
  id: string
  query: UseQueryResult<T>
  children: (data: T) => ReactNode
}

/** A part of a page that loads, fails and is tried again by itself. */
export function Part<T>({ title, id, query, children }: Props<T>) {
  return (
    <section aria-labelledby={id} className="space-y-3">
      <h2 id={id} className="text-lg font-semibold">
        {title}
      </h2>
      {query.data !== undefined ? (
        <>
          {query.isError && <ActionError error={query.error} />}
          {children(query.data)}
        </>
      ) : query.isError ? (
        <LoadError error={query.error} onRetry={() => void query.refetch()} />
      ) : (
        <Loading what={title} />
      )}
    </section>
  )
}

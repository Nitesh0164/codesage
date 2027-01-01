import type { InfiniteData, UseInfiniteQueryResult } from '@tanstack/react-query'
import type { ReactNode } from 'react'

import { ActionError, Empty, LoadError, Loading } from '../states'
import { Button } from '../ui/button'

interface Props<Page, Item> {
  query: UseInfiniteQueryResult<InfiniteData<Page, number | null>>
  /** For the screen reader while it loads, and on the button for more. */
  what: string
  empty: string
  items: (page: Page) => Item[]
  children: (items: Item[]) => ReactNode
}

/** A list that comes in pages: loading, failed, empty, and more on request. */
export function PagedList<Page, Item>({
  query,
  what,
  empty,
  items,
  children,
}: Props<Page, Item>) {
  if (query.data === undefined) {
    return query.isError ? (
      <LoadError error={query.error} onRetry={() => void query.refetch()} />
    ) : (
      <Loading what={what} />
    )
  }
  const all = query.data.pages.flatMap(items)
  return (
    <div className="space-y-4">
      {all.length === 0 ? <Empty title={empty}>{null}</Empty> : children(all)}
      {query.hasNextPage && (
        <Button
          variant="outline"
          disabled={query.isFetchingNextPage}
          aria-label={`Show more ${what}`}
          onClick={() => void query.fetchNextPage()}
        >
          {query.isFetchingNextPage ? 'Loading...' : 'Show more'}
        </Button>
      )}
      {query.isError && <ActionError error={query.error} />}
    </div>
  )
}

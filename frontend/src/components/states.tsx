import { useEffect, useState, type ReactNode } from 'react'

import { ApiError } from '../api/client'
import { Button } from './ui/button'
import { Card, CardTitle } from './ui/card'

export function Loading({ what }: { what: string }) {
  return (
    <div role="status" className="space-y-3">
      <span className="sr-only">Loading {what}</span>
      <div aria-hidden className="h-20 rounded-2xl bg-peach-50 motion-safe:animate-pulse" />
      <div aria-hidden className="h-20 rounded-2xl bg-peach-50 motion-safe:animate-pulse" />
    </div>
  )
}

export function Empty({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card className="text-center">
      <CardTitle>{title}</CardTitle>
      <div className="mt-2 text-sm text-muted">{children}</div>
    </Card>
  )
}

/** For people. What the API says is in our own words already, but it does not know
    what was on the screen. */
export function messageFor(error: unknown): string {
  if (!(error instanceof ApiError)) {
    return 'Something went wrong on this page.'
  }
  if (error.status === 0) {
    return 'CodeSage could not be reached. Check your connection.'
  }
  if (error.status === 429) {
    return 'There were too many requests in a short time.'
  }
  if (error.code === 'csrf_failed') {
    return 'This page was out of date. Please try once more.'
  }
  if (error.status === 500 || error.code === 'http_error' || error.code === 'unreadable') {
    return 'Something went wrong at CodeSage. It is not your fault.'
  }
  return error.message
}

/** A page or a part of it could not be loaded. */
export function LoadError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <Card role="alert">
      <CardTitle>This could not be loaded</CardTitle>
      <p className="mt-2 text-sm text-muted">{messageFor(error)}</p>
      <div className="mt-4">
        <RetryButton error={error} onRetry={onRetry} />
      </div>
    </Card>
  )
}

/** Something that was pressed did not work. */
export function ActionError({ error }: { error: unknown }) {
  const seconds = error instanceof ApiError ? error.retryAfterSeconds : null
  return (
    <p role="alert" className="rounded-lg bg-critical-soft p-3 text-sm text-critical">
      {messageFor(error)}
      {seconds !== null && ` Try again in ${waitText(seconds)}.`}
    </p>
  )
}

function RetryButton({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const seconds = error instanceof ApiError ? (error.retryAfterSeconds ?? 0) : 0
  // A new error is a new wait. `message` alone would be the same one.
  const [started, setStarted] = useState(error)
  const [left, setLeft] = useState(seconds)
  if (started !== error) {
    setStarted(error)
    setLeft(seconds)
  }
  const waits = left > 0

  useEffect(() => {
    if (!waits) {
      return
    }
    const timer = setInterval(() => setLeft((value) => value - 1), 1_000)
    return () => clearInterval(timer)
  }, [waits, started])

  return (
    <Button variant="outline" disabled={waits} onClick={onRetry}>
      {waits ? `Try again in ${waitText(left)}` : 'Try again'}
    </Button>
  )
}

function waitText(seconds: number): string {
  return seconds > 90 ? `${Math.ceil(seconds / 60)} minutes` : `${seconds} s`
}

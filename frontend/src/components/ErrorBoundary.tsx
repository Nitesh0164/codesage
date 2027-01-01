import { Component, type ReactNode } from 'react'

import { Button } from './ui/button'

interface State {
  failed: boolean
}

/** A mistake in our own code shows this instead of an empty page. */
export class ErrorBoundary extends Component<
  {
    children: ReactNode
    /** For a part of a page. */
    fallback?: ReactNode
  },
  State
> {
  override state: State = { failed: false }

  static getDerivedStateFromError(): State {
    return { failed: true }
  }

  override render() {
    if (!this.state.failed) {
      return this.props.children
    }
    if (this.props.fallback !== undefined) {
      return this.props.fallback
    }
    return (
      <main role="alert" className="mx-auto max-w-xl px-4 py-16">
        <h1 className="text-2xl font-semibold">Something went wrong</h1>
        <p className="mt-2 text-muted">
          This page has a problem. Nothing was changed by it.
        </p>
        <Button className="mt-6" onClick={() => window.location.reload()}>
          Load the page again
        </Button>
      </main>
    )
  }
}

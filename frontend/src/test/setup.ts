import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'

// No test talks to a network. A test that needs answers brings its own (see api.ts).
beforeEach(() => {
  vi.stubGlobal('fetch', () => {
    throw new Error('this test must not ask anything')
  })
})

// Remove whatever a test rendered before the next test starts, so tests
// cannot see each other's DOM.
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

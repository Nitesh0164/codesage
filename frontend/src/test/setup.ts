import { cleanup } from '@testing-library/react'
import { afterEach } from 'vitest'

// Remove whatever a test rendered before the next test starts, so tests
// cannot see each other's DOM.
afterEach(() => {
  cleanup()
})

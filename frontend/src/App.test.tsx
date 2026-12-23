import { render, screen } from '@testing-library/react'
import { expect, test } from 'vitest'

import App from './App'

test('renders the CodeSage heading', () => {
  render(<App />)

  // getByRole throws if there is no <h1>, so this also proves it exists.
  const heading = screen.getByRole('heading', { level: 1 })

  expect(heading.textContent).toBe('CodeSage')
})

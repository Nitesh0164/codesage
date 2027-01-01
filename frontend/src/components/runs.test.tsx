import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { expect, test } from 'vitest'

import model from '../../../backend/src/app/models/review_run.py?raw'
import type { Run, RunEnd, RunStatus } from '../api/types'
import { run } from '../test/api'
import { RunList as List } from './RunList'
import { END_WORDS, STATUS_WORDS } from './runs'

function RunList({ runs }: { fullName: string; runs: Run[] }) {
  return (
    <MemoryRouter>
      <List repositoryId="7" fullName="octo/shop" runs={runs} />
    </MemoryRouter>
  )
}

/** The values of a StrEnum in the source of the backend. */
function valuesOf(name: string): string[] {
  const body = model.split(`class ${name}(StrEnum):`)[1]!.split(/\n\S|\n {4}@/)[0]!
  return [...body.matchAll(/^ {4}[A-Z_]+ = "([a-z_]+)"$/gm)].map((found) => found[1]!)
}

test('there are words for every state and every reason the backend knows', () => {
  expect(valuesOf('ReviewRunStatus').length).toBeGreaterThan(5)
  expect(Object.keys(STATUS_WORDS).sort()).toEqual(valuesOf('ReviewRunStatus').sort())
  expect(Object.keys(END_WORDS).sort()).toEqual(valuesOf('RunEnd').sort())
})

test.each(Object.keys(STATUS_WORDS) as RunStatus[])('the state %s is explained', (status) => {
  render(<RunList fullName="octo/shop" runs={[run({ status })]} />)
  expect(screen.getByText(STATUS_WORDS[status].label)).toBeTruthy()
  expect(screen.getByText(STATUS_WORDS[status].text)).toBeTruthy()
  expect(screen.queryByText(new RegExp(status.includes('_') ? status : '^$a'))).toBeNull()
})

test.each(Object.keys(END_WORDS) as RunEnd[])('the reason %s is explained', (end_reason) => {
  render(<RunList fullName="octo/shop" runs={[run({ status: 'failed', end_reason })]} />)
  expect(screen.getByText(END_WORDS[end_reason])).toBeTruthy()
})

test('a run leads to its pull request and says how many files were read', () => {
  render(
    <RunList fullName="octo/shop" runs={[run({ files_reviewed: 1, files_left_out: 2 })]} />,
  )
  const link = screen.getByRole('link', { name: 'Pull request #12' })
  expect(link.getAttribute('href')).toBe('/repositories/7/runs/1')
  expect(screen.getByRole('link', { name: 'Open #12 at GitHub' }).getAttribute('href')).toBe(
    'https://github.com/octo/shop/pull/12',
  )
  expect(screen.getByText(/1 file reviewed, 2 left out\./)).toBeTruthy()
})

test('a review that left something out does not look like a finished one', () => {
  render(
    <RunList
      fullName="octo/shop"
      runs={[
        run({ files_reviewed: 3, files_left_out: 1 }),
        run({ id: 2, files_reviewed: 3, files_left_out: 0 }),
      ]}
    />,
  )
  expect(screen.getAllByText('Reviewed in part')).toHaveLength(1)
  expect(screen.getAllByText('Reviewed')).toHaveLength(1)
})

test('a word that is added later does not break the page', () => {
  const later = 'later' as never
  render(
    <RunList
      fullName="octo/shop"
      runs={[run({ status: later }), run({ id: 2, status: 'failed', end_reason: later })]}
    />,
  )
  expect(screen.getByText('Unknown')).toBeTruthy()
  expect(screen.getByText(STATUS_WORDS.failed.text)).toBeTruthy()
})

test('a repository without runs says what will come', () => {
  render(<RunList fullName="octo/shop" runs={[]} />)
  expect(screen.getByText('No pull requests yet')).toBeTruthy()
})

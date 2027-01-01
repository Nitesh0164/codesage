import { fireEvent, screen, within } from '@testing-library/react'
import { expect, test } from 'vitest'

import { fails, fakeApi, me, ok, ownUsage, renderApp } from '../test/api'

const USAGE = 'GET /api/v1/usage'

function open(...answers: Parameters<typeof fakeApi>[0][string][]) {
  const api = fakeApi({ 'GET /api/v1/me': ok(me()), [USAGE]: answers.flat() })
  renderApp('/usage')
  return api
}

/** The part with this name of the card with this title. */
async function meter(card: string, name: string): Promise<HTMLElement> {
  const title = await screen.findByRole('heading', { level: 2, name: card })
  const heading = within(title.parentElement!).getByRole('heading', { level: 3, name })
  return heading.parentElement!.parentElement!
}

test('reviews and money are told with their limits', async () => {
  open(ok(ownUsage()))
  const today = await meter('Reviews', 'Today')
  expect(today.textContent).toContain('2 of 10')
  expect(today.textContent).not.toContain('Used up')
  const month = await meter('Reviews', 'This month')
  expect(month.textContent).toContain('30 of 30')
  expect(month.textContent).toContain('Used up')
  const money = await meter('Cost of the AI', 'This month')
  expect(money.textContent).toContain('$0.12345678 of $0.50')
  expect(money.textContent).not.toContain('under way')
  expect(screen.getByText(/repositories of octo, .* organisation/)).toBeTruthy()
  expect(screen.getByRole('link', { name: 'My usage' }).getAttribute('aria-current')).toBe('page')
})

test('money that is set aside is told, and more than the limit is no secret', async () => {
  open(ok(ownUsage({ spent_usd: '0.60000000', reserved_usd: '0.01000000' })))
  const money = await meter('Cost of the AI', 'This month')
  expect(money.textContent).toContain('$0.60 of $0.50')
  expect(money.textContent).toContain('can add up to $0.01')
  expect(money.textContent).toContain('Used up')
  expect(money.querySelector<HTMLElement>('[style]')!.style.width).toBe('100%')
})

test('a quota of zero is not "0 of 0"', async () => {
  open(ok(ownUsage({ reviews_per_day: 0, reviews_today: 0 })))
  expect(await screen.findByText(/gets no reviews at the moment/)).toBeTruthy()
  expect(screen.queryByText('0 of 0')).toBeNull()
})

test('it can fail and be tried again', async () => {
  open(fails(409, 'conflict', 'Busy.'), ok(ownUsage()))
  expect((await screen.findByRole('alert')).textContent).toContain('Busy.')
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect((await meter('Reviews', 'Today')).textContent).toContain('2 of 10')
})

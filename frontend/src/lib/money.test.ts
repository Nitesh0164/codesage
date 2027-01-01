import { expect, test } from 'vitest'

import { limitProblem, percent, units } from './money'

test('an amount is an exact whole number of the smallest unit', () => {
  expect(units('0.1')).toBe(10_000_000n)
  expect(units('0.10000000')).toBe(10_000_000n)
  // As a number this would be another one.
  expect(units('9007199254.74099301')).toBe(900_719_925_474_099_301n)
  for (const text of ['', '1.', '.5', '-1', '1e-3', '0.000000001', '0,5']) {
    expect(units(text), text).toBeNull()
  }
})

test('the length of a bar stays between 0 and 100', () => {
  expect(percent('0', '1')).toBe(0)
  expect(percent('0.25', '1')).toBe(25)
  expect(percent('2', '1')).toBe(100)
  expect(percent('0', '0')).toBe(100)
})

test.each([
  ['0.39999999', null],
  ['0.4', /lower than/],
  ['0.40000001', /lower than/],
  ['0', /more than zero/],
  ['0.00000000', /more than zero/],
  ['', /Write an amount/],
  ['0,2', /Write an amount/],
  ['1e-3', /Write an amount/],
  ['0.123456789', /Write an amount/],
  ['12345678', /Write an amount/],
])('the new limit "%s" below 0.4', (typed, problem) => {
  const found = limitProblem(typed, '0.40000000')
  if (problem === null) {
    expect(found).toBeNull()
  } else {
    expect(found).toMatch(problem)
  }
})

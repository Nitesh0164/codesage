import { expect, test } from 'vitest'

import { formatDuration, formatUsd, place, visible } from './format'

test.each([
  ['0', '$0.00'],
  ['0.00000000', '$0.00'],
  ['0.00100000', '$0.001'],
  ['0.00000001', '$0.00000001'],
  ['12.50000000', '$12.50'],
  // As a number this would be 9007199254740992.
  ['9007199254740993.10', '$9007199254740993.10'],
  ['1E-8', 'unknown'],
  ['-1', 'unknown'],
])('the amount %s is written as %s', (value, text) => {
  expect(formatUsd(value)).toBe(text)
})

test.each([
  [999, '999 ms'],
  [4_400, '4 s'],
  [59_900, '1 min 0 s'],
  [125_000, '2 min 5 s'],
])('%s ms is %s', (ms, text) => {
  expect(formatDuration(ms)).toBe(text)
})

test('what hides in a text can be seen', () => {
  const turned = String.fromCodePoint(0x202e)
  const nothing = String.fromCodePoint(0x200b)
  expect(visible(`if a${turned}:${nothing}\n\treturn "ä 字"`)).toBe(
    'if a[U+202E]:[U+200B]\n\treturn "ä 字"',
  )
})

test('a place has the lines it knows', () => {
  expect(place('a.py', 3, 7)).toBe('a.py:3-7')
  expect(place('a.py', 3, 3)).toBe('a.py:3')
  expect(place('a.py', null, null)).toBe('a.py')
})

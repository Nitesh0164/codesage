import { describe, expect, test } from 'vitest'

import css from '../index.css?raw'

// The whole source as text: what is checked is what is really used.
const SOURCES = import.meta.glob<string>(['../**/*.{ts,tsx}', '!../**/*.test.*'], {
  query: '?raw',
  import: 'default',
  eager: true,
})
const SOURCE = Object.values(SOURCES).join('\n')

const TOKENS = new Map(
  [...css.matchAll(/--color-([a-z0-9-]+): (#[0-9a-f]{6});/g)].map((found) => [
    found[1]!,
    found[2]!,
  ]),
)

// CLAUDE.md, "Frontend rules (v2.1)".
const WANTED = {
  background: '#fffcfa',
  surface: '#ffffff',
  subtle: '#faf6f3',
  border: '#ede6e1',
  ink: '#1f1a17',
  muted: '#6b625c',
  'peach-50': '#fff4ee',
  'peach-100': '#fde7dc',
  'peach-200': '#f9d2bf',
  'peach-300': '#f4b79b',
  'peach-ink': '#9a4421',
  primary: '#f4b79b',
  'primary-hover': '#f0a582',
  critical: '#b42318',
  'critical-soft': '#fef3f2',
  high: '#b54708',
  'high-soft': '#fffaeb',
  medium: '#8a5a00',
  'medium-soft': '#fff8e6',
  low: '#475467',
  'low-soft': '#f2f4f7',
}

/** Every text that stands on a background, and which ones. */
const PAIRS: Record<string, string[]> = {
  ink: ['background', 'surface', 'subtle', 'peach-50', 'primary', 'primary-hover'],
  muted: ['background', 'surface', 'subtle'],
  'peach-ink': ['background', 'surface', 'subtle', 'peach-50', 'peach-100'],
  critical: ['surface', 'critical-soft'],
  high: ['surface', 'high-soft'],
  medium: ['surface', 'medium-soft'],
  low: ['surface', 'low-soft'],
}

/** The contrast of WCAG 2: from 1 (the same colour) to 21 (black on white). */
function contrast(one: string, other: string): number {
  const [dark, light] = [luminance(one), luminance(other)].sort((a, b) => a - b)
  return (light! + 0.05) / (dark! + 0.05)
}

function luminance(hex: string): number {
  const [red, green, blue] = [1, 3, 5].map((start) => {
    const value = parseInt(hex.slice(start, start + 2), 16) / 255
    return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * red! + 0.7152 * green! + 0.0722 * blue!
}

function used(prefix: string): string[] {
  const names = [...TOKENS.keys()].sort((a, b) => b.length - a.length).join('|')
  const classes = new RegExp(`(?<![a-z-])${prefix}-(${names})(?![a-z0-9-])`, 'g')
  return [...new Set([...SOURCE.matchAll(classes)].map((found) => found[1]!))]
}

test('the contrast is computed correctly', () => {
  expect(contrast('#000000', '#ffffff')).toBeCloseTo(21)
  expect(contrast('#777777', '#ffffff')).toBeCloseTo(4.48, 2)
})

test('the tokens are those of CLAUDE.md and no other ones', () => {
  expect(Object.fromEntries(TOKENS)).toEqual(WANTED)
  expect(css).toContain('--color-*: initial;')
})

describe('every text can be read', () => {
  const pairs = Object.entries(PAIRS).flatMap(([text, backgrounds]) =>
    backgrounds.map((background) => [text, background] as const),
  )
  test.each(pairs)('%s on %s', (text, background) => {
    expect(contrast(TOKENS.get(text)!, TOKENS.get(background)!)).toBeGreaterThanOrEqual(4.5)
  })
})

test('every colour in use is in the list of pairs', () => {
  const backgrounds = new Set(Object.values(PAIRS).flat())
  // Behind a dialog the page gets darker. No text stands on that.
  const overlay = new Set(['ink'])

  expect(used('text').length).toBeGreaterThan(3)
  expect(used('text').filter((name) => !(name in PAIRS))).toEqual([])
  expect(
    used('bg').filter((name) => !backgrounds.has(name) && !overlay.has(name)),
  ).toEqual([])
})

test('text and background in one class list are a checked pair', () => {
  const names = [...TOKENS.keys()].sort((a, b) => b.length - a.length).join('|')
  const find = (kind: string, text: string) =>
    [
      ...text.matchAll(new RegExp(`(?:^|\\s)${kind}-(${names})(?=\\s|$)`, 'g')),
    ].map((found) => found[1]!)
  let seen = 0
  for (const quoted of SOURCE.matchAll(/'([^'\n]*)'|"([^"\n]*)"/g)) {
    const list = quoted[1] ?? quoted[2] ?? ''
    for (const text of find('text', list)) {
      for (const background of find('bg', list)) {
        seen += 1
        expect(PAIRS[text], `${text} on ${background}`).toContain(background)
      }
    }
  }
  expect(seen).toBeGreaterThan(8)
})

test('the focus ring can be seen', () => {
  for (const background of ['background', 'surface', 'subtle', 'peach-50', 'primary']) {
    expect(
      contrast(WANTED['peach-ink'], TOKENS.get(background)!),
      background,
    ).toBeGreaterThanOrEqual(3)
  }
})

test('no other colour, no dark mode, nothing from elsewhere', () => {
  const all = `${SOURCE}\n${css.replaceAll(/--color-[a-z0-9-]+: #[0-9a-f]{6};/g, '')}`
  expect(all).not.toMatch(/#[0-9a-f]{3,8}\b(?=['";\s])/i)
  expect(all).not.toMatch(/violet|indigo|purple|fuchsia|\bdark:/i)
  expect(all).not.toMatch(/\b(?:rgb|hsl|oklch)a?\(/i)
  expect(css).not.toMatch(/url\(|@font-face/)
  expect(css.match(/@import/g)).toHaveLength(1)
})

test('nothing is stored in the browser, and no text becomes HTML', () => {
  const code = Object.entries(SOURCES)
    .filter(([name]) => !name.includes('/test/'))
    .map(([, text]) => text)
    .join('\n')
  expect(code).not.toMatch(
    /localStorage|sessionStorage|indexedDB|document\.cookie|dangerouslySetInnerHTML|innerHTML|console\./,
  )
  // The only other site that is linked to.
  const hosts = new Set([...code.matchAll(/https?:\/\/([^/'"`\s]+)/g)].map((m) => m[1]))
  expect([...hosts]).toEqual(['github.com'])
})

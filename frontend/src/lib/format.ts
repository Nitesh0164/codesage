const dateTime = new Intl.DateTimeFormat('en', {
  dateStyle: 'medium',
  timeStyle: 'short',
})

/** A time of the API, in the time zone of the reader. */
export function formatDateTime(value: string): string {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'unknown' : dateTime.format(date)
}

/** "1 file", "2 files". */
export function count(number: number, what: string): string {
  return `${number} ${what}${number === 1 ? '' : 's'}`
}

/** The address of a repository at GitHub. The name comes from GitHub, and still only
    what belongs into a path gets into it. */
export function gitHubUrl(fullName: string, ...more: (string | number)[]): string {
  const parts = [...fullName.split('/'), ...more.map(String)]
  return `https://github.com/${parts.map(encodeURIComponent).join('/')}`
}

/** An exact amount of the API, which is a text, without the zeros nobody needs. It is
    never made a number: that would be another amount. */
export function formatUsd(value: string): string {
  const found = /^(\d+)(?:\.(\d+))?$/.exec(value)
  if (found === null) {
    return 'unknown'
  }
  return `$${found[1]}.${(found[2] ?? '').replace(/0+$/, '').padEnd(2, '0')}`
}

const number = new Intl.NumberFormat('en')

export function formatNumber(value: number): string {
  return number.format(value)
}

export function formatDuration(ms: number): string {
  if (ms < 1_000) {
    return `${ms} ms`
  }
  const seconds = Math.round(ms / 1_000)
  return seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`
}

/** Code and paths of somebody else, so that what is there can be seen: characters that
    are invisible or turn the direction of the text make code look like other code. */
export function visible(text: string): string {
  return text.replace(
    /[^\P{C}\n\r\t]|[\u2028\u2029\u115f\u1160\u3164\uffa0]/gu,
    (character) =>
      `[U+${character.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}]`,
  )
}

/** "a/b.py:3" or "a/b.py:3-7". */
export function place(path: string, start: number | null, end: number | null): string {
  const lines = start === null ? '' : `:${start}`
  return visible(path) + lines + (start !== null && end !== null && end > start ? `-${end}` : '')
}

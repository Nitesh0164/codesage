// Amounts are texts with up to 8 places. To compare them they become whole numbers of
// 0.00000001 dollars, never a floating point number: 0.1 is none.

const AMOUNT = /^(\d{1,15})(?:\.(\d{1,8}))?$/

/** null: not an amount. */
export function units(amount: string): bigint | null {
  const found = AMOUNT.exec(amount)
  return found && BigInt(found[1]! + (found[2] ?? '').padEnd(8, '0'))
}

/** For the length of a bar: 0 to 100, rounded down. Nothing else is done with it. */
export function percent(part: string, whole: string): number {
  const [a, b] = [units(part), units(whole)]
  if (a === null || b === null || b === 0n || a >= b) {
    return 100
  }
  return Number((a * 100n) / b)
}

/** What is wrong with a new limit, in words. null: nothing. The API checks it again. */
export function limitProblem(typed: string, current: string): string | null {
  const wanted = /^\d{1,7}(\.\d{1,8})?$/.test(typed) ? units(typed) : null
  if (wanted === null) {
    return 'Write an amount like 0.25: digits and a point, at most 8 places after it.'
  }
  if (wanted === 0n) {
    return 'The limit has to be more than zero. To stop all calls, switch AI off.'
  }
  const now = units(current)
  return now !== null && wanted >= now ? 'The new limit has to be lower than the present one.' : null
}

import { ApiError } from '../../api/client'
import { ActionError } from '../states'

/** What the API refuses (409), and what to do then. */
const REFUSED = new Map([
  ['emergency_stop', 'The emergency stop is on. Lift it first, then switch AI on.'],
  [
    'stop_changed',
    'The emergency stop has changed since you opened this. Nothing was lifted. Look at the present state and decide again.',
  ],
  [
    'ai_still_on',
    'AI is still switched on. Switch it off first, then lift the stop. So lifting the stop never starts calls by itself.',
  ],
  [
    'no_price',
    'The model has no price that covers the longest call, so the cost could not be limited. A price is entered on the server.',
  ],
  ['budget_used_up', 'Nothing is left of the budget of today or of this month.'],
  ['limit_only_lower', 'The limit is already lower than that. A limit can only go down.'],
  [
    'not_for_sandbox',
    'This repository cannot be approved. It has to be private and installed, with consent and with reviews switched on.',
  ],
  [
    'repository_busy',
    'GitHub is changing this repository right now. Wait a moment and try again.',
  ],
])

/** A change that did not work. */
export function ChangeError({ error }: { error: unknown }) {
  const text = error instanceof ApiError ? REFUSED.get(error.code) : undefined
  if (text !== undefined) {
    return (
      <p role="alert" className="rounded-lg bg-critical-soft p-3 text-sm text-critical">
        {text}
      </p>
    )
  }
  const isUnknown =
    error instanceof ApiError && (error.status === 0 || error.status >= 500)
  return (
    <>
      <ActionError error={error} />
      {isUnknown && (
        <p className="text-sm text-muted">
          It is not known whether the change was made. Check the state before you go on.
        </p>
      )}
    </>
  )
}

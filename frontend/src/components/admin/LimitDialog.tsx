import type { AdminChange } from '../../api/admin'
import { formatUsd } from '../../lib/format'
import { limitProblem } from '../../lib/money'
import { FormDialog } from './FormDialog'

interface Props {
  /** "the limit of today" */
  what: string
  current: string
  /** When the next one begins, and with how much. */
  next: string
  change: (limitUsd: string) => AdminChange
  onDone: () => void
}

/** A limit in dollars. It only goes down. */
export function LimitDialog({ what, current, next, change, onDone }: Props) {
  return (
    <FormDialog
      trigger="Lower the limit"
      triggerLabel={`Lower ${what}`}
      title={`Lower ${what}`}
      fields={[
        {
          name: 'limit',
          label: 'New limit in US dollars',
          hint: `Limits only go down. Now it is ${formatUsd(current)}. ${next}`,
          start: '',
          inputMode: 'decimal',
        },
      ]}
      check={({ limit = '' }) => {
        const problem = limitProblem(limit, current)
        return problem === null ? change(limit) : { field: 'limit', problem }
      }}
      onDone={onDone}
    >
      <p>
        This cannot be taken back: once saved, the limit cannot be raised again for this
        period.
      </p>
    </FormDialog>
  )
}

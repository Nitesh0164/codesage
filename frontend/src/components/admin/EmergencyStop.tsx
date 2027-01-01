import { useEffect, useRef } from 'react'

import { useAdminSettings } from '../../api/admin'
import { formatDateTime } from '../../lib/format'
import { Badge } from '../ui/badge'
import { ConfirmDialog } from './ConfirmDialog'

/** On every page for administrators. The button needs nothing that has to be loaded
    first, and is there in every state: what is shown may be old. */
export function EmergencyStop() {
  const settings = useAdminSettings()
  const stop = settings.data?.emergency_stop
  const text = useRef<HTMLParagraphElement>(null)
  const before = useRef(stop?.on)
  useEffect(() => {
    // The button for lifting it is gone after it was pressed. Without this the focus
    // would start again at the top of the page.
    if (before.current === true && stop?.on === false && isLost()) {
      text.current?.focus()
    }
    before.current = stop?.on
  }, [stop?.on])

  return (
    <section
      aria-label="Emergency stop"
      className="flex flex-wrap items-center gap-3 rounded-2xl border bg-surface p-4"
    >
      <p ref={text} tabIndex={-1} role="status" className="flex-1 basis-64 text-sm outline-none">
        <span className="font-medium">Emergency stop: </span>
        {stop === undefined ? (
          'its state is not known at the moment. The button works all the same.'
        ) : stop.on ? (
          <>
            <Badge tone="danger">On</Badge>
            {stop.stopped_at !== null && ` since ${formatDateTime(stop.stopped_at)}`}
            {stop.reason !== null && ` (${stop.reason})`}. The AI is asked nothing.
          </>
        ) : (
          <>
            <Badge>Off</Badge> It stops all questions to the AI at once.
          </>
        )}
      </p>
      <ConfirmDialog
        trigger="Stop all AI calls"
        variant="danger"
        isUrgent
        title="Stop all AI calls?"
        confirm="Stop now"
        change={{ kind: 'stop' }}
      >
        <p>
          From now on CodeSage asks the AI nothing, for nobody, until an administrator lifts
          the stop. Reviews that need the AI end without one.
        </p>
        <p>A question that was sent already cannot be called back and can still cost money.</p>
      </ConfirmDialog>
      {stop?.on && stop.stopped_at !== null && (
        <ConfirmDialog
          trigger="Lift the stop"
          variant="outline"
          title="Lift the emergency stop?"
          confirm="Lift it"
          change={{ kind: 'lift', stoppedAt: stop.stopped_at }}
        >
          <p>
            This lifts the stop of {formatDateTime(stop.stopped_at)}. AI has to be switched
            off for it, and stays off: nothing starts by itself. Switch it on afterwards if
            you want to.
          </p>
        </ConfirmDialog>
      )}
    </section>
  )
}

function isLost(): boolean {
  return document.activeElement === document.body || document.activeElement === null
}

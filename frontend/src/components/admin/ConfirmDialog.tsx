import { useState, type ReactNode } from 'react'

import { useAdminChange, type AdminChange } from '../../api/admin'
import { Button } from '../ui/button'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from '../ui/dialog'
import { ChangeError } from './errors'

interface Question {
  title: string
  /** What happens then, plainly. */
  children: ReactNode
  confirm: string
  change: AdminChange
}

interface Props extends Question {
  trigger: string
  /** For a screen reader, where the same button is there many times. */
  triggerLabel?: string
  variant?: 'primary' | 'outline' | 'danger'
  /** Never disabled, also not while the request is on its way. */
  isUrgent?: boolean
  onDone?: () => void
}

/** One change, one question, one answer. */
export function ConfirmDialog({
  trigger,
  triggerLabel,
  variant = 'primary',
  isUrgent = false,
  onDone,
  ...question
}: Props) {
  const [open, setOpen] = useState(false)
  const change = useAdminChange()
  const isBlocked = change.isPending && !isUrgent
  return (
    <>
      <Dialog
        open={open}
        onOpenChange={(next) => {
          setOpen(next)
          // Closing keeps an error: it is shown below the button then.
          if (next && !change.isPending) {
            change.reset()
          }
        }}
      >
        <DialogTrigger asChild>
          <Button variant={variant} aria-label={triggerLabel} disabled={isBlocked}>
            {trigger}
          </Button>
        </DialogTrigger>
        <DialogContent>
          <Form
            question={question}
            variant={variant}
            isPending={change.isPending}
            isBlocked={isBlocked}
            error={change.error}
            onConfirm={(wanted) =>
              change.mutate(wanted, {
                onSuccess: () => {
                  setOpen(false)
                  onDone?.()
                },
              })
            }
          />
        </DialogContent>
      </Dialog>
      {!open && change.isError && (
        <div className="w-full space-y-2">
          <ChangeError error={change.error} />
        </div>
      )}
    </>
  )
}

interface FormProps {
  question: Question
  variant: 'primary' | 'outline' | 'danger'
  isPending: boolean
  isBlocked: boolean
  error: unknown
  onConfirm: (change: AdminChange) => void
}

function Form({ question, variant, isPending, isBlocked, error, onConfirm }: FormProps) {
  // As it was when the dialog opened: the answer is to the question that was read, also
  // if the page behind it learns something new in the meantime.
  const [{ title, children, confirm, change }] = useState(question)
  return (
    <>
      <DialogTitle>{title}</DialogTitle>
      <DialogDescription asChild>
        <div className="space-y-2">{children}</div>
      </DialogDescription>
      {error !== null && <ChangeError error={error} />}
      <div className="flex flex-wrap gap-3">
        <Button variant={variant} disabled={isBlocked} onClick={() => onConfirm(change)}>
          {isPending ? 'One moment...' : confirm}
        </Button>
        <DialogClose asChild>
          <Button variant="outline">Cancel</Button>
        </DialogClose>
      </div>
    </>
  )
}

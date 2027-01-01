import { useId, useRef, useState, type FormEvent, type ReactNode } from 'react'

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

export interface Field {
  name: string
  label: string
  hint: string
  start: string
  inputMode: 'decimal' | 'numeric'
}

/** What was typed: the change, or what is wrong and in which field. */
export type Checked = AdminChange | { field: string; problem: string }

interface Props {
  trigger: string
  triggerLabel: string
  title: string
  children: ReactNode
  fields: Field[]
  check: (values: Record<string, string>) => Checked
  onDone: () => void
}

/** A change with something to type. */
export function FormDialog({ trigger, triggerLabel, ...form }: Props) {
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="outline" aria-label={triggerLabel}>
          {trigger}
        </Button>
      </DialogTrigger>
      <DialogContent>
        {/* Mounted when the dialog opens, so every time begins anew. */}
        <Form {...form} close={() => setOpen(false)} />
      </DialogContent>
    </Dialog>
  )
}

function Form({
  title,
  children,
  fields,
  check,
  onDone,
  close,
}: Omit<Props, 'trigger' | 'triggerLabel'> & { close: () => void }) {
  const change = useAdminChange()
  const form = useRef<HTMLFormElement>(null)
  const id = useId()
  const [values, setValues] = useState(() =>
    Object.fromEntries(fields.map(({ name, start }) => [name, start])),
  )
  const [wrong, setWrong] = useState<{ field: string; problem: string } | null>(null)

  function submit(event: FormEvent) {
    event.preventDefault()
    if (change.isPending) {
      return
    }
    const checked = check(
      Object.fromEntries(Object.entries(values).map(([name, text]) => [name, text.trim()])),
    )
    if ('problem' in checked) {
      setWrong(checked)
      form.current?.querySelector<HTMLInputElement>(`[name="${checked.field}"]`)?.focus()
      return
    }
    setWrong(null)
    change.mutate(checked, {
      onSuccess: () => {
        close()
        onDone()
      },
    })
  }

  return (
    <form ref={form} className="space-y-4" noValidate onSubmit={submit}>
      <DialogTitle>{title}</DialogTitle>
      <DialogDescription asChild>
        <div className="space-y-2">{children}</div>
      </DialogDescription>
      {fields.map(({ name, label, hint, inputMode }) => {
        const problem = wrong?.field === name ? wrong.problem : null
        const describedBy = `${id}-${name}-hint${problem ? ` ${id}-${name}-problem` : ''}`
        return (
          <div key={name} className="space-y-1">
            <label htmlFor={`${id}-${name}`} className="block text-sm font-medium">
              {label}
            </label>
            <input
              id={`${id}-${name}`}
              name={name}
              type="text"
              inputMode={inputMode}
              autoComplete="off"
              maxLength={20}
              className="min-h-10 w-full max-w-48 rounded-lg border border-muted bg-surface px-3 py-2 text-sm text-ink"
              aria-describedby={describedBy}
              aria-invalid={problem !== null}
              value={values[name]}
              onChange={(event) =>
                setValues((before) => ({ ...before, [name]: event.target.value }))
              }
            />
            <p id={`${id}-${name}-hint`} className="text-sm text-muted">
              {hint}
            </p>
            {problem && (
              <p id={`${id}-${name}-problem`} role="alert" className="text-sm text-critical">
                {problem}
              </p>
            )}
          </div>
        )
      })}
      {change.isError && <ChangeError error={change.error} />}
      <div className="flex flex-wrap gap-3">
        <Button type="submit" disabled={change.isPending}>
          {change.isPending ? 'One moment...' : 'Save'}
        </Button>
        <DialogClose asChild>
          <Button variant="outline">Cancel</Button>
        </DialogClose>
      </div>
    </form>
  )
}

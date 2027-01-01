import { useEffect, useId, useRef, useState } from 'react'

import { ApiError } from '../api/client'
import { useChangeConsent, useConsent, useConsentText } from '../api/queries'
import type { ConsentState, Permission } from '../api/types'
import { formatDateTime } from '../lib/format'
import { ConsentText } from './ConsentText'
import { ActionError, LoadError, Loading } from './states'
import { Badge } from './ui/badge'
import { Button } from './ui/button'
import { Card, CardTitle } from './ui/card'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from './ui/dialog'

/** Consent and the switch of one repository: two steps, in this order. */
export function ConsentPanel({ id, permission }: { id: string; permission: Permission }) {
  const consent = useConsent(id)
  if (consent.data) {
    return <Loaded id={id} state={consent.data} permission={permission} />
  }
  if (consent.isError) {
    return <LoadError error={consent.error} onRetry={() => void consent.refetch()} />
  }
  return <Loading what="the consent" />
}

function Loaded({
  id,
  state,
  permission,
}: {
  id: string
  state: ConsentState
  permission: Permission
}) {
  const title = useRef<HTMLHeadingElement>(null)
  const before = useRef(state.active)
  useEffect(() => {
    // The button that opened the dialog is gone now. Without this the focus would
    // start again at the top of the page.
    if (before.current !== state.active) {
      before.current = state.active
      title.current?.focus()
    }
  }, [state.active])

  return (
    <Card aria-labelledby="reviews-title">
      <div className="flex flex-wrap items-center gap-3">
        <CardTitle
          id="reviews-title"
          ref={title}
          tabIndex={-1}
          className="outline-none"
        >
          AI reviews
        </CardTitle>
        <Badge tone={state.reviews_enabled ? 'peach' : 'neutral'}>
          {state.reviews_enabled ? 'On' : 'Off'}
        </Badge>
      </div>
      {/* Says it aloud when it changes. */}
      <p role="status" className="mt-2 text-sm text-muted">
        {summary(state)}
      </p>
      {state.active && state.granted_at !== null && (
        <p className="mt-1 text-sm text-muted">
          Consent to text {state.current_text_version} was given on{' '}
          {formatDateTime(state.granted_at)}
          {state.granted_by_you ? ' by you.' : ' by another administrator.'}
        </p>
      )}
      <div className="mt-4">
        {state.can_change ? (
          <Actions id={id} state={state} />
        ) : (
          <p className="rounded-lg bg-subtle p-3 text-sm text-muted">
            Only an administrator of this repository at GitHub can change this. Your role
            there is “{permission}”.
          </p>
        )}
      </div>
    </Card>
  )
}

function summary(state: ConsentState): string {
  if (state.reviews_enabled) {
    return 'New and changed pull requests are reviewed.'
  }
  if (state.active) {
    return 'There is consent, but reviews are switched off. No code is sent.'
  }
  return `There is no consent for the current text (${state.current_text_version}). No code is read or sent.`
}

function Actions({ id, state }: { id: string; state: ConsentState }) {
  const change = useChangeConsent(id)
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap gap-3">
        {state.active ? (
          <>
            <Button
              variant={state.reviews_enabled ? 'outline' : 'primary'}
              disabled={change.isPending}
              onClick={() =>
                change.mutate({ kind: 'reviews', enabled: !state.reviews_enabled })
              }
            >
              {state.reviews_enabled ? 'Switch reviews off' : 'Switch reviews on'}
            </Button>
            <WithdrawDialog id={id} />
          </>
        ) : (
          <GiveDialog id={id} />
        )}
      </div>
      {change.isError && <ChangeError error={change.error} />}
      <p className="text-sm text-muted">
        CodeSage asks GitHub each time whether you are an administrator right now, so this
        can take a moment.
      </p>
    </div>
  )
}

function ChangeError({ error }: { error: unknown }) {
  // "Not found" would be confusing: the repository is on the screen.
  if (error instanceof ApiError && error.status === 404) {
    return (
      <p role="alert" className="rounded-lg bg-critical-soft p-3 text-sm text-critical">
        GitHub did not confirm that you are an administrator of this repository. Nothing
        was changed.
      </p>
    )
  }
  return <ActionError error={error} />
}

// --- To give it ---------------------------------------------------------------------

function GiveDialog({ id }: { id: string }) {
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button>Read the consent text</Button>
      </DialogTrigger>
      <DialogContent>
        <GiveForm id={id} onDone={() => setOpen(false)} />
      </DialogContent>
    </Dialog>
  )
}

/** Mounted when the dialog opens, so every time begins with an empty box. */
function GiveForm({ id, onDone }: { id: string; onDone: () => void }) {
  const text = useConsentText()
  const change = useChangeConsent(id)
  const box = useId()
  // Which version was agreed to, and not only "yes": if another text is loaded, the
  // yes to the one before does not count for it.
  const [accepted, setAccepted] = useState<string | null>(null)

  if (text.data === undefined) {
    return (
      <>
        <DialogTitle>Consent to AI reviews</DialogTitle>
        <DialogDescription>The current text comes from CodeSage.</DialogDescription>
        {text.isError ? (
          <LoadError error={text.error} onRetry={() => void text.refetch()} />
        ) : (
          <Loading what="the consent text" />
        )}
        <div>
          <DialogClose asChild>
            <Button variant="outline">Cancel</Button>
          </DialogClose>
        </div>
      </>
    )
  }

  const { version, title, body } = text.data
  const agreed = accepted === version
  const outdated =
    change.error instanceof ApiError && change.error.code === 'consent_text_mismatch'
  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault()
        if (!agreed || change.isPending) {
          return
        }
        change.mutate(
          { kind: 'give', version },
          {
            onSuccess: onDone,
            onError: (error) => {
              if (error instanceof ApiError && error.code === 'consent_text_mismatch') {
                setAccepted(null)
                void text.refetch()
              }
            },
          },
        )
      }}
    >
      <DialogTitle>{title}</DialogTitle>
      <DialogDescription>
        Version {version}. Reviews stay off until you switch them on afterwards.
      </DialogDescription>
      <ConsentText body={body} />
      <div className="flex items-start gap-3 rounded-lg bg-peach-50 p-3">
        <input
          id={box}
          type="checkbox"
          className="mt-0.5 size-5 shrink-0 accent-peach-ink"
          checked={agreed}
          onChange={(event) => setAccepted(event.target.checked ? version : null)}
        />
        <label htmlFor={box} className="text-sm text-ink">
          I have read this text and I agree to it for this repository.
        </label>
      </div>
      {outdated ? (
        <p role="alert" className="rounded-lg bg-medium-soft p-3 text-sm text-medium">
          The text has changed in the meantime. This is the new one: please read it again.
        </p>
      ) : (
        change.isError && <ChangeError error={change.error} />
      )}
      <div className="flex flex-wrap gap-3">
        <Button type="submit" disabled={!agreed || change.isPending}>
          {change.isPending ? 'Asking GitHub...' : 'I agree'}
        </Button>
        <DialogClose asChild>
          <Button variant="outline">Cancel</Button>
        </DialogClose>
      </div>
    </form>
  )
}

// --- To withdraw it -----------------------------------------------------------------

function WithdrawDialog({ id }: { id: string }) {
  const [open, setOpen] = useState(false)
  const change = useChangeConsent(id)
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        change.reset()
      }}
    >
      <DialogTrigger asChild>
        <Button variant="danger">Withdraw consent</Button>
      </DialogTrigger>
      <DialogContent>
        <DialogTitle>Withdraw consent?</DialogTitle>
        <DialogDescription>
          Reviews stop at once, and no more code of this repository is sent. Code that was
          sent before cannot be called back. To use reviews again, an administrator has to
          accept the text again.
        </DialogDescription>
        {change.isError && <ChangeError error={change.error} />}
        <div className="flex flex-wrap gap-3">
          <Button
            variant="danger"
            disabled={change.isPending}
            onClick={() =>
              change.mutate({ kind: 'withdraw' }, { onSuccess: () => setOpen(false) })
            }
          >
            {change.isPending ? 'Withdrawing...' : 'Withdraw'}
          </Button>
          <DialogClose asChild>
            <Button variant="outline">Keep it</Button>
          </DialogClose>
        </div>
      </DialogContent>
    </Dialog>
  )
}

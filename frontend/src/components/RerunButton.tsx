import { useState } from 'react'
import { useNavigate } from 'react-router'

import { ApiError } from '../api/client'
import { useRerun } from '../api/queries'
import type { Permission, Repository, Run } from '../api/types'
import { isPartial } from './runs'
import { ActionError } from './states'
import { Button } from './ui/button'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from './ui/dialog'

const MAY_WRITE: readonly Permission[] = ['write', 'maintain', 'admin']

/** What the API refuses (409), and what to do then. */
const REFUSED = new Map([
  [
    'run_not_repeatable',
    'This review cannot be repeated. Only the newest one of a pull request can, and a newer change has arrived.',
  ],
  [
    'consent_required',
    'There is no consent for this repository at the moment, so no code may be sent. Somebody with admin permission can give it on the page of the repository.',
  ],
  ['reviews_off', 'Reviews are switched off for this repository.'],
  [
    'quota_used_up',
    'The account has no review left for today or for this month. Nothing was started.',
  ],
  ['conflict', 'GitHub is changing this repository right now. Wait a moment and try again.'],
])

/** Only where it makes sense, and for who may do it. The server decides again. */
export function RerunButton({ repository, run }: { repository: Repository; run: Run }) {
  const canRepeat =
    run.status === 'failed' || (run.status === 'completed' && isPartial(run))
  return canRepeat && MAY_WRITE.includes(repository.permission) ? (
    <Rerun id={String(repository.id)} run={run} />
  ) : null
}

function Rerun({ id, run }: { id: string; run: Run }) {
  const [open, setOpen] = useState(false)
  const navigate = useNavigate()
  const rerun = useRerun(id, String(run.id))
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        if (next && !rerun.isPending) {
          rerun.reset()
        }
      }}
    >
      <DialogTrigger asChild>
        <Button variant="outline">Review again</Button>
      </DialogTrigger>
      <DialogContent>
        <DialogTitle>Review pull request #{run.pull_request_number} again?</DialogTitle>
        <DialogDescription asChild>
          <div className="space-y-2">
            <p>This uses one review of the daily and monthly quota of the account.</p>
            <p>
              The changed code is sent to OpenAI again. If the pull request was closed in the
              meantime, nothing is read.
            </p>
          </div>
        </DialogDescription>
        {rerun.isError && <RerunError error={rerun.error} />}
        <div className="flex flex-wrap gap-3">
          <Button
            disabled={rerun.isPending}
            onClick={() =>
              rerun.mutate(undefined, {
                onSuccess: ({ run_id }) => {
                  setOpen(false)
                  void navigate(`/repositories/${id}/runs/${run_id}`)
                },
              })
            }
          >
            {rerun.isPending ? 'One moment...' : 'Start the review'}
          </Button>
          <DialogClose asChild>
            <Button variant="outline">Cancel</Button>
          </DialogClose>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function RerunError({ error }: { error: unknown }) {
  const known = error instanceof ApiError ? error : null
  const text =
    known?.status === 404
      ? 'You need write permission for this repository at GitHub.'
      : known !== null && REFUSED.get(known.code)
  if (text) {
    return (
      <p role="alert" className="rounded-lg bg-critical-soft p-3 text-sm text-critical">
        {text}
      </p>
    )
  }
  return (
    <>
      <ActionError error={error} />
      {known !== null && (known.status === 0 || known.status >= 500) && (
        <p className="text-sm text-muted">
          It is not known whether the review was started. You can press again: one review is
          never repeated twice.
        </p>
      )}
    </>
  )
}

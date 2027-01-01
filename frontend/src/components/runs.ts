import type { Run, RunEnd, RunStatus } from '../api/types'
import type { Tone } from './ui/badge'

const PARTIAL = 'The review is not complete: a limit was reached before it had seen everything.'

interface Words {
  label: string
  tone: Tone
  text: string
}

export const STATUS_WORDS: Record<RunStatus, Words> = {
  skipped_no_consent: {
    label: 'Skipped',
    tone: 'neutral',
    text: 'There was no consent when the pull request arrived. None of its code was read.',
  },
  skipped_reviews_off: {
    label: 'Skipped',
    tone: 'neutral',
    text: 'Reviews were switched off. None of its code was read.',
  },
  quota_blocked: {
    label: 'Limit reached',
    tone: 'warning',
    text: 'The account had no reviews left for the day or the month.',
  },
  queued: { label: 'Waiting', tone: 'peach', text: 'The review begins shortly.' },
  running: { label: 'In progress', tone: 'peach', text: 'The review is being written.' },
  completed: { label: 'Reviewed', tone: 'peach', text: 'The review is finished.' },
  failed: { label: 'Failed', tone: 'danger', text: 'The review did not work.' },
  superseded: {
    label: 'Replaced',
    tone: 'neutral',
    text: 'A newer change to the same pull request took its place.',
  },
  not_reviewed: {
    label: 'Not reviewed',
    tone: 'neutral',
    text: 'There was no review.',
  },
}

export const END_WORDS: Record<RunEnd, string> = {
  not_authorized:
    'Consent was withdrawn, reviews were switched off, or the repository moved before the review could finish.',
  too_old: 'It had waited too long, so it was left out.',
  pull_request_closed: 'The pull request was closed or merged before the review began.',
  already_reviewed: 'The same commits were reviewed before.',
  too_large: 'The change is too large for a review.',
  nothing_to_review: 'No Python file was changed that CodeSage may look at.',
  ai_off: 'The AI is switched off for all of CodeSage, so there was no review.',
  github_unavailable: 'GitHub could not be reached.',
  github_refused: 'GitHub did not allow CodeSage to read the pull request.',
  kept_changing: 'New commits kept arriving while the files were being read.',
  timed_out: 'The review took too long and was stopped.',
  internal_error: 'Something went wrong at CodeSage.',
  interrupted: 'CodeSage was restarted during the review.',
  no_reviewer: 'This version of CodeSage could not write reviews yet.',
  ai_unavailable:
    'The AI could not be used: a spending limit was reached or it is not set up. No code was sent.',
  ai_failed: 'The AI was asked, but gave no usable answer.',
  not_published: 'The review was written, but could not be posted completely at GitHub.',
}

/** In words, whatever comes: a status that is added later must not break the page. */
export function describeRun(run: Run): Words {
  const words: Words | undefined = STATUS_WORDS[run.status]
  if (words === undefined) {
    return { label: 'Unknown', tone: 'neutral', text: 'This page does not know this state.' }
  }
  const reason: string | undefined =
    run.end_reason === null ? undefined : END_WORDS[run.end_reason]
  const text = reason ?? words.text
  // A part that nobody has seen must never look like a clean result.
  return run.status === 'completed' && isPartial(run)
    ? { label: 'Reviewed in part', tone: 'warning', text: reason ?? PARTIAL }
    : { ...words, text }
}

/** A limit was reached before all files were seen completely. */
export function isPartial(run: Run): boolean {
  return (run.files_left_out ?? 0) > 0
}

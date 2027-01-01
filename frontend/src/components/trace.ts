import type { CallOutcome, CallTask, ToolName, ToolOutcome } from '../api/types'
import type { Tone } from './ui/badge'

export const TOOLS: Record<ToolName, string> = {
  get_diff: 'Looked at the change',
  read_file: 'Read a part of a file',
  search_repo: 'Searched the changed files',
  run_linter: 'Asked Ruff',
  run_security_scan: 'Asked Bandit',
  unknown: 'Asked for a tool that does not exist',
}

export const TOOL_OUTCOMES: Record<ToolOutcome, { label: string; tone: Tone }> = {
  ok: { label: 'Done', tone: 'peach' },
  refused: { label: 'Refused', tone: 'warning' },
  failed: { label: 'Failed', tone: 'danger' },
  timed_out: { label: 'Too slow', tone: 'warning' },
}

export const CALL_TASKS: Record<CallTask, string> = {
  review: 'Review',
  tests: 'Tests',
}

export const CALL_OUTCOMES: Record<CallOutcome, string> = {
  answered: 'answered',
  truncated: 'answer cut off at the limit',
  http_error: 'refused by the provider',
  timeout: 'no answer in time',
  connection_lost: 'connection lost',
  never_connected: 'not reached',
  unusable: 'answer not usable',
}

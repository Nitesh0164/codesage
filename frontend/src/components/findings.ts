import type { Category, Finding, FindingSource, Severity } from '../api/types'
import type { Tone } from './ui/badge'

/** The worst first. */
export const SEVERITIES: Record<Severity, { label: string; tone: Tone }> = {
  critical: { label: 'Critical', tone: 'danger' },
  high: { label: 'High', tone: 'high' },
  medium: { label: 'Medium', tone: 'warning' },
  low: { label: 'Low', tone: 'neutral' },
}

export const CATEGORIES: Record<Category, string> = {
  bug: 'Bug',
  security: 'Security',
  performance: 'Performance',
  maintainability: 'Maintainability',
}

export const SOURCES: Record<FindingSource, string> = {
  model: 'AI',
  ruff: 'Ruff',
  bandit: 'Bandit',
}

const ORDER = Object.keys(SEVERITIES)

export function worstFirst(findings: Finding[]): Finding[] {
  // A word this page does not know comes first: nobody can say that it is harmless.
  return [...findings].sort(
    (one, other) => ORDER.indexOf(one.severity) - ORDER.indexOf(other.severity),
  )
}

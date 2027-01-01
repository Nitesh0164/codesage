import type { AdminSettings } from '../../api/admin-types'

/** What the three states mean together, and whether calls cost money now. */
export function aiState(settings: AdminSettings): [text: string, canCost: boolean] {
  if (settings.emergency_stop.on) {
    return ['The AI is asked nothing: the emergency stop is on.', false]
  }
  if (!settings.ai_enabled) {
    return ['The AI is asked nothing: it is switched off.', false]
  }
  if (!settings.openai_live) {
    return [
      'AI is switched on, but the server does not allow real calls. A stand-in answers, and nothing is spent.',
      false,
    ]
  }
  return ['The AI is asked for real. This costs money, up to the limits below.', true]
}

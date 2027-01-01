import { visible } from '../lib/format'

/** Code from a repository or from a model: text and nothing else. It can be scrolled
    with the keyboard, so it can have the focus, and then it needs a name. */
export function CodeBlock({ name, code }: { name: string; code: string }) {
  return (
    <div
      role="region"
      aria-label={name}
      tabIndex={0}
      className="overflow-x-auto rounded-lg border bg-subtle p-3 text-ink"
    >
      <pre className="text-sm">
        <code>{visible(code)}</code>
      </pre>
    </div>
  )
}

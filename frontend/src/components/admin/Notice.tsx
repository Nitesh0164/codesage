/** Says aloud what was changed. Always there: only a change inside is announced. */
export function Notice({ text }: { text: string }) {
  return (
    <p role="status" className={text === '' ? 'sr-only' : 'rounded-lg bg-peach-50 p-3 text-sm text-ink'}>
      {text}
    </p>
  )
}

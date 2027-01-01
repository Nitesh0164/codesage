/** The text an administrator accepts, exactly as the API sends it. Plain text: what
    looks like HTML in it is shown and not used. */
export function ConsentText({ body }: { body: string }) {
  return (
    <div className="space-y-3 text-sm">
      {body
        .replaceAll('\r\n', '\n')
        .split(/\n{2,}/)
        .filter((part) => part.trim() !== '')
        .map((part, index) => (
          <Part key={index} lines={part.split('\n')} />
        ))}
    </div>
  )
}

/** A paragraph, or a list, or a list right below its first sentence. */
function Part({ lines }: { lines: string[] }) {
  const items = lines.filter((line) => line.startsWith('- '))
  const text = lines.filter((line) => !line.startsWith('- ')).join(' ')
  return (
    <>
      {text !== '' && <p>{text}</p>}
      {items.length > 0 && (
        <ul className="list-disc space-y-1 pl-5">
          {items.map((item, index) => (
            <li key={index}>{item.slice(2)}</li>
          ))}
        </ul>
      )}
    </>
  )
}

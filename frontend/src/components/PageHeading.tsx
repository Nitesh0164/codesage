import { useEffect, useRef, type ReactNode } from 'react'
import { useLocation } from 'react-router'

interface Props {
  /** For the tab of the browser. */
  title: string
  children: ReactNode
}

/** The h1 of a page. After a change of page it gets the focus: the browser does not
    notice such a change, so without this a screen reader would say nothing. */
export function PageHeading({ title, children }: Props) {
  const heading = useRef<HTMLHeadingElement>(null)
  // "default": the page that was opened first. There the browser begins at the top.
  const isFirst = useLocation().key === 'default'

  useEffect(() => {
    document.title = `${title} - CodeSage`
  }, [title])

  useEffect(() => {
    if (!isFirst) {
      heading.current?.focus()
    }
  }, [isFirst])

  return (
    <h1
      ref={heading}
      tabIndex={-1}
      className="text-2xl font-semibold wrap-anywhere sm:text-3xl"
    >
      {children}
    </h1>
  )
}

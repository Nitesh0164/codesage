// From shadcn/ui, reduced to what is used.
import { forwardRef, type ComponentProps } from 'react'

import { cn } from '../../lib/utils'

export function Card({ className, ...props }: ComponentProps<'section'>) {
  return (
    <section
      className={cn('rounded-2xl border bg-surface p-5 text-ink sm:p-6', className)}
      {...props}
    />
  )
}

// forwardRef: in React 18 a component does not get `ref` like its other props.
export const CardTitle = forwardRef<HTMLHeadingElement, ComponentProps<'h2'>>(
  function CardTitle({ className, ...props }, ref) {
    return <h2 ref={ref} className={cn('text-lg font-semibold', className)} {...props} />
  },
)

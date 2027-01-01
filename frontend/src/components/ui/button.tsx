// From shadcn/ui, with the colours of CodeSage and only the variants it uses.
import { Slot } from '@radix-ui/react-slot'
import { cva, type VariantProps } from 'class-variance-authority'
import { forwardRef, type ComponentProps } from 'react'

import { cn } from '../../lib/utils'

const buttonVariants = cva(
  'inline-flex min-h-10 items-center justify-center rounded-lg px-4 py-2 text-sm font-medium transition-colors disabled:cursor-not-allowed disabled:border-border disabled:bg-subtle disabled:text-muted',
  {
    variants: {
      variant: {
        primary: 'bg-primary text-ink hover:bg-primary-hover',
        outline: 'border bg-surface text-ink hover:bg-subtle',
        danger:
          'border border-critical bg-surface text-critical hover:bg-critical-soft',
      },
    },
    defaultVariants: { variant: 'primary' },
  },
)

interface Props extends ComponentProps<'button'>, VariantProps<typeof buttonVariants> {
  /** The child gets the looks, for example a link. */
  asChild?: boolean
}

// forwardRef: in React 18 a component does not get `ref` like its other props, and a
// dialog needs it to give the focus back.
export const Button = forwardRef<HTMLButtonElement, Props>(function Button(
  { className, variant, asChild = false, ...props },
  ref,
) {
  const classes = cn(buttonVariants({ variant }), className)
  if (asChild) {
    return <Slot ref={ref} className={classes} {...props} />
  }
  // type="button": inside a form the default would send it.
  return <button ref={ref} type="button" className={classes} {...props} />
})

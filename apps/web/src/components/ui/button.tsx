import { forwardRef, type ButtonHTMLAttributes } from 'react'
import { type VariantProps } from 'class-variance-authority'
import { buttonVariants } from './button-styles'
import { cn } from '@/lib/utils'

type Props = ButtonHTMLAttributes<HTMLButtonElement> & VariantProps<typeof buttonVariants>

export const Button = forwardRef<HTMLButtonElement, Props>(function Button({ className, variant = 'default', size = 'default', type = 'button', ...props }, ref) {
  return <button {...props} ref={ref} type={type} className={cn(buttonVariants({ variant, size, className }))} />
})
export { buttonVariants }

import { useId, useState, type ComponentProps, type ReactNode } from 'react'
import { ChevronDown as IconChevronDown } from '@/lib/icons'
import { Button } from './button'
import { Checkbox, Menu } from './harness-primitives'
import { childrenItems, layoutClasses } from './menu-options'
import { cn } from '@/lib/utils'

type FieldChange<T> = { target: T; currentTarget: T }
type Props = Pick<ComponentProps<typeof Button>, 'id' | 'disabled' | 'className' | 'title' | 'aria-label' | 'aria-labelledby'> & {
  children: ReactNode
  size?: 'sm' | 'md'
  value: string | number
  onChange: (event: FieldChange<{ value: string }>) => void
}
/** Preserve domain field callbacks while Harness Menu owns focus, keyboard and portal behavior. */
export function NativeSelect({ children, value, onChange, disabled, size, className, ...props }: Props) {
  const [open, setOpen] = useState(false)
  const items = childrenItems(children), current = String(value)
  const selected = items.find(item => item.id === current)
  return <Menu open={open} portal autoFocus selectedId={current} items={items} onClose={() => setOpen(false)} onSelect={next => {
    onChange({ target: { value: next }, currentTarget: { value: next } })
    setOpen(false)
  }} className={layoutClasses(className)} anchor={<Button {...props} type="button" size={size === 'sm' ? 'sm' : 'default'} variant="outline" disabled={disabled} className={cn('min-w-0 justify-between gap-2 [&_svg]:size-4 [&_svg]:shrink-0', className)} aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(!open)} onKeyDown={event => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') { event.preventDefault(); setOpen(true) }
  }}><span className="min-w-0 flex-1 truncate text-left">{selected?.label ?? items[0]?.label ?? '—'}</span><IconChevronDown aria-hidden="true" /></Button>} />
}

type SelectFieldProps = Omit<ComponentProps<typeof NativeSelect>, 'id' | 'aria-label' | 'aria-labelledby'> & {
  label: ReactNode
  /** Classes for the wrapper that stacks the caption above the select. */
  fieldClassName?: string
}
/**
 * Captioned NativeSelect. The caption is a non-labelable span tied by aria-labelledby: wrapping the select in a
 * <label> would forward clicks on the caption row or empty space to the select button and open its menu.
 */
export function SelectField({ label, fieldClassName, className, ...props }: SelectFieldProps) {
  const labelId = useId()
  return <div className={cn('grid gap-2 text-sm', fieldClassName)}>
    <span id={labelId}>{label}</span>
    <NativeSelect {...props} aria-labelledby={labelId} className={cn('w-full min-w-0', className)} />
  </div>
}

type ChoiceProps = Omit<ComponentProps<typeof Checkbox>, 'label' | 'onChange'> & {
  label?: string
  'aria-label'?: string
  onChange: (event: FieldChange<{ checked: boolean }>) => void
}
export function Choice({ onChange, label, 'aria-label': ariaLabel, ...props }: ChoiceProps) {
  return <Checkbox {...props} label={label ?? ariaLabel ?? ''} onChange={checked => onChange({ target: { checked }, currentTarget: { checked } })} />
}

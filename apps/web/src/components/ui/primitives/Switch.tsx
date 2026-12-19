// Switch: two-state toggle. `label` is required and has no default, so a render
// site cannot ship the control without an accessible name.

import css from './Switch.module.css'

/**
 * Render a toggle switch.
 * @param props.checked - the current state; the control is fully controlled.
 * @param props.onChange - called with the state the click asks for.
 * @param props.label - localized accessible name, owned by the render site.
 * @param props.disabled - whether the control refuses input; owners also set it
 * while a write is in flight, not only when a deployment locks the toggle.
 * @param props.title - localized hover text, typically why the toggle is locked.
 * @returns the switch element.
 */
export function Switch({ checked, onChange, label, labelledBy, disabled = false, title, className }: {
  checked: boolean
  onChange: (next: boolean) => void
  label: string
  labelledBy?: string | undefined
  disabled?: boolean
  title?: string | undefined
  className?: string | undefined
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      aria-labelledby={labelledBy}
      title={title}
      disabled={disabled}
      className={className ? `${css.switch} ${className}` : css.switch}
      onClick={() => { onChange(!checked) }}
    >
      <span className={css.thumb} />
    </button>
  )
}

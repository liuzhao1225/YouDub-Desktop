import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Input } from '@/components/ui/input'
import { useText } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { portTypeLabels, type PortType } from './workflow-port-colors'

export type NodePickerItem = { id: string; title: string; provider?: string; port: { label: string; type: PortType }; keywords: string }
// Keeps the floating panel off the canvas edges.
const EDGE_GAP = 8

function clamp(value: number, size: number, available: number) {
  return Math.max(EDGE_GAP, Math.min(value, available - size - EDGE_GAP))
}

export function PortTypeDot({ type, className }: { type: PortType; className?: string }) {
  return <span aria-hidden className={cn('workflow-port-dot', className)} data-port-type={type} />
}

/** Lists node types that can attach to the port a wire was dragged from. */
export function WorkflowNodePicker<T extends NodePickerItem>({ type, items, anchor, bounds, onPick, onClose }: {
  type: PortType; items: T[]
  anchor: { x: number; y: number }; bounds: { width: number; height: number }
  onPick(item: T): void; onClose(): void
}) {
  const tx = useText(), id = useId()
  const root = useRef<HTMLDivElement>(null)
  const optionRefs = useRef<(HTMLLIElement | null)[]>([])
  const scrollActive = useRef(false)
  const [query, setQuery] = useState(''), [active, setActive] = useState(0)
  const [size, setSize] = useState({ width: 0, height: 0 })
  const visible = useMemo(() => {
    const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
    return items.filter((item) => words.every((word) => item.keywords.includes(word)))
  }, [items, query])
  const current = Math.min(active, visible.length - 1)
  useLayoutEffect(() => {
    const element = root.current
    if (element) setSize({ width: element.offsetWidth, height: element.offsetHeight })
  }, [visible.length])
  useEffect(() => {
    if (!scrollActive.current) return
    scrollActive.current = false
    optionRefs.current[current]?.scrollIntoView?.({ block: 'nearest' })
  }, [current])
  const close = useRef(onClose)
  useEffect(() => { close.current = onClose })
  useEffect(() => {
    const dismiss = (event: PointerEvent) => { if (!root.current?.contains(event.target as globalThis.Node)) close.current() }
    window.document.addEventListener('pointerdown', dismiss, true)
    return () => window.document.removeEventListener('pointerdown', dismiss, true)
  }, [])
  const title = tx('workflow.picker.title'), listId = `${id}-list`
  return <div ref={root} role="dialog" aria-label={title} className="workflow-node-picker"
    style={{ left: clamp(anchor.x, size.width, bounds.width), top: clamp(anchor.y, size.height, bounds.height) }}
    onKeyDown={(event) => {
      if (event.nativeEvent.isComposing) return
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); onClose() }
      else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault()
        if (visible.length) {
          scrollActive.current = true
          setActive((current + (event.key === 'ArrowDown' ? 1 : visible.length - 1)) % visible.length)
        }
      } else if (event.key === 'Enter' && visible[current]) { event.preventDefault(); onPick(visible[current]) }
    }}>
    <div className="flex items-center gap-2 border-b border-border px-3 py-2">
      <span className="workflow-port-badge" data-port-type={type}><PortTypeDot type={type} />{tx(portTypeLabels[type])}</span>
      <strong className="truncate text-xs">{title}</strong>
    </div>
    <div className="p-2">
      <Input autoFocus role="combobox" aria-label={tx('workflow.picker.search')} placeholder={tx('workflow.picker.search')} aria-expanded aria-controls={listId}
        aria-autocomplete="list" aria-activedescendant={visible[current] ? `${id}-${current}` : undefined} value={query}
        onChange={(event) => { setQuery(event.target.value); setActive(0) }} />
    </div>
    {visible.length ? <ul id={listId} role="listbox" aria-label={title} className="max-h-64 overflow-auto px-1 pb-1">
      {visible.map((item, index) => <li key={item.id} id={`${id}-${index}`} ref={(el) => { optionRefs.current[index] = el }} role="option" aria-selected={index === current}
        className={cn('workflow-node-picker-option', index === current && 'workflow-node-picker-option-active')}
        onMouseDown={(event) => event.preventDefault()} onMouseMove={() => { if (index !== current) setActive(index) }} onClick={() => onPick(item)}>
        <span className="flex min-w-0 items-baseline gap-2">
          <span className="truncate text-sm">{item.title}</span>
          {item.provider && <span className="truncate text-xs text-muted-foreground">{item.provider}</span>}
        </span>
        <span className="flex min-w-0 items-center gap-1.5 text-[11px] text-muted-foreground">
          <PortTypeDot type={item.port.type} /><span className="truncate">{tx('workflow.picker.port', { port: item.port.label })}</span>
        </span>
      </li>)}
    </ul> : <p role="status" className="px-3 pb-3 text-xs text-muted-foreground">{items.length ? tx('workflow.picker.no.match') : tx('workflow.picker.empty')}</p>}
  </div>
}

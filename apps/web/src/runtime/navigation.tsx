import { createContext, useContext, type AnchorHTMLAttributes, type FocusEvent, type MouseEvent, type PointerEvent } from 'react'
import type { EventStreamClient } from '@/lib/api'

export type NavigateFn = (path: string) => void
export const NavigationContext = createContext<NavigateFn>(() => {})
export const PrefetchContext = createContext<(href: string) => void>(() => {})
export const EventsContext = createContext<EventStreamClient | undefined>(undefined)

export function useEvents(): EventStreamClient | undefined {
  return useContext(EventsContext)
}

export function Link({ href, onClick, onPointerEnter, onFocus, target, rel, ...rest }: { href: string } & Omit<AnchorHTMLAttributes<HTMLAnchorElement>, 'href'>) {
  const navigate = useContext(NavigationContext)
  const prefetch = useContext(PrefetchContext)
  function handleClick(event: MouseEvent<HTMLAnchorElement>) {
    onClick?.(event)
    if (event.defaultPrevented || target === '_blank' || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return
    if (/^(?:https?:|mailto:|tel:)/i.test(href)) return
    event.preventDefault()
    navigate(href)
  }
  function handlePointerEnter(event: PointerEvent<HTMLAnchorElement>) {
    onPointerEnter?.(event)
    if (target !== '_blank' && !/^(?:https?:|mailto:|tel:)/i.test(href)) prefetch(href)
  }
  function handleFocus(event: FocusEvent<HTMLAnchorElement>) {
    onFocus?.(event)
    if (target !== '_blank' && !/^(?:https?:|mailto:|tel:)/i.test(href)) prefetch(href)
  }
  return <a href={href} target={target} rel={rel} onClick={handleClick} onPointerEnter={handlePointerEnter} onFocus={handleFocus} {...rest} />
}

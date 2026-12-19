export function createStore<T>(initial: () => T) {
  let current = initial()
  const listeners = new Set<() => void>()
  return {
    getState: () => current,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    setState(next: Partial<T> | T | ((state: T) => Partial<T> | T), replace = false) {
      const update = typeof next === 'function' ? (next as (value: T) => Partial<T> | T)(current) : next
      const resolved = replace ? (update as T) : { ...current, ...update }
      if (Object.is(resolved, current)) return
      current = resolved
      listeners.forEach((listener) => listener())
    },
  }
}

export type StoreApi<T> = ReturnType<typeof createStore<T>>

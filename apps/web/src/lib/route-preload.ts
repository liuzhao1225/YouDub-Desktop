/** Centralized lazy-chunk loaders so React.lazy and hover/idle prefetch share the exact same import promises. */

export const loadLibraryModule = () => import('@/plugin/builtin/library')
export const loadWorkflowTaskModule = () => import('@/plugin/builtin/workflow-task')
export const loadWorkflowCanvasModule = () => import('@/plugin/builtin/workflow-canvas')
export const loadSettingsResourcesModule = () => import('@/components/settings-resources')
export const loadSettingsModalModule = () => import('@/components/settings/SettingsModal')

export function preloadRouteChunks(href: string): void {
  const pathname = href.split('?')[0].replace(/\/+$/, '') || '/'
  if (pathname === '/tasks') {
    void loadLibraryModule()
    return
  }
  if (/^\/tasks\/[^/]+\/nodes\/[^/]+$/.test(pathname)) {
    void loadWorkflowTaskModule()
    return
  }
  if (/^\/tasks\/[^/]+$/.test(pathname)) {
    void loadLibraryModule()
    void loadWorkflowTaskModule()
    return
  }
  if (pathname === '/workflows' || pathname.startsWith('/workflows/')) {
    void loadWorkflowCanvasModule()
    return
  }
  if (pathname === '/resources' || pathname === '/settings/resources') {
    void loadSettingsResourcesModule()
    return
  }
  if (pathname === '/settings' || pathname === '/settings/models') {
    void loadSettingsModalModule()
  }
}

export function scheduleIdleWarmup(task: () => void, timeoutMs = 800): () => void {
  if (typeof window === 'undefined') return () => {}
  const idle = (window as Window & {
    requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number
    cancelIdleCallback?: (id: number) => void
  })
  if (typeof idle.requestIdleCallback === 'function') {
    const id = idle.requestIdleCallback(task, { timeout: timeoutMs })
    return () => idle.cancelIdleCallback?.(id)
  }
  const timer = setTimeout(task, Math.min(timeoutMs, 400))
  return () => clearTimeout(timer)
}

import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type MutableRefObject,
  type ReactNode,
} from 'react'
import { createApiRequest, EventStreamClient } from '@/lib/api'
import { getDesktopBridge } from '@/lib/desktop-bridge'
import { installWindowDragRecall } from '@/lib/window-drag-recall'
import { LanguageProvider, useI18n, useText } from '@/lib/i18n'
import { Moon, Sun, SunMoon } from '@/lib/icons'
import { ThemeProvider, useTheme, type ThemePreference } from '@/lib/theme'
import type { UiLanguage } from '@/locales'
import type { Request as ApiRequest } from '@/plugin/runtime/types'
import {
  createFeatures,
  FeatureProvider,
  useFeatures,
  type SlotRegistry,
} from '@/runtime/features'
import { NavigationContext, PrefetchContext } from '@/runtime/navigation'
import {
  loadLibraryModule,
  loadSettingsModalModule,
  loadSettingsResourcesModule,
  loadWorkflowCanvasModule,
  loadWorkflowTaskModule,
  scheduleIdleWarmup,
} from '@/lib/route-preload'
import { matchRoute } from '@/plugin/domain-helpers'
import type { NodeDetailProps, NodeEditorProps, PanelProps, SlotMap, TaskPage } from '@/plugin/sdk'
import { Studio } from '@/plugin/builtin/studio'
import { WorkflowLibrary, WorkflowRoute } from '@/plugin/builtin/workflows'
import { SynthesizeNodeEditor } from '@/plugin/builtin/workflow-settings'
import { SetupGate } from '@/components/setup-gate'
import type { SettingsTab } from '@/lib/settings-navigation'
import { SettingsActionContext, type SettingsFocusSection } from '@/lib/settings-navigation'
import { AppShell } from '@/components/shell/AppShell'
import { Page } from '@/components/page-layout'
import { Button } from '@/components/ui/button'
import { taskNeedsPolling } from '@/plugin/runtime/query'

// Only Studio paints on first load; heavy routes, the settings modal, and WorkflowCanvas load on demand or on hover/idle.
const Library = lazy(() => loadLibraryModule().then((m) => ({ default: m.Library })))
const TaskDetail = lazy(() => loadLibraryModule().then((m) => ({ default: m.TaskDetail })))
const TaskNodePage = lazy(() => loadWorkflowTaskModule().then((m) => ({ default: m.TaskNodePage })))
const TaskWorkflowPanel = lazy(() => loadWorkflowTaskModule().then((m) => ({ default: m.TaskWorkflowPanel })))
const TranscriptNodeDetails = lazy(() => loadWorkflowTaskModule().then((m) => ({ default: m.TranscriptNodeDetails })))
const TranslationNodeDetails = lazy(() => loadWorkflowTaskModule().then((m) => ({ default: m.TranslationNodeDetails })))
const SettingsResources = lazy(() => loadSettingsResourcesModule().then((m) => ({ default: m.SettingsResources })))
const SettingsModal = lazy(() => loadSettingsModalModule().then((m) => ({ default: m.SettingsModal })))

function RouteFallback() {
  return (
    <Page>
      <div className="space-y-4 py-2" aria-busy="true">
        <div className="h-7 w-44 animate-pulse rounded-lg bg-accent" />
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {[0, 1, 2].map((i) => (
            <div key={i} className="h-36 animate-pulse rounded-xl border border-border bg-accent/60" />
          ))}
        </div>
      </div>
    </Page>
  )
}

interface RouterLocation {
  pathname: string
  search: string
}

interface RemoteSettings {
  ui_language?: string
  theme?: string
}

const VALID_THEMES = new Set<ThemePreference>(['system', 'light', 'dark'])
const VALID_LANGUAGES = new Set<UiLanguage>(['zh', 'en', 'ja'])
const THEME_ORDER: readonly ThemePreference[] = ['system', 'light', 'dark']

function normalizePathname(raw: string): string {
  if (!raw || raw === '/') return '/'
  return raw.length > 1 && raw.endsWith('/') ? raw.slice(0, -1) : raw
}

function parseHref(href: string): RouterLocation {
  if (typeof window === 'undefined') {
    const [pathPart, searchPart = ''] = href.split('?')
    return {
      pathname: normalizePathname(pathPart || '/'),
      search: searchPart ? `?${searchPart}` : '',
    }
  }
  const url = new URL(href, window.location.origin)
  return {
    pathname: normalizePathname(url.pathname),
    search: url.search,
  }
}

function readSettingsFocusSection(search: string): SettingsFocusSection | undefined {
  const section = new URLSearchParams(search).get('section')
  return section === 'volcengine' || section === 'proxy' || section === 'youtube-cookies' ? section : undefined
}

function readInitialRouterState(): {
  location: RouterLocation
  initialModal: { open: boolean; tab: SettingsTab; focusSection?: SettingsFocusSection }
} {
  if (typeof window === 'undefined') {
    return {
      location: { pathname: '/', search: '' },
      initialModal: { open: false, tab: 'general' },
    }
  }
  const pathname = normalizePathname(window.location.pathname)
  if (pathname === '/settings') {
    window.history.replaceState(null, '', '/')
    return {
      location: { pathname: '/', search: '' },
      initialModal: { open: true, tab: 'general' },
    }
  }
  if (pathname === '/settings/models') {
    const focusSection = readSettingsFocusSection(window.location.search)
    window.history.replaceState(null, '', '/')
    return {
      location: { pathname: '/', search: '' },
      initialModal: { open: true, tab: 'llm', focusSection },
    }
  }
  return {
    location: { pathname, search: window.location.search },
    initialModal: { open: false, tab: 'general' },
  }
}

function BoundTaskWorkflowPanel(props: PanelProps) {
  const { request, navigate, useQuery } = useFeatures()
  return (
    <Suspense fallback={null}>
      <TaskWorkflowPanel {...props} request={request} navigate={navigate} useQuery={useQuery} />
    </Suspense>
  )
}

function BoundSynthesizeNodeEditor(props: NodeEditorProps) {
  const { useSlot } = useFeatures()
  return <SynthesizeNodeEditor {...props} useSlot={useSlot} />
}

function BoundTranscriptNodeDetails(props: NodeDetailProps) {
  return (
    <Suspense fallback={null}>
      <TranscriptNodeDetails {...props} />
    </Suspense>
  )
}

function BoundTranslationNodeDetails(props: NodeDetailProps) {
  return (
    <Suspense fallback={null}>
      <TranslationNodeDetails {...props} />
    </Suspense>
  )
}

export const builtinSlots: SlotRegistry = {
  list<K extends keyof SlotMap>(slot: K): SlotMap[K][] {
    if (slot === 'task.detail.panels') {
      return [{ id: 'youdub.task.workflow', component: BoundTaskWorkflowPanel }] as SlotMap[K][]
    }
    if (slot === 'workflow.node.editors') {
      return [{ id: 'youdub.synthesize', component: BoundSynthesizeNodeEditor }] as SlotMap[K][]
    }
    if (slot === 'workflow.node.details') {
      return [
        { id: 'youdub.transcript', component: BoundTranscriptNodeDetails },
        { id: 'youdub.translation', component: BoundTranslationNodeDetails },
      ] as SlotMap[K][]
    }
    return []
  },
}

function SetupThemeControl() {
  const tx = useText()
  const { theme, resolvedTheme, setTheme } = useTheme()
  const nextTheme = THEME_ORDER[(THEME_ORDER.indexOf(theme) + 1) % THEME_ORDER.length]
  const label = tx('client.theme.control', { current: tx(`client.theme.${theme}`) })
  const Icon = theme === 'system' ? SunMoon : resolvedTheme === 'dark' ? Moon : Sun
  return (
    <Button
      type="button"
      size="sm"
      variant="ghost"
      aria-label={label}
      title={label}
      onClick={() => setTheme(nextTheme)}
    >
      <Icon className="size-4" />
      <span>{tx(`client.theme.${theme}`)}</span>
    </Button>
  )
}

function Workbench({
  request,
  events,
  syncingSettingsRef,
  modalOpenRef,
  openSettingsHandlerRef,
  pendingOpenSettingsRef,
}: {
  request: ApiRequest
  events: EventStreamClient
  syncingSettingsRef: MutableRefObject<boolean>
  modalOpenRef: MutableRefObject<boolean>
  openSettingsHandlerRef: MutableRefObject<(() => void) | null>
  pendingOpenSettingsRef: MutableRefObject<boolean>
}) {
  const tx = useText()
  const { language, setLanguage } = useI18n()
  const { theme, setTheme } = useTheme()

  const languageRef = useRef(language)
  const themeRef = useRef(theme)

  useEffect(() => {
    languageRef.current = language
  }, [language])

  useEffect(() => {
    themeRef.current = theme
  }, [theme])

  const [controller] = useState(() => {
    const initial = readInitialRouterState()
    let currentLocation: RouterLocation = initial.location
    let currentModal = initial.initialModal
    const locationListeners = new Set<() => void>()
    const modalListeners = new Set<() => void>()
    const blockers = new Set<(path: string) => Promise<boolean>>()

    const notifyLocation = () => locationListeners.forEach((fn) => fn())
    const notifyModal = () => modalListeners.forEach((fn) => fn())

    const runBlockers = async (targetHref: string): Promise<boolean> => {
      for (const blocker of [...blockers]) {
        if (!(await blocker(targetHref))) return false
      }
      return true
    }

    const blockNavigation = (handler: (path: string) => Promise<boolean>) => {
      blockers.add(handler)
      return () => {
        blockers.delete(handler)
      }
    }

    const navigate = (href: string) => {
      const next = parseHref(href)
      if (next.pathname === '/settings') {
        currentModal = { open: true, tab: 'general' }
        notifyModal()
        return
      }
      if (next.pathname === '/settings/models') {
        currentModal = { open: true, tab: 'llm', focusSection: readSettingsFocusSection(next.search) }
        notifyModal()
        return
      }
      const targetHref = `${next.pathname}${next.search}`
      const currentHref = `${currentLocation.pathname}${currentLocation.search}`
      if (targetHref === currentHref) return

      // Fast-path synchronous navigation when no unsaved-changes guard is active (zero microtask hop).
      if (blockers.size === 0) {
        if (typeof window !== 'undefined') {
          window.history.pushState(null, '', targetHref)
        }
        currentLocation = next
        notifyLocation()
        return
      }

      void runBlockers(targetHref).then((allowed) => {
        if (!allowed) return
        if (typeof window !== 'undefined') {
          window.history.pushState(null, '', targetHref)
        }
        currentLocation = next
        notifyLocation()
      })
    }

    const handlePopState = () => {
      if (typeof window === 'undefined') return
      const next = parseHref(`${window.location.pathname}${window.location.search}`)
      const currentHref = `${currentLocation.pathname}${currentLocation.search}`
      if (next.pathname === '/settings' || next.pathname === '/settings/models') {
        const tab: SettingsTab = next.pathname === '/settings/models' ? 'llm' : 'general'
        window.history.replaceState(null, '', currentHref)
        currentModal = {
          open: true,
          tab,
          focusSection: tab === 'llm' ? readSettingsFocusSection(next.search) : undefined,
        }
        notifyModal()
        return
      }
      const targetHref = `${next.pathname}${next.search}`
      if (targetHref === currentHref) return
      void runBlockers(targetHref).then((allowed) => {
        if (!allowed) {
          window.history.pushState(null, '', currentHref)
          return
        }
        currentLocation = next
        notifyLocation()
      })
    }

    return {
      getLocation: () => currentLocation,
      subscribeLocation: (listener: () => void) => {
        locationListeners.add(listener)
        return () => {
          locationListeners.delete(listener)
        }
      },
      getModal: () => currentModal,
      subscribeModal: (listener: () => void) => {
        modalListeners.add(listener)
        return () => {
          modalListeners.delete(listener)
        }
      },
      openSettings: (tab: SettingsTab = 'general', focusSection?: SettingsFocusSection) => {
        currentModal = { open: true, tab, focusSection }
        notifyModal()
      },
      closeSettings: () => {
        currentModal = { open: false, tab: currentModal.tab }
        notifyModal()
      },
      handlePopState,
      features: createFeatures(navigate, blockNavigation, request, builtinSlots, events),
    }
  })

  const location = useSyncExternalStore(controller.subscribeLocation, controller.getLocation, controller.getLocation)
  const settingsModal = useSyncExternalStore(controller.subscribeModal, controller.getModal, controller.getModal)
  const features = controller.features
  // Reuse the Studio tasks query so Sidebar reflects live awaiting-review / running counts across all pages with zero extra requests.
  const recentTasks = features.useQuery<TaskPage>('/api/tasks?limit=12&offset=0', 3000, (page) => page.items.some(taskNeedsPolling))
  const taskBadge = useMemo(() => {
    const items = recentTasks.data?.items ?? []
    let awaitingReview = 0
    let running = 0
    for (const item of items) {
      if (item.status === 'paused' || item.steps.some((step) => step.status === 'awaiting_review')) awaitingReview += 1
      else if (['queued', 'running', 'waiting', 'cancelling'].includes(item.status)) running += 1
    }
    return { awaitingReview, running }
  }, [recentTasks.data])

  // Idle warmup: preload common route chunks & lightweight views once first paint settles so subsequent tab clicks paint in <2 ms.
  useEffect(() => {
    return scheduleIdleWarmup(() => {
      void loadLibraryModule()
      void loadSettingsResourcesModule()
      void loadSettingsModalModule()
      void loadWorkflowCanvasModule()
      features.prefetchRoute?.('/tasks')
      features.prefetchRoute?.('/resources')
    })
  }, [features])

  // The settings modal chunk loads the first time it opens and stays mounted afterwards so it can animate closed.
  const [settingsMounted, setSettingsMounted] = useState(settingsModal.open)
  if (settingsModal.open && !settingsMounted) setSettingsMounted(true)

  useEffect(() => {
    modalOpenRef.current = settingsModal.open
  }, [modalOpenRef, settingsModal.open])

  useEffect(() => {
    if (typeof window === 'undefined') return
    window.addEventListener('popstate', controller.handlePopState)
    return () => window.removeEventListener('popstate', controller.handlePopState)
  }, [controller])

  useEffect(() => {
    const open = () => controller.openSettings('general')
    openSettingsHandlerRef.current = open
    if (pendingOpenSettingsRef.current) {
      pendingOpenSettingsRef.current = false
      open()
    }
    return () => {
      if (openSettingsHandlerRef.current === open) {
        openSettingsHandlerRef.current = null
      }
    }
  }, [controller, openSettingsHandlerRef, pendingOpenSettingsRef])

  useEffect(() => {
    events.start()
    return () => events.stop()
  }, [events])

  useEffect(() => {
    let cancelled = false
    let sawRemoteEvent = false
    const applyRemoteSettings = (remote: RemoteSettings | null | undefined) => {
      if (!remote) return
      syncingSettingsRef.current = true
      try {
        if (remote.ui_language && VALID_LANGUAGES.has(remote.ui_language) && remote.ui_language !== languageRef.current) {
          setLanguage(remote.ui_language)
        }
        if (remote.theme && VALID_THEMES.has(remote.theme as ThemePreference) && remote.theme !== themeRef.current) {
          setTheme(remote.theme as ThemePreference)
        }
      } finally {
        syncingSettingsRef.current = false
      }
    }

    const onSettingsEvent = (remote: RemoteSettings | null | undefined) => {
      if (remote) sawRemoteEvent = true
      applyRemoteSettings(remote)
    }

    void request<RemoteSettings>('/api/settings')
      .then((remote) => {
        if (!cancelled && !sawRemoteEvent) applyRemoteSettings(remote)
      })
      .catch(() => undefined)
    // The server publishes the complete settings view with every update, so no refetch is needed.
    const unsubscribe = events.on('settings.updated', onSettingsEvent)
    return () => {
      cancelled = true
      unsubscribe()
    }
  }, [events, request, setLanguage, setTheme, syncingSettingsRef])

  const openGeneralSettings = useCallback(() => {
    controller.openSettings('general')
  }, [controller])

  const closeSettingsModal = useCallback(() => {
    controller.closeSettings()
  }, [controller])

  const routeContent = useMemo<ReactNode>(() => {
    const { pathname, search } = location
    if (pathname === '/') {
      return (
        <Studio
          draftStore={features.draftStore}
          request={features.request}
          navigate={features.navigate}
          useQuery={features.useQuery}
          useSlot={features.useSlot}
          useWorkflowDocuments={features.useWorkflowDocuments}
          useWorkflowResources={features.useWorkflowResources}
        />
      )
    }
    if (pathname === '/tasks') {
      return <Library useQuery={features.useQuery} navigate={features.navigate} />
    }
    const taskDetailParams = matchRoute(pathname, '/tasks/:id')
    if (taskDetailParams) {
      return (
        <TaskDetail
          params={taskDetailParams}
          request={features.request}
          navigate={features.navigate}
          useQuery={features.useQuery}
          useSlot={features.useSlot}
        />
      )
    }
    const taskNodeParams = matchRoute(pathname, '/tasks/:id/nodes/:nodeId')
    if (taskNodeParams) {
      return (
        <TaskNodePage
          submissionStore={features.submissionStore}
          params={taskNodeParams}
          request={features.request}
          navigate={features.navigate}
          blockNavigation={features.blockNavigation}
          useQuery={features.useQuery}
          useSlot={features.useSlot}
        />
      )
    }
    if (pathname === '/workflows') {
      return (
        <WorkflowLibrary
          request={features.request}
          navigate={features.navigate}
          useWorkflowDocuments={features.useWorkflowDocuments}
        />
      )
    }
    const workflowNodeParams = matchRoute(pathname, '/workflows/:id/nodes/:nodeId')
    if (workflowNodeParams) {
      return (
        <WorkflowRoute
          key={`${workflowNodeParams.id}:${workflowNodeParams.nodeId}`}
          params={{ ...workflowNodeParams, __search: search }}
          request={features.request}
          navigate={features.navigate}
          blockNavigation={features.blockNavigation}
          useQuery={features.useQuery}
          useSlot={features.useSlot}
          useWorkflowResources={features.useWorkflowResources}
        />
      )
    }
    const workflowParams = matchRoute(pathname, '/workflows/:id')
    if (workflowParams) {
      return (
        <WorkflowRoute
          key={`${workflowParams.id}:`}
          params={{ ...workflowParams, __search: search }}
          request={features.request}
          navigate={features.navigate}
          blockNavigation={features.blockNavigation}
          useQuery={features.useQuery}
          useSlot={features.useSlot}
          useWorkflowResources={features.useWorkflowResources}
        />
      )
    }
    if (pathname === '/resources' || pathname === '/settings/resources') {
      return (
        <Page>
          <SettingsResources
            request={features.request}
            controller={features.resourcesController}
            title={tx('client.resources')}
            events={events}
            onOpenSettings={controller.openSettings}
            onNavigate={features.navigate}
          />
        </Page>
      )
    }
    return (
      <Page>
        <div className="flex flex-col items-center gap-4 py-16 text-center">
          <p className="text-sm text-muted-foreground">{tx('client.pageNotFound')}</p>
          <Button variant="outline" onClick={() => features.navigate('/')}>
            {tx('client.backToWorkbench')}
          </Button>
        </div>
      </Page>
    )
  }, [controller, events, features, location, tx])

  return (
    <NavigationContext.Provider value={features.navigate}>
      <PrefetchContext.Provider value={features.prefetchRoute ?? (() => {})}>
        <SettingsActionContext.Provider value={controller.openSettings}>
          <FeatureProvider value={features}>
            <AppShell
              pathname={location.pathname}
              onNavigate={features.navigate}
              onPrefetch={features.prefetchRoute}
              onOpenSettings={openGeneralSettings}
              taskBadge={taskBadge}
            >
              <Suspense fallback={<RouteFallback />}>{routeContent}</Suspense>
            </AppShell>
            {settingsMounted && (
              <Suspense fallback={null}>
                <SettingsModal
                  open={settingsModal.open}
                  onClose={closeSettingsModal}
                  initialTab={settingsModal.tab}
                  focusSection={settingsModal.focusSection}
                  request={features.request}
                />
              </Suspense>
            )}
          </FeatureProvider>
        </SettingsActionContext.Provider>
      </PrefetchContext.Provider>
    </NavigationContext.Provider>
  )
}

export function App() {
  const [request] = useState(() => createApiRequest())
  const [events] = useState(() => new EventStreamClient())
  const syncingSettingsRef = useRef(false)
  const modalOpenRef = useRef(false)
  const openSettingsHandlerRef = useRef<(() => void) | null>(null)
  const pendingOpenSettingsRef = useRef(false)

  useEffect(() => installWindowDragRecall({ document }), [])

  useEffect(() => {
    return getDesktopBridge()?.onOpenSettings?.(() => {
      if (openSettingsHandlerRef.current) {
        openSettingsHandlerRef.current()
      } else {
        pendingOpenSettingsRef.current = true
      }
    })
  }, [])

  const handleThemeChange = useCallback((next: ThemePreference) => {
    if (syncingSettingsRef.current || modalOpenRef.current) return
    void request('/api/settings', {
      method: 'PATCH',
      body: JSON.stringify({ theme: next }),
    }).catch(() => undefined)
  }, [request])

  const handleLanguageChange = useCallback((next: UiLanguage) => {
    if (syncingSettingsRef.current || modalOpenRef.current) return
    void request('/api/settings', {
      method: 'PATCH',
      body: JSON.stringify({ ui_language: next }),
    }).catch(() => undefined)
  }, [request])

  const pickDirectory = getDesktopBridge()?.pickDirectory

  return (
    <ThemeProvider onChangeTheme={handleThemeChange}>
      <LanguageProvider onChangeLanguage={handleLanguageChange}>
        <SetupGate
          request={request}
          screenProps={{
            wordmarkSrc: '/youdub-logo.svg',
            themeControl: <SetupThemeControl />,
            pickDirectory,
          }}
        >
          <Workbench
            request={request}
            events={events}
            syncingSettingsRef={syncingSettingsRef}
            modalOpenRef={modalOpenRef}
            openSettingsHandlerRef={openSettingsHandlerRef}
            pendingOpenSettingsRef={pendingOpenSettingsRef}
          />
        </SetupGate>
      </LanguageProvider>
    </ThemeProvider>
  )
}

export default App

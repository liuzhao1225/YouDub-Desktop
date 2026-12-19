import { useContext, useState, type MouseEvent } from 'react'
import { BrandGithub, HardDrive, ListVideo, MessageReport, Moon, RefreshCw, Sparkles, Sun, SunMoon, Workflow } from '@/lib/icons'
import {
  IconNewChatOutlineRegular,
  IconPanelLeftOutlineRegular,
  IconSettingsOutlineMedium,
} from '@/components/ui/primitives/icons/index.tsx'
import { Menu } from '@/components/ui/primitives/Menu'
import { Tooltip } from '@/components/ui/primitives/Tooltip'
import { BrandMark } from '@/components/brand/brand-mark'
import { useText } from '@/lib/i18n'
import { useTheme, type ThemePreference } from '@/lib/theme'
import { formatDesktopUpdateText } from '@/lib/use-desktop-updates'
import { NavigationContext, PrefetchContext } from '@/runtime/navigation'
import type { DesktopUpdateState } from '@/lib/desktop-bridge'
import { cn } from '@/lib/utils'
import css from './SidebarRoot.module.css'

export interface SidebarProps {
  pathname: string
  collapsed: boolean
  width?: number
  isDarwin?: boolean
  railIn?: boolean
  updateState?: DesktopUpdateState | null
  taskBadge?: { awaitingReview: number; running: number }
  onQuitAndInstall?: () => void
  onToggleCollapse: () => void
  onOpenSettings: () => void
  onNavigate?: (path: string) => void
  onPrefetch?: (path: string) => void
}

const FEEDBACK_URL = 'https://github.com/liuzhao1225/YouDub-Desktop/issues'
const GITHUB_URL = 'https://github.com/liuzhao1225/YouDub-Desktop'

function ThemeIcon({ theme }: { theme: ThemePreference }) {
  if (theme === 'light') return <Sun className="size-4" />
  if (theme === 'dark') return <Moon className="size-4" />
  return <SunMoon className="size-4" />
}

export function Sidebar({
  pathname,
  collapsed,
  width,
  isDarwin = false,
  railIn = false,
  updateState,
  taskBadge,
  onQuitAndInstall,
  onToggleCollapse,
  onOpenSettings,
  onNavigate,
  onPrefetch,
}: SidebarProps) {
  const tx = useText()
  const { theme, setTheme } = useTheme()
  const contextNavigate = useContext(NavigationContext)
  const contextPrefetch = useContext(PrefetchContext)
  const [themeMenuOpen, setThemeMenuOpen] = useState(false)

  function go(path: string) {
    if (onNavigate) onNavigate(path)
    else contextNavigate(path)
  }

  function warm(path: string) {
    if (onPrefetch) onPrefetch(path)
    else contextPrefetch(path)
  }

  function handleLinkClick(event: MouseEvent<HTMLAnchorElement>, path: string) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return
    event.preventDefault()
    go(path)
  }

  const navItems = [
    {
      path: '/',
      label: tx('client.workbench'),
      icon: Sparkles,
      active: pathname === '/',
    },
    {
      path: '/tasks',
      label: tx('client.library'),
      icon: ListVideo,
      active: pathname === '/tasks' || pathname.startsWith('/tasks/'),
    },
    {
      path: '/workflows',
      label: tx('client.workflows'),
      icon: Workflow,
      active: pathname === '/workflows' || pathname.startsWith('/workflows/'),
    },
    {
      path: '/resources',
      label: tx('client.resources'),
      icon: HardDrive,
      active: pathname === '/resources' || pathname.startsWith('/settings/resources'),
    },
  ]

  const toggleLabel = collapsed ? tx('nav.expandSidebar') : tx('nav.collapseSidebar')
  const showUpdatePill = updateState && (updateState.status === 'downloading' || updateState.status === 'downloaded')
  const updateReady = updateState?.status === 'downloaded'
  const updateDownloading = updateState?.status === 'downloading'
  const updateLabel = formatDesktopUpdateText(updateState ?? null, tx)
  const themeControlLabel = tx('client.theme.control', { current: tx(`client.theme.${theme}`) })
  const tooltipSide = collapsed ? 'right' : 'top'

  return (
    <aside
      className={cn(
        css.root,
        collapsed && css.collapsed,
        !collapsed && css.wide,
        collapsed && railIn && css.railIn,
      )}
      style={!collapsed && width ? { width: `${width}px` } : undefined}
    >
      {isDarwin && !collapsed && (
        <div className={css.topStrip} data-window-drag>
          <Tooltip label={toggleLabel} side="right" delayMs={500} portal>
            <button
              type="button"
              className={cn(css.iconButton, css.toggle)}
              aria-label={toggleLabel}
              onClick={onToggleCollapse}
            >
              <IconPanelLeftOutlineRegular size={16} />
            </button>
          </Tooltip>
        </div>
      )}

      <div className={css.logoRow} data-window-drag={isDarwin ? '' : undefined}>
        {collapsed ? (
          <Tooltip label={toggleLabel} side="right" delayMs={500} portal>
            <button
              type="button"
              className={cn(css.iconButton, css.toggle)}
              aria-label={toggleLabel}
              onClick={onToggleCollapse}
            >
              <span className={css.railMark}>
                <BrandMark animated className="h-6 w-auto" />
              </span>
              <span className={css.panelIcon}>
                <IconPanelLeftOutlineRegular size={16} />
              </span>
            </button>
          </Tooltip>
        ) : (
          <>
            {isDarwin ? (
              <span className={css.brand}>
                <BrandMark animated wordmark wordmarkSrc="/youdub-logo.svg" className="h-8 w-auto" />
              </span>
            ) : (
              <button
                type="button"
                className={css.brand}
                onClick={() => go('/')}
                aria-label="YouDub"
              >
                <BrandMark animated wordmark wordmarkSrc="/youdub-logo.svg" className="h-8 w-auto" />
              </button>
            )}
            {!isDarwin && (
              <Tooltip label={toggleLabel} side="right" delayMs={500} portal>
                <button
                  type="button"
                  className={cn(css.iconButton, css.toggle)}
                  aria-label={toggleLabel}
                  onClick={onToggleCollapse}
                >
                  <IconPanelLeftOutlineRegular size={16} />
                </button>
              </Tooltip>
            )}
          </>
        )}
      </div>

      <Tooltip label={tx('nav.newTask')} side="right" delayMs={500} portal disabled={!collapsed}>
        <button
          type="button"
          className={css.newSession}
          aria-label={tx('nav.newTask')}
          onClick={() => go('/')}
        >
          <span className={css.newSessionContent}>
            <IconNewChatOutlineRegular size={16} />
            {!collapsed && (
              <span className={css.newSessionLabelMask}>
                <span className={css.newSessionLabel}>{tx('nav.newTask')}</span>
              </span>
            )}
          </span>
        </button>
      </Tooltip>

      <nav aria-label={tx('nav.primary')} className={css.panelList}>
        {navItems.map((item) => {
          const Icon = item.icon
          const reviewCount = item.path === '/tasks' ? (taskBadge?.awaitingReview ?? 0) : 0
          const runningCount = item.path === '/tasks' ? (taskBadge?.running ?? 0) : 0
          const badgeCount = reviewCount > 0 ? reviewCount : runningCount
          const badgeTone = reviewCount > 0 ? 'bg-status-warning/20 text-status-warning-fg' : 'bg-status-running/15 text-status-running-fg'
          const badgeDot = reviewCount > 0 ? 'bg-status-warning-fg' : 'bg-status-running-fg'
          return (
            <Tooltip key={item.path} label={item.label} side="right" delayMs={500} portal disabled={!collapsed}>
              <a
                href={item.path}
                aria-label={item.label}
                aria-current={item.active ? 'page' : undefined}
                onPointerEnter={() => warm(item.path)}
                onFocus={() => warm(item.path)}
                onPointerDown={() => warm(item.path)}
                onClick={(event) => handleLinkClick(event, item.path)}
                className={cn(css.panelRow, item.active && css.panelActive, 'relative no-underline')}
              >
                <span className={css.panelGlyph}>
                  <Icon className="size-4" />
                </span>
                {!collapsed && <span className={css.panelTitle}>{item.label}</span>}
                {badgeCount > 0 && (collapsed ? (
                  <span aria-hidden="true" className={cn('absolute right-1.5 top-1.5 size-2 rounded-full ring-2 ring-background', badgeDot)} />
                ) : (
                  <span aria-hidden="true" className={cn('ml-auto inline-flex min-w-5 items-center justify-center rounded-full px-1.5 py-0.5 text-[11px] font-medium tabular-nums', badgeTone)}>
                    {badgeCount}
                  </span>
                ))}
              </a>
            </Tooltip>
          )
        })}
      </nav>

      <div className={css.regionArea} />

      <div className={css.footArea}>
        {showUpdatePill && (
          <div className={cn(css.footerActions, 'mb-1')}>
            <button
              type="button"
              onClick={() => {
                if (updateReady) onQuitAndInstall?.()
                else onOpenSettings()
              }}
              aria-label={updateLabel}
              title={updateLabel}
              className={cn(
                css.panelRow,
                !collapsed && 'w-full',
                updateReady
                  ? 'bg-status-success/15 text-status-success-fg hover:bg-status-success/20'
                  : 'bg-status-running/15 text-status-running-fg hover:bg-status-running/20',
              )}
            >
              <span className={css.panelGlyph}>
                <RefreshCw className={cn('size-4', updateDownloading && 'animate-spin')} />
              </span>
              {!collapsed && <span className={css.panelTitle}>{updateLabel}</span>}
            </button>
          </div>
        )}

        <div className={collapsed ? 'flex flex-col items-center gap-1' : 'flex items-center gap-1 pt-2'}>
          <Tooltip label={tx('client.settings')} side={tooltipSide} portal>
            <button
              type="button"
              onPointerEnter={() => warm('/settings')}
              onFocus={() => warm('/settings')}
              onClick={onOpenSettings}
              aria-label={tx('client.settings')}
              className={css.iconButton}
            >
              <IconSettingsOutlineMedium size={16} />
            </button>
          </Tooltip>

          <Menu
            open={themeMenuOpen}
            onClose={() => setThemeMenuOpen(false)}
            portal
            autoFocus
            side={collapsed ? 'bottom' : 'top'}
            align="start"
            selectedId={theme}
            items={[
              { id: 'light', label: tx('client.theme.light'), icon: <Sun className="size-4" /> },
              { id: 'dark', label: tx('client.theme.dark'), icon: <Moon className="size-4" /> },
              { id: 'system', label: tx('client.theme.system'), icon: <SunMoon className="size-4" /> },
            ]}
            onSelect={(id) => {
              setTheme(id as ThemePreference)
              setThemeMenuOpen(false)
            }}
            anchor={
              <Tooltip label={themeControlLabel} side={tooltipSide} portal disabled={themeMenuOpen}>
                <button
                  type="button"
                  onClick={() => setThemeMenuOpen((current) => !current)}
                  aria-label={themeControlLabel}
                  aria-haspopup="menu"
                  aria-expanded={themeMenuOpen}
                  className={css.iconButton}
                >
                  <ThemeIcon theme={theme} />
                </button>
              </Tooltip>
            }
          />

          <Tooltip label={tx('client.feedback')} side={tooltipSide} portal>
            <a
              href={FEEDBACK_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={tx('client.feedback')}
              className={cn(css.iconButton, 'no-underline')}
            >
              <MessageReport className="size-4" />
            </a>
          </Tooltip>

          <Tooltip label="GitHub" side={tooltipSide} portal>
            <a
              href={GITHUB_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="GitHub"
              className={cn(css.iconButton, 'no-underline')}
            >
              <BrandGithub className="size-4" />
            </a>
          </Tooltip>
        </div>
      </div>
    </aside>
  )
}

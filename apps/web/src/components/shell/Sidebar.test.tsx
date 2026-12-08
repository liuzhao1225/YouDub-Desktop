import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { createMockDesktopBridge } from '@/test/desktop-bridge'
import { ThemeProvider } from '@/lib/theme'
import type { DesktopUpdateState } from '@/lib/desktop-bridge'
import { useDesktopUpdates } from '@/lib/use-desktop-updates'
import { AppShell } from './AppShell'

beforeEach(() => {
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false,
    media: '',
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(() => false),
  })))
})

const defaultInnerWidth = window.innerWidth

afterEach(() => {
  cleanup()
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: defaultInnerWidth,
  })
  window.localStorage.clear()
  delete window.youdubDesktop
  delete document.documentElement.dataset.platform
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('marks the active route, cycles theme, and persists sidebar collapse', async () => {
  const { container } = render(
    <ThemeProvider>
      <LanguageProvider>
        <AppShell pathname="/tasks" onNavigate={() => {}} onOpenSettings={() => {}}>
          <main>Tasks content</main>
        </AppShell>
      </LanguageProvider>
    </ThemeProvider>,
  )

  expect(screen.getByRole('link', { name: '任务库' })).toHaveAttribute('aria-current', 'page')

  const user = userEvent.setup()
  const themeButton = screen.getByRole('button', { name: '主题：跟随系统' })
  await user.click(themeButton)
  await user.click(await screen.findByRole('menuitem', { name: '浅色' }))
  expect(screen.getByRole('button', { name: '主题：浅色' })).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '主题：浅色' }))
  await user.click(await screen.findByRole('menuitem', { name: '深色' }))
  expect(screen.getByRole('button', { name: '主题：深色' })).toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: '收起侧边栏' }))
  expect(window.localStorage.getItem('youdub-sidebar-collapsed')).toBe('true')
  expect(container.querySelector('[data-sidebar-collapsed="true"]')).toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: '展开侧边栏' }))
  expect(window.localStorage.getItem('youdub-sidebar-collapsed')).toBe('false')
})

it('applies darwin platform attribute, hydrates update state, shows download percent, opens settings, and quits to install', async () => {
  let listener: ((state: DesktopUpdateState) => void) | undefined
  const checkForUpdates = vi.fn(async (): Promise<DesktopUpdateState> => ({ status: 'idle' }))
  const quitAndInstall = vi.fn(async () => {})
  const getUpdateState = vi.fn(async (): Promise<DesktopUpdateState> => ({ status: 'downloading', version: '2.1.0', percent: 42 }))
  const onOpenSettings = vi.fn()
  const user = userEvent.setup()

  window.youdubDesktop = createMockDesktopBridge({
    getUpdateState,
    checkForUpdates,
    quitAndInstall,
    onUpdateState: (cb) => {
      listener = cb
      return () => {}
    },
  })

  const { container } = render(
    <ThemeProvider>
      <LanguageProvider>
        <AppShell pathname="/" onNavigate={() => {}} onOpenSettings={onOpenSettings}>
          <main>Studio content</main>
        </AppShell>
      </LanguageProvider>
    </ThemeProvider>,
  )

  expect(document.documentElement.dataset.platform).toBe('darwin')
  expect(container.querySelector('[data-platform="darwin"]')).toBeInTheDocument()

  await waitFor(() => expect(getUpdateState).toHaveBeenCalledTimes(1))
  const downloadingPill = await screen.findByRole('button', { name: '正在下载 v2.1.0 (42%)' })
  await user.click(downloadingPill)
  expect(onOpenSettings).toHaveBeenCalledTimes(1)
  expect(checkForUpdates).not.toHaveBeenCalled()
  expect(quitAndInstall).not.toHaveBeenCalled()

  act(() => {
    listener?.({ status: 'downloaded', version: '2.1.0' })
  })
  const installPill = screen.getByRole('button', { name: '重启安装 v2.1.0' })
  await user.click(installPill)
  expect(quitAndInstall).toHaveBeenCalledTimes(1)

  // Collapsed darwin leading control surfaces a ready-to-install dot badge
  await user.click(screen.getByRole('button', { name: '收起侧边栏' }))
  expect(screen.getByTestId('collapsed-update-badge')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '展开侧边栏' })).toHaveAttribute(
    'title',
    '展开侧边栏 · 重启安装 v2.1.0',
  )
})

it('auto-collapses to an inline 56px rail on narrow viewports (< 1024px) and expands inline without a drawer', async () => {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: 820,
  })
  const user = userEvent.setup()

  const { container } = render(
    <ThemeProvider>
      <LanguageProvider>
        <AppShell pathname="/" onNavigate={() => {}} onOpenSettings={() => {}}>
          <main>Studio content</main>
        </AppShell>
      </LanguageProvider>
    </ThemeProvider>,
  )

  const frame = container.querySelector('[data-sidebar-collapsed="true"]') as HTMLElement | null
  expect(frame).toBeInTheDocument()
  expect(frame?.style.gridTemplateColumns).toBe('56px minmax(0, 1fr)')
  expect(screen.queryByRole('button', { name: '打开导航' })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '关闭导航' })).not.toBeInTheDocument()
  expect(container.querySelector('.fixed.inset-0')).not.toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: '展开侧边栏' }))
  expect(container.querySelector('[data-sidebar-collapsed="true"]')).not.toBeInTheDocument()
  expect(frame?.style.gridTemplateColumns).toBe('240px minmax(0, 1fr)')
  expect(container.querySelector('.fixed.inset-0')).not.toBeInTheDocument()

  await user.click(screen.getByRole('link', { name: '工作流' }))
  expect(frame?.style.gridTemplateColumns).toBe('240px minmax(0, 1fr)')

  await user.click(screen.getByRole('button', { name: '收起侧边栏' }))
  expect(frame?.style.gridTemplateColumns).toBe('56px minmax(0, 1fr)')
})

it('shares one desktop update store across multiple consumers without duplicate subscriptions', async () => {
  let listener: ((state: DesktopUpdateState) => void) | undefined
  const getUpdateState = vi.fn(async (): Promise<DesktopUpdateState> => ({ status: 'checking' }))
  const onUpdateState = vi.fn((cb: (state: DesktopUpdateState) => void) => {
    listener = cb
    return () => {}
  })
  window.youdubDesktop = createMockDesktopBridge({ getUpdateState, onUpdateState })

  function Consumer({ label }: { label: string }) {
    const { state } = useDesktopUpdates()
    return <span data-testid={label}>{state?.status ?? 'none'}</span>
  }

  render(<><Consumer label="a" /><Consumer label="b" /></>)
  await waitFor(() => expect(screen.getByTestId('a')).toHaveTextContent('checking'))
  expect(screen.getByTestId('b')).toHaveTextContent('checking')
  expect(getUpdateState).toHaveBeenCalledTimes(1)
  expect(onUpdateState).toHaveBeenCalledTimes(1)

  act(() => { listener?.({ status: 'downloaded', version: '3.0.0' }) })
  expect(screen.getByTestId('a')).toHaveTextContent('downloaded')
  expect(screen.getByTestId('b')).toHaveTextContent('downloaded')
})

it('prefetches target routes on hover and displays live task review count badge', async () => {
  const onPrefetch = vi.fn()
  const user = userEvent.setup()
  render(
    <ThemeProvider>
      <LanguageProvider>
        <AppShell
          pathname="/"
          onNavigate={() => {}}
          onPrefetch={onPrefetch}
          onOpenSettings={() => {}}
          taskBadge={{ awaitingReview: 2, running: 1 }}
        >
          <main>Studio</main>
        </AppShell>
      </LanguageProvider>
    </ThemeProvider>,
  )
  const tasksLink = screen.getByRole('link', { name: '任务库' })
  expect(tasksLink).toHaveTextContent('2')
  await user.hover(tasksLink)
  expect(onPrefetch).toHaveBeenCalledWith('/tasks')
})

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ThemeProvider, useTheme } from '@/lib/theme'

function Controls() {
  const { theme, resolvedTheme, setTheme } = useTheme()
  return (
    <>
      <output>{`${theme}:${resolvedTheme}`}</output>
      {(['light', 'dark', 'system'] as const).map(value => (
        <button key={value} onClick={() => setTheme(value)}>{value}</button>
      ))}
    </>
  )
}

afterEach(() => {
  cleanup()
  window.localStorage.clear()
  document.documentElement.classList.remove('dark')
  document.body.removeAttribute('data-ds-dark-theme')
  vi.restoreAllMocks()
})

it('persists theme selection, updates DOM attributes, and notifies onChangeTheme', () => {
  const onChangeTheme = vi.fn()
  render(<ThemeProvider onChangeTheme={onChangeTheme}><Controls /></ThemeProvider>)
  expect(screen.getByRole('status')).toHaveTextContent('system:light')

  fireEvent.click(screen.getByRole('button', { name: 'dark' }))
  expect(screen.getByRole('status')).toHaveTextContent('dark:dark')
  expect(window.localStorage.getItem('youdub-theme')).toBe('dark')
  expect(document.documentElement.classList.contains('dark')).toBe(true)
  expect(document.body.hasAttribute('data-ds-dark-theme')).toBe(true)
  expect(onChangeTheme).toHaveBeenLastCalledWith('dark')

  fireEvent.click(screen.getByRole('button', { name: 'light' }))
  expect(screen.getByRole('status')).toHaveTextContent('light:light')
  expect(document.documentElement.classList.contains('dark')).toBe(false)
  expect(document.body.hasAttribute('data-ds-dark-theme')).toBe(false)
})

it('follows system color scheme changes and unsubscribes on unmount', () => {
  let listener: (() => void) | undefined
  const media = {
    matches: false,
    addEventListener: vi.fn((_event: string, cb: () => void) => { listener = cb }),
    removeEventListener: vi.fn(),
  }
  const originalMatchMedia = window.matchMedia
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: vi.fn().mockReturnValue(media as unknown as MediaQueryList),
  })

  try {
    const { unmount } = render(<ThemeProvider><Controls /></ThemeProvider>)
    expect(screen.getByRole('status')).toHaveTextContent('system:light')

    media.matches = true
    act(() => { listener?.() })
    expect(screen.getByRole('status')).toHaveTextContent('system:dark')
    expect(document.documentElement.classList.contains('dark')).toBe(true)

    unmount()
    expect(media.removeEventListener).toHaveBeenCalledWith('change', listener)
  } finally {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: originalMatchMedia,
    })
  }
})

it('syncs the preference to the desktop shell on mount and whenever it changes', () => {
  const setTheme = vi.fn()
  window.youdubDesktop = { setTheme } as never
  try {
    render(<ThemeProvider><Controls /></ThemeProvider>)
    expect(setTheme).toHaveBeenLastCalledWith('system')
    const mounted = setTheme.mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'dark' }))
    expect(setTheme).toHaveBeenLastCalledWith('dark')
    fireEvent.click(screen.getByRole('button', { name: 'light' }))
    expect(setTheme).toHaveBeenLastCalledWith('light')
    expect(setTheme.mock.calls.length).toBeGreaterThan(mounted)
  } finally { delete window.youdubDesktop }
})

it('works when the desktop bridge is absent or predates setTheme', () => {
  render(<ThemeProvider><Controls /></ThemeProvider>)
  cleanup()
  window.youdubDesktop = {} as never
  try {
    render(<ThemeProvider><Controls /></ThemeProvider>)
    fireEvent.click(screen.getByRole('button', { name: 'dark' }))
    expect(screen.getByRole('status')).toHaveTextContent('dark:dark')
  } finally { delete window.youdubDesktop }
})

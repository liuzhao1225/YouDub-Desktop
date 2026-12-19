import { getDesktopBridge } from '@/lib/desktop-bridge'
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'

export type ThemePreference = 'system' | 'light' | 'dark'

type ThemeContextValue = {
  theme: ThemePreference
  resolvedTheme: 'light' | 'dark'
  setTheme: (preference: ThemePreference) => void
}

const STORAGE_KEY = 'youdub-theme'
const ThemeContext = createContext<ThemeContextValue | null>(null)

function systemPrefersDark(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  return window.matchMedia('(prefers-color-scheme: dark)').matches
}

function applyThemeAttributes(isDark: boolean): void {
  if (typeof document === 'undefined') return
  document.documentElement.classList.toggle('dark', isDark)
  document.body.toggleAttribute('data-ds-dark-theme', isDark)
}

function readStoredTheme(): ThemePreference {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY)
    if (saved === 'light' || saved === 'dark' || saved === 'system') return saved
  } catch { /* ignore */ }
  return 'system'
}

export function ThemeProvider({ children, onChangeTheme }: {
  children: ReactNode
  onChangeTheme?: (preference: ThemePreference) => void
}) {
  const [theme, setLocalTheme] = useState<ThemePreference>(readStoredTheme)
  const [systemDark, setSystemDark] = useState<boolean>(systemPrefersDark)

  const resolvedTheme: 'light' | 'dark' = theme === 'dark' ? 'dark' : theme === 'light' ? 'light' : systemDark ? 'dark' : 'light'

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const media = window.matchMedia('(prefers-color-scheme: dark)')
    const onChange = () => setSystemDark(media.matches)
    onChange()
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])

  useEffect(() => {
    applyThemeAttributes(resolvedTheme === 'dark')
  }, [resolvedTheme])

  // Keep Electron's nativeTheme (vibrancy, title bar overlay) aligned with the UI preference.
  useEffect(() => {
    getDesktopBridge()?.setTheme?.(theme)
  }, [theme])

  const setTheme = useCallback((next: ThemePreference) => {
    setLocalTheme(next)
    try { window.localStorage.setItem(STORAGE_KEY, next) } catch { /* ignore */ }
    onChangeTheme?.(next)
  }, [onChangeTheme])

  const value = useMemo(() => ({ theme, resolvedTheme, setTheme }), [theme, resolvedTheme, setTheme])

  return (
    <ThemeContext.Provider value={value}>
      {children}
    </ThemeContext.Provider>
  )
}

export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext)
  if (!ctx) {
    return {
      theme: 'system',
      resolvedTheme: systemPrefersDark() ? 'dark' : 'light',
      setTheme: () => {},
    }
  }
  return ctx
}

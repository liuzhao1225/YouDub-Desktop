import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { LANGUAGE_OPTIONS, languagePacks, sharedMessages, translateMessage, type Text, type UiLanguage } from '@/locales'
import { getDesktopBridge } from './desktop-bridge'

export { LANGUAGE_OPTIONS }
export type { Text, UiLanguage }

type I18nContextValue = {
  language: UiLanguage
  setLanguage: (language: UiLanguage) => void
  text: Text
  t: ReturnType<typeof sharedMessages>
}

const STORAGE_KEY = 'youdub-ui-language'
const I18nContext = createContext<I18nContextValue | null>(null)

function readInitialLanguage(): UiLanguage {
  if (typeof window === 'undefined') return 'zh'
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY)
    if (saved && languagePacks.some((pack) => pack.id === saved)) return saved
  } catch { /* ignore */ }
  return 'zh'
}

export function LanguageProvider({ children, onChangeLanguage }: {
  children: ReactNode
  onChangeLanguage?: (language: UiLanguage) => void
}) {
  const [language, setLocalLanguage] = useState<UiLanguage>(readInitialLanguage)

  useEffect(() => {
    getDesktopBridge()?.setLanguage?.(language)
  }, [language])

  const setLanguage = useCallback((next: UiLanguage) => {
    setLocalLanguage(next)
    try { window.localStorage.setItem(STORAGE_KEY, next) } catch { /* ignore */ }
    onChangeLanguage?.(next)
  }, [onChangeLanguage])

  const text = useCallback<Text>((key, params) => translateMessage(language, key, params), [language])

  const value = useMemo<I18nContextValue>(() => ({
    language,
    setLanguage,
    text,
    t: sharedMessages(text),
  }), [language, setLanguage, text])

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>
}

export function useI18n(): I18nContextValue {
  const ctx = useContext(I18nContext)
  if (!ctx) {
    const fallbackText: Text = (key, params) => translateMessage('zh', key, params)
    return {
      language: 'zh',
      setLanguage: () => {},
      text: fallbackText,
      t: sharedMessages(fallbackText),
    }
  }
  return ctx
}

export function useText(): Text {
  return useI18n().text
}

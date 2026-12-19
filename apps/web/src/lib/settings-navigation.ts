import { createContext, useContext } from 'react'

export type SettingsTab = 'general' | 'llm'

export type SettingsFocusSection = 'youtube-cookies' | 'proxy' | 'volcengine'

export type OpenSettingsFn = (tab?: SettingsTab, focusSection?: SettingsFocusSection) => void

export const SettingsActionContext = createContext<OpenSettingsFn | null>(null)

export function useOpenSettings(): OpenSettingsFn | null {
  return useContext(SettingsActionContext)
}

import { useEffect, useState } from 'react'
import type { Request as ApiRequest } from '@/plugin/runtime/types'
import type { SettingsView } from './provider-types'

type SettingsPatch = Record<string, unknown>
export type SavingField = '' | 'language' | 'theme' | 'data_dir' | 'proxy_url' | 'youtube_cookies'

function errorMessage(failure: unknown): string {
  return failure instanceof Error ? failure.message : String(failure)
}

interface Options {
  /** Receives the full settings payload once it loads (image providers ride along with it). */
  onLoaded: (settings: SettingsView) => void
  onLoadFailed: (message: string) => void
}

/** General tab state: loads `/api/settings` and saves single fields through `PATCH`. */
export function useGeneralSettings(request: ApiRequest, { onLoaded, onLoadFailed }: Options) {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const [savingField, setSavingField] = useState<SavingField>('')
  const [dataDir, setDataDir] = useState('')
  const [savedDataDir, setSavedDataDir] = useState('')
  const [defaultDataDir, setDefaultDataDir] = useState('')
  const [proxyUrl, setProxyUrl] = useState('')
  const [savedProxyUrl, setSavedProxyUrl] = useState('')
  const [hasYoutubeCookies, setHasYoutubeCookies] = useState(false)
  const [youtubeCookiesDraft, setYoutubeCookiesDraft] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    void request<SettingsView>('/api/settings', { signal })
      .then((settings) => {
        if (signal.aborted) return
        setDataDir(settings.data_dir ?? settings.default_data_dir ?? '')
        setSavedDataDir(settings.data_dir ?? '')
        setDefaultDataDir(settings.default_data_dir ?? '')
        setProxyUrl(settings.proxy_url ?? '')
        setSavedProxyUrl(settings.proxy_url ?? '')
        setHasYoutubeCookies(Boolean(settings.has_youtube_cookies))
        onLoaded(settings)
      })
      .catch((failure) => {
        if (signal.aborted) return
        const message = errorMessage(failure)
        setError(message)
        onLoadFailed(message)
      })
      .finally(() => {
        if (!signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [request, onLoaded, onLoadFailed])

  async function patch(changes: SettingsPatch, field: Exclude<SavingField, ''>) {
    setSavingField(field)
    setError('')
    setSaved(false)
    try {
      const updated = await request<SettingsView>('/api/settings', { method: 'PATCH', body: JSON.stringify(changes) })
      if (changes.data_dir !== undefined) {
        setDataDir(updated.data_dir ?? String(changes.data_dir))
        setSavedDataDir(updated.data_dir ?? '')
      }
      if (changes.proxy_url !== undefined) {
        setProxyUrl(updated.proxy_url ?? '')
        setSavedProxyUrl(updated.proxy_url ?? '')
      }
      if (changes.youtube_cookies !== undefined || changes.clear_youtube_cookies) {
        setHasYoutubeCookies(Boolean(updated.has_youtube_cookies))
        setYoutubeCookiesDraft('')
      }
      setSaved(true)
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setSavingField('')
    }
  }

  return {
    loading,
    error,
    saved,
    savingField,
    dataDir,
    savedDataDir,
    defaultDataDir,
    proxyUrl,
    savedProxyUrl,
    hasYoutubeCookies,
    youtubeCookiesDraft,
    patch,
    reportError: setError,
    clearSaved: () => setSaved(false),
    setDataDir,
    setProxyUrl,
    setYoutubeCookiesDraft,
  }
}

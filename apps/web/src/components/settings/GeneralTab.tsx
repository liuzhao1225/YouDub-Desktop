import { useEffect, useId, useRef } from 'react'
import { Check, FolderOpen, Loader2, Trash2, Upload, X } from '@/lib/icons'
import { InlineAlert } from '@/components/inline-alert'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { NativeSelect } from '@/components/ui/native-select'
import { SegmentedControl } from '@/components/ui/primitives/SegmentedControl'
import { Surface } from '@/components/ui/surface'
import { Tag } from '@/components/ui/tag'
import { Textarea } from '@/components/ui/textarea'
import { getDesktopBridge } from '@/lib/desktop-bridge'
import { LANGUAGE_OPTIONS, useI18n, useText } from '@/lib/i18n'
import type { SettingsFocusSection } from '@/lib/settings-navigation'
import { useTheme, type ThemePreference } from '@/lib/theme'
import { cn } from '@/lib/utils'
import { DesktopUpdateSection } from './DesktopUpdateSection'
import type { useGeneralSettings } from './useGeneralSettings'

const HIGHLIGHT_CLASS = 'rounded-lg bg-primary/5 p-3 -mx-3 ring-2 ring-primary/35'
const HIGHLIGHT_MS = 2200

interface GeneralTabProps {
  general: ReturnType<typeof useGeneralSettings>
  focusSection?: SettingsFocusSection
  highlightedSection?: SettingsFocusSection
  onHighlightDone: () => void
}

export function GeneralTab({ general, focusSection, highlightedSection, onHighlightDone }: GeneralTabProps) {
  const tx = useText()
  const { language, setLanguage } = useI18n()
  const { theme, setTheme } = useTheme()
  const fieldIdPrefix = useId()
  const youtubeCookiesId = useId()
  const cookieFileRef = useRef<HTMLInputElement>(null)
  const proxySectionRef = useRef<HTMLDivElement>(null)
  const proxyInputRef = useRef<HTMLInputElement>(null)
  const youtubeCookiesSectionRef = useRef<HTMLDivElement>(null)
  const youtubeCookiesInputRef = useRef<HTMLTextAreaElement>(null)
  const desktop = getDesktopBridge()
  const { loading, savingField, dataDir, proxyUrl, youtubeCookiesDraft, patch } = general
  const dataDirChanged = dataDir.trim() !== '' && dataDir.trim() !== general.savedDataDir
  const proxyChanged = proxyUrl.trim() !== general.savedProxyUrl

  useEffect(() => {
    if (loading || (focusSection !== 'proxy' && focusSection !== 'youtube-cookies')) return
    const section = focusSection === 'youtube-cookies' ? youtubeCookiesSectionRef.current : proxySectionRef.current
    const input = focusSection === 'youtube-cookies' ? youtubeCookiesInputRef.current : proxyInputRef.current
    section?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
    input?.focus()
    const timer = window.setTimeout(onHighlightDone, HIGHLIGHT_MS)
    return () => window.clearTimeout(timer)
  }, [focusSection, loading, onHighlightDone])

  async function handlePickDirectory() {
    if (!desktop?.pickDirectory) return
    try {
      const selected = await desktop.pickDirectory()
      if (selected) general.setDataDir(selected)
    } catch (failure) {
      general.reportError(failure instanceof Error ? failure.message : String(failure))
    }
  }

  async function handleLanguageChange(next: string) {
    setLanguage(next)
    await patch({ ui_language: next }, 'language')
  }

  async function handleThemeChange(next: ThemePreference) {
    setTheme(next)
    await patch({ theme: next }, 'theme')
  }

  return (
    <div className="space-y-4">
      {general.error && <InlineAlert>{general.error}</InlineAlert>}
      {general.saved && (
        <p role="status" className="flex items-center gap-1.5 text-xs text-status-success-fg">
          <Check className="size-3.5" />
          {tx('settings.saved')}
        </p>
      )}
      {loading && (
        <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
          <Loader2 className="size-3.5 animate-spin" />
          {tx('library.loading')}
        </p>
      )}

      <Surface className="divide-y divide-border px-4">
        <div className="flex flex-wrap items-center justify-between gap-4 py-4">
          <div className="min-w-0">
            <Label htmlFor={`${fieldIdPrefix}-language`} className="text-sm font-medium">
              {tx('settings.general.language')}
            </Label>
            <p className="mt-0.5 text-xs text-muted-foreground">{tx('settings.general.languageHint')}</p>
          </div>
          <NativeSelect
            id={`${fieldIdPrefix}-language`}
            aria-label={tx('settings.general.language')}
            className="w-36 shrink-0"
            value={language}
            disabled={savingField === 'language'}
            onChange={(event) => void handleLanguageChange(event.target.value)}
          >
            {LANGUAGE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </NativeSelect>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-4 py-4">
          <div className="min-w-0">
            <span className="text-sm font-medium">{tx('settings.theme')}</span>
            <p className="mt-0.5 text-xs text-muted-foreground">{tx('settings.general.themeHint')}</p>
          </div>
          <div className="shrink-0 whitespace-nowrap">
            <SegmentedControl
              id={`${fieldIdPrefix}-theme`}
              label={tx('settings.theme')}
              value={theme}
              disabled={savingField === 'theme'}
              onChange={(next) => void handleThemeChange(next)}
              options={[
                { value: 'system', label: tx('theme.system') },
                { value: 'light', label: tx('theme.light') },
                { value: 'dark', label: tx('theme.dark') },
              ]}
            />
          </div>
        </div>

        <div className="space-y-2 py-4">
          <Label htmlFor={`${fieldIdPrefix}-data-dir`} className="text-sm font-medium">
            {tx('settings.general.dataDir')}
          </Label>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              id={`${fieldIdPrefix}-data-dir`}
              aria-label={tx('settings.general.dataDir')}
              className="min-w-0 flex-1"
              placeholder={general.defaultDataDir}
              value={dataDir}
              disabled={savingField === 'data_dir'}
              onChange={(event) => {
                general.clearSaved()
                general.setDataDir(event.target.value)
              }}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && dataDirChanged) {
                  event.preventDefault()
                  void patch({ data_dir: dataDir.trim() }, 'data_dir')
                }
              }}
            />
            {desktop?.pickDirectory && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={savingField === 'data_dir'}
                onClick={() => void handlePickDirectory()}
              >
                <FolderOpen />
                {tx('setup.browse')}
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              disabled={savingField === 'data_dir' || !dataDirChanged}
              onClick={() => void patch({ data_dir: dataDir.trim() }, 'data_dir')}
            >
              {savingField === 'data_dir' && <Loader2 className="animate-spin" />}
              {tx('settings.save')}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">{tx('settings.general.dataDirHint')}</p>
        </div>

        <div
          ref={proxySectionRef}
          className={cn('space-y-2 py-4 transition-all', highlightedSection === 'proxy' && HIGHLIGHT_CLASS)}
        >
          <Label htmlFor={`${fieldIdPrefix}-proxy`} className="text-sm font-medium">
            {tx('settings.general.proxyUrl')}
          </Label>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              ref={proxyInputRef}
              id={`${fieldIdPrefix}-proxy`}
              aria-label={tx('settings.general.proxyUrl')}
              className="min-w-0 flex-1"
              placeholder="http://127.0.0.1:7897"
              value={proxyUrl}
              disabled={savingField === 'proxy_url'}
              onChange={(event) => {
                general.clearSaved()
                general.setProxyUrl(event.target.value)
              }}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && proxyChanged) {
                  event.preventDefault()
                  void patch({ proxy_url: proxyUrl.trim() }, 'proxy_url')
                }
              }}
            />
            {proxyUrl && (
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                disabled={savingField === 'proxy_url'}
                aria-label={tx('settings.general.clearProxy')}
                onClick={() => {
                  general.clearSaved()
                  general.setProxyUrl('')
                }}
              >
                <X />
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              disabled={savingField === 'proxy_url' || !proxyChanged}
              onClick={() => void patch({ proxy_url: proxyUrl.trim() }, 'proxy_url')}
            >
              {savingField === 'proxy_url' && <Loader2 className="animate-spin" />}
              {tx('settings.save')}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">{tx('settings.general.proxyHint')}</p>
        </div>

        <div
          ref={youtubeCookiesSectionRef}
          className={cn(
            'space-y-2 border-t border-border/60 py-4 transition-all',
            highlightedSection === 'youtube-cookies' && HIGHLIGHT_CLASS,
          )}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Label htmlFor={youtubeCookiesId}>{tx('settings.general.youtubeCookies')}</Label>
            <Tag tone={general.hasYoutubeCookies ? 'success' : 'neutral'}>
              {general.hasYoutubeCookies
                ? tx('settings.general.youtubeCookiesConfigured')
                : tx('settings.general.youtubeCookiesUnset')}
            </Tag>
          </div>
          <Textarea
            ref={youtubeCookiesInputRef}
            id={youtubeCookiesId}
            rows={3}
            value={youtubeCookiesDraft}
            onChange={(event) => general.setYoutubeCookiesDraft(event.target.value)}
            placeholder={tx('settings.general.youtubeCookiesPlaceholder')}
            className="font-mono text-xs"
          />
          <input
            ref={cookieFileRef}
            type="file"
            accept=".txt,text/plain"
            className="hidden"
            onChange={(event) => {
              const file = event.target.files?.[0]
              event.target.value = ''
              if (!file) return
              void file.text().then((content) => general.setYoutubeCookiesDraft(content))
            }}
          />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" variant="outline" size="sm" onClick={() => cookieFileRef.current?.click()}>
                <Upload />
                {tx('settings.general.youtubeCookiesImport')}
              </Button>
              {general.hasYoutubeCookies && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={savingField === 'youtube_cookies'}
                  onClick={() => void patch({ clear_youtube_cookies: true }, 'youtube_cookies')}
                >
                  <Trash2 />
                  {tx('settings.general.youtubeCookiesClear')}
                </Button>
              )}
            </div>
            <Button
              type="button"
              size="sm"
              disabled={savingField === 'youtube_cookies' || !youtubeCookiesDraft.trim()}
              onClick={() => void patch({ youtube_cookies: youtubeCookiesDraft }, 'youtube_cookies')}
            >
              {savingField === 'youtube_cookies' && <Loader2 className="animate-spin" />}
              {tx('settings.save')}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">{tx('settings.general.youtubeCookiesHint')}</p>
        </div>

        <DesktopUpdateSection />
      </Surface>
    </div>
  )
}

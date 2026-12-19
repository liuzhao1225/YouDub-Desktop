import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { Modal } from '@/components/ui/primitives/Modal'
import { SegmentedControl } from '@/components/ui/primitives/SegmentedControl'
import { useText } from '@/lib/i18n'
import type { Request as ApiRequest } from '@/plugin/runtime/types'
import type { SettingsFocusSection, SettingsTab } from '@/lib/settings-navigation'
import { GeneralTab } from './GeneralTab'
import type { SettingsView } from './provider-types'
import { ProvidersTab } from './ProvidersTab'
import { useGeneralSettings } from './useGeneralSettings'
import { useProviderSettings } from './useProviderSettings'

export interface SettingsModalProps {
  open: boolean
  onClose: () => void
  initialTab?: SettingsTab
  focusSection?: SettingsFocusSection
  request: ApiRequest
}

export function SettingsModal({ open, onClose, initialTab = 'general', focusSection, request }: SettingsModalProps) {
  if (!open) return null
  return (
    <SettingsModalContent
      key={`${initialTab}:${focusSection ?? ''}`}
      onClose={onClose}
      initialTab={initialTab}
      focusSection={focusSection}
      request={request}
    />
  )
}

function SettingsModalContent({
  onClose,
  initialTab,
  focusSection,
  request,
}: {
  onClose: () => void
  initialTab: SettingsTab
  focusSection?: SettingsFocusSection
  request: ApiRequest
}) {
  const tx = useText()
  const tabsId = useId()
  const providerFieldId = useId()
  const [tab, setTab] = useState<SettingsTab>(initialTab)
  const [highlightedSection, setHighlightedSection] = useState<SettingsFocusSection | undefined>(focusSection)
  const providers = useProviderSettings(request, focusSection)
  const { hydrateImageProviders, reportLoadError } = providers
  const onLoaded = useCallback((settings: SettingsView) => hydrateImageProviders(settings.image_providers), [hydrateImageProviders])
  const general = useGeneralSettings(request, { onLoaded, onLoadFailed: reportLoadError })
  const clearHighlight = useCallback(() => setHighlightedSection(undefined), [])

  // Cmd/Ctrl+S saves the open provider form while the Models tab is showing.
  const saveShortcut = useRef({ enabled: false, save: providers.saveActive })
  useEffect(() => {
    saveShortcut.current = { enabled: tab === 'llm' && providers.canSaveActive, save: providers.saveActive }
  })
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's' && saveShortcut.current.enabled) {
        event.preventDefault()
        void saveShortcut.current.save()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  return (
    <Modal
      open
      onClose={onClose}
      title={tx('client.settings')}
      closeLabel={tx('settings.close.settings')}
      className="w-[min(52rem,100%)] max-h-[min(86dvh,45rem)]"
      contentClassName="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable]"
    >
      <div className="space-y-5">
        <SegmentedControl
          id={tabsId}
          value={tab}
          onChange={setTab}
          label={tx('settings.tabs')}
          options={[
            { value: 'general', label: tx('settings.general') },
            { value: 'llm', label: tx('settings.models') },
          ]}
        />

        <div
          role="tabpanel"
          id={`${tabsId}-${tab}-panel`}
          aria-labelledby={`${tabsId}-${tab}`}
          className="space-y-5"
        >
          {tab === 'general' ? (
            <GeneralTab
              general={general}
              focusSection={focusSection}
              highlightedSection={highlightedSection}
              onHighlightDone={clearHighlight}
            />
          ) : (
            <ProvidersTab settings={providers} idPrefix={providerFieldId} />
          )}
        </div>
      </div>
    </Modal>
  )
}

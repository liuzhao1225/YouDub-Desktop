import { Loader2 } from '@/lib/icons'
import { InlineAlert } from '@/components/inline-alert'
import { useText } from '@/lib/i18n'
import { IMAGE_PRESETS } from './provider-presets'
import { ImageProviderEditor } from './ImageProviderEditor'
import { LlmProviderEditor } from './LlmProviderEditor'
import { ProviderGroup } from './ProviderGroup'
import type { useProviderSettings } from './useProviderSettings'

export function ProvidersTab({
  settings,
  idPrefix,
}: {
  settings: ReturnType<typeof useProviderSettings>
  idPrefix: string
}) {
  const tx = useText()
  const { llm, image, activeKind } = settings
  const llmSelected = activeKind === 'llm' && llm.draft && !llm.draft.isNew ? llm.draft.id : null
  const imageSelected = activeKind === 'image' && image.draft && !image.draft.isNew ? image.draft.id : null

  return (
    <div className="space-y-4">
      {settings.error && <InlineAlert>{settings.error}</InlineAlert>}

      {settings.loading && (
        <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
          <Loader2 className="size-3.5 animate-spin" />
          {tx('library.loading')}
        </p>
      )}

      <div className="grid items-start gap-4 md:grid-cols-[14.5rem_minmax(0,1fr)]">
        <div className="space-y-3">
          <ProviderGroup
            heading={tx('settings.llm.group')}
            providers={llm.providers}
            selectedId={llmSelected}
            draftName={activeKind === 'llm' && llm.draft?.isNew ? llm.draft.name : undefined}
            emptyText={!llm.draft && !settings.loading ? tx('settings.llm.empty') : undefined}
            presets={settings.presets}
            presetValue={settings.selectedPreset}
            presetLabel={tx('settings.llm.preset')}
            presetAriaLabel={tx('settings.llm.preset')}
            addLabel={tx('settings.llm.addProvider')}
            busy={llm.busy || settings.loading}
            onSelect={settings.selectLlmProvider}
            onPresetChange={(presetId) => {
              settings.setSelectedPreset(presetId)
              if (llm.draft?.isNew) settings.addLlmProvider(presetId)
            }}
            onAdd={() => settings.addLlmProvider()}
          />
          <ProviderGroup
            heading={tx('settings.image.group')}
            headingClassName="pt-1"
            providers={image.providers}
            selectedId={imageSelected}
            presets={IMAGE_PRESETS}
            presetValue={settings.selectedImagePreset}
            presetAriaLabel={tx('settings.image.group')}
            addLabel={tx('settings.image.addProvider')}
            busy={image.busy || settings.loading}
            onSelect={settings.selectImageProvider}
            onPresetChange={(presetId) => {
              settings.setSelectedImagePreset(presetId)
              if (activeKind === 'image' && image.draft?.isNew) settings.addImageProvider(presetId)
            }}
            onAdd={() => settings.addImageProvider()}
          />
        </div>

        {activeKind === 'image' && image.draft && (
          <ImageProviderEditor draft={image.draft} form={image} idPrefix={idPrefix} />
        )}
        {activeKind === 'llm' && llm.draft && <LlmProviderEditor draft={llm.draft} form={llm} idPrefix={idPrefix} />}
      </div>
    </div>
  )
}

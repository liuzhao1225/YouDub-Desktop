import { Check } from '@/lib/icons'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Tag } from '@/components/ui/tag'
import { useText } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { ApiKeyField, ProviderEditorFrame, ProviderIdentityFields } from './ProviderEditorParts'
import {
  SEEDREAM_PROFILE_PARAMS,
  detectSeedreamProfile,
  imagePresetForProtocol,
  mergeImageModels,
  seedreamProfileLabel,
} from './provider-presets'
import type { ImageDraft, ImagePreset, ImageProtocolKind, ImageProviderView } from './provider-types'
import type { ProviderForm } from './useProviderForm'

export function ImageProviderEditor({
  draft,
  form,
  idPrefix,
}: {
  draft: ImageDraft
  form: ProviderForm<ImageProviderView, ImageDraft, ImagePreset>
  idPrefix: string
}) {
  const tx = useText()
  const idBase = `${idPrefix}-image`
  const { busy } = form
  const protocol = draft.protocol
  const model = draft.default_model.trim()
  const isVolcengine = protocol === 'volcengine'
  const preset = imagePresetForProtocol(protocol)
  const profile = detectSeedreamProfile(model)
  const modelOptions = mergeImageModels(draft.models, '', false, protocol)

  const statusTag = !draft.enabled ? (
    <Tag tone="neutral">{tx('settings.llm.disabled')}</Tag>
  ) : draft.available && !form.dirty ? (
    <Tag tone="success">{tx('settings.llm.available')}</Tag>
  ) : (
    <Tag tone="warning">{tx('settings.llm.unconfigured')}</Tag>
  )
  const profileTagText = isVolcengine
    ? seedreamProfileLabel(tx, model)
    : protocol === 'openai'
      ? tx('settings.image.profile.openai')
      : protocol === 'openrouter'
        ? tx('settings.image.profile.openrouter')
        : tx('settings.image.profile.gemini')
  const compatParams = isVolcengine
    ? SEEDREAM_PROFILE_PARAMS[profile]
    : protocol === 'openai'
      ? 'POST /images/edits · multipart image + prompt'
      : protocol === 'openrouter'
        ? 'POST /images · JSON input_references + prompt'
        : 'POST /v1beta/models/{model}:generateContent · x-goog-api-key'

  function handleProtocolChange(nextProtocol: ImageProtocolKind) {
    const prevPreset = imagePresetForProtocol(protocol)
    const nextPreset = imagePresetForProtocol(nextProtocol)
    const changes: Partial<ImageDraft> = { protocol: nextProtocol }
    if (!draft.base_url.trim() || draft.base_url.trim() === prevPreset.base_url) {
      changes.base_url = nextPreset.base_url
    }
    if (!draft.default_model.trim() || prevPreset.models.includes(draft.default_model.trim())) {
      changes.default_model = nextPreset.default_model
      changes.models = [...nextPreset.models]
    }
    form.patch(changes)
  }

  return (
    <ProviderEditorFrame
      draft={draft}
      form={form}
      tags={
        <>
          {statusTag}
          {model && <Tag tone="neutral">{profileTagText}</Tag>}
        </>
      }
      intro={<p className="text-xs leading-relaxed text-muted-foreground">{tx('settings.image.intro')}</p>}
    >
      <ProviderIdentityFields
        draft={draft}
        form={form}
        idBase={idBase}
        protocolOptions={[
          { value: 'volcengine', label: tx('settings.image.protocol.volcengine') },
          { value: 'openai', label: tx('settings.image.protocol.openai') },
          { value: 'gemini', label: tx('settings.image.protocol.gemini') },
          { value: 'openrouter', label: tx('settings.image.protocol.openrouter') },
        ]}
        onProtocolChange={handleProtocolChange}
        baseUrlPlaceholder={preset.base_url}
      />

      <ApiKeyField draft={draft} form={form} id={`${idBase}-apikey`} hint={tx('settings.image.apiKeyHint')} />

      <div className="space-y-1.5">
        <Label htmlFor={`${idBase}-model`} className="text-xs font-medium text-muted-foreground">
          {tx('settings.llm.defaultModel')}
        </Label>
        <Input
          id={`${idBase}-model`}
          aria-label={tx('settings.llm.defaultModel')}
          className="font-mono text-xs"
          value={draft.default_model}
          disabled={busy}
          placeholder={isVolcengine ? 'doubao-seedream-5-5-261028 / ep-…' : preset.default_model}
          onChange={(event) => form.patch({ default_model: event.target.value })}
        />
        <p className="text-xs text-muted-foreground">{tx('settings.image.modelHint')}</p>
      </div>

      <div className="space-y-1.5">
        <span className="block text-xs font-medium text-muted-foreground">{tx('settings.image.quickPick')}</span>
        <ul role="list" className="divide-y divide-border overflow-hidden rounded-lg border border-border">
          {modelOptions.map((option) => {
            const active = model === option
            const optionProfile = isVolcengine ? seedreamProfileLabel(tx, option) : profileTagText
            return (
              <li key={option}>
                <button
                  type="button"
                  disabled={busy}
                  aria-pressed={active}
                  onClick={() => form.patch({ default_model: option })}
                  className={cn(
                    'flex w-full items-center gap-2.5 px-3 py-2 text-left transition-colors hover:bg-accent/50 disabled:opacity-60',
                    active && 'bg-accent',
                  )}
                >
                  <span
                    aria-hidden="true"
                    className={cn(
                      'flex size-4 shrink-0 items-center justify-center rounded-full border',
                      active ? 'border-link bg-link text-background' : 'border-border',
                    )}
                  >
                    {active && <Check className="size-3" />}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-mono text-xs text-foreground">{option}</span>
                    <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">{optionProfile}</span>
                  </span>
                  {option === preset.models[0] && <Tag tone="success">{tx('settings.image.latest')}</Tag>}
                </button>
              </li>
            )
          })}
        </ul>
      </div>

      <div className="space-y-1.5 rounded-lg bg-muted/40 p-3" aria-live="polite">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-muted-foreground">{tx('settings.image.compat')}</span>
          {model ? (
            <Tag tone="neutral">{profileTagText}</Tag>
          ) : (
            <span className="text-xs text-muted-foreground">{tx('settings.image.compatEmpty')}</span>
          )}
        </div>
        {model && <p className="break-words font-mono text-[11px] leading-relaxed text-muted-foreground">{compatParams}</p>}
        {isVolcengine && model.toLowerCase().startsWith('ep-') && (
          <p className="text-xs leading-relaxed text-muted-foreground">{tx('settings.image.endpointNote')}</p>
        )}
      </div>

      {!form.dirty && draft.enabled && !draft.available && draft.unavailableReason && (
        <p className="break-words text-xs text-status-warning-fg">{draft.unavailableReason}</p>
      )}
    </ProviderEditorFrame>
  )
}

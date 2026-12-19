import { Loader2, RefreshCw } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { NativeSelect } from '@/components/ui/native-select'
import { Tag } from '@/components/ui/tag'
import { useText } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { ApiKeyField, ProviderEditorFrame, ProviderIdentityFields } from './ProviderEditorParts'
import type { LLMPreset, LLMProviderView, LlmDraft, ProtocolKind } from './provider-types'
import type { ProviderForm } from './useProviderForm'

const PROTOCOL_OPTIONS: Array<{ value: ProtocolKind; label: string }> = [
  { value: 'openai', label: 'OpenAI' },
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'gemini', label: 'Gemini' },
]

const QUICK_PICK_LIMIT = 6

export function LlmProviderEditor({
  draft,
  form,
  idPrefix,
}: {
  draft: LlmDraft
  form: ProviderForm<LLMProviderView, LlmDraft, LLMPreset>
  idPrefix: string
}) {
  const tx = useText()
  const idBase = `${idPrefix}-provider`
  const { busy } = form

  return (
    <ProviderEditorFrame
      draft={draft}
      form={form}
      tags={<Tag tone="neutral">{draft.protocol.toUpperCase()}</Tag>}
      leadingActions={
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || !draft.base_url.trim()}
          onClick={() => void form.discoverModels()}
        >
          {form.pending === 'discover' ? <Loader2 className="animate-spin" /> : <RefreshCw />}
          {tx('settings.llm.discoverModels')}
        </Button>
      }
    >
      {draft.isNew && draft.preset && draft.preset !== 'custom' && (
        <p className="text-xs leading-relaxed text-muted-foreground">{tx('settings.llm.presetHint')}</p>
      )}

      <ProviderIdentityFields
        draft={draft}
        form={form}
        idBase={idBase}
        protocolOptions={PROTOCOL_OPTIONS}
        onProtocolChange={(protocol) => form.patch({ protocol })}
        baseUrlPlaceholder="https://api.openai.com/v1"
      />

      <ApiKeyField draft={draft} form={form} id={`${idBase}-apikey`} />

      <div className="grid gap-4 sm:grid-cols-2">
        <div className="space-y-1.5">
          <Label htmlFor={`${idBase}-model`} className="text-xs font-medium text-muted-foreground">
            {tx('settings.llm.defaultModel')}
          </Label>
          <Input
            id={`${idBase}-model`}
            aria-label={tx('settings.llm.defaultModel')}
            value={draft.default_model}
            disabled={busy}
            onChange={(event) => form.patch({ default_model: event.target.value })}
          />
        </div>

        <div className="space-y-1.5">
          <Label htmlFor={`${idBase}-models`} className="text-xs font-medium text-muted-foreground">
            {tx('settings.llm.models')}
          </Label>
          <NativeSelect
            id={`${idBase}-models`}
            aria-label={tx('settings.llm.models')}
            className="w-full"
            value={draft.models.includes(draft.default_model) ? draft.default_model : ''}
            disabled={busy || draft.models.length === 0}
            onChange={(event) => {
              if (event.target.value) form.patch({ default_model: event.target.value })
            }}
          >
            <option value="">{tx('settings.llm.selectModel')}</option>
            {draft.models.map((model) => (
              <option key={model} value={model}>
                {model}
              </option>
            ))}
          </NativeSelect>
        </div>
      </div>

      {draft.models.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {draft.models.slice(0, QUICK_PICK_LIMIT).map((model) => (
            <button
              key={model}
              type="button"
              disabled={busy}
              onClick={() => form.patch({ default_model: model })}
              className={cn(
                'max-w-full truncate rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors',
                draft.default_model === model
                  ? 'border-link bg-link/10 text-link'
                  : 'border-border bg-muted/40 text-muted-foreground hover:text-foreground',
              )}
            >
              {model}
            </button>
          ))}
        </div>
      )}
    </ProviderEditorFrame>
  )
}

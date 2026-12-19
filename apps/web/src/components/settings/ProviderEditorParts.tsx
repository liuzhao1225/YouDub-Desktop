import type { ReactNode } from 'react'
import { Eye, EyeOff, Loader2, Sparkles, Trash2 } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { NativeSelect } from '@/components/ui/native-select'
import { Surface } from '@/components/ui/surface'
import { Switch } from '@/components/ui/switch'
import { Tag } from '@/components/ui/tag'
import { useText } from '@/lib/i18n'
import type { ProviderAction } from './useProviderForm'
import type { ImageDraft, LlmDraft, ProviderDraft } from './provider-types'

type AnyDraft = LlmDraft | ImageDraft

/** The slice of `useProviderForm` the shared editor pieces read. */
export interface EditorForm {
  busy: boolean
  pending: ProviderAction | null
  dirty: boolean
  canDelete: boolean
  showApiKey: boolean
  notes: { discover: string; test: string; saved: string }
  patch(changes: Partial<ProviderDraft>): void
  toggleApiKey: () => void
  testConnection: () => Promise<void>
  save: () => Promise<void>
  remove: () => Promise<void>
}

const FIELD_LABEL = 'text-xs font-medium text-muted-foreground'

export function ProviderEditorFrame<D extends AnyDraft>({
  draft,
  form,
  tags,
  intro,
  leadingActions,
  children,
}: {
  draft: D
  form: EditorForm
  tags: ReactNode
  intro?: ReactNode
  leadingActions?: ReactNode
  children: ReactNode
}) {
  const tx = useText()
  const { busy, notes } = form
  return (
    <Surface
      as="form"
      onSubmit={(event) => {
        event.preventDefault()
        if (!busy && draft.name.trim()) void form.save()
      }}
      className="space-y-4 p-4 sm:p-5"
    >
      <div className="space-y-2 border-b border-border pb-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="truncate text-sm font-semibold">{draft.name || draft.id}</span>
            {tags}
            {form.dirty && <Tag tone="warning">{tx('workflows.unsaved')}</Tag>}
          </div>
          <label className="flex items-center gap-2 text-xs text-muted-foreground">
            <span>{tx('settings.llm.enabled')}</span>
            <Switch
              aria-label={tx('settings.llm.enabled')}
              checked={draft.enabled}
              disabled={busy}
              onCheckedChange={(checked) => form.patch({ enabled: checked })}
            />
          </label>
        </div>
        {intro}
      </div>

      {children}

      {(notes.discover || notes.test || notes.saved) && (
        <div role="status" className="space-y-1 text-xs text-status-success-fg">
          {notes.discover && <p>{notes.discover}</p>}
          {notes.test && <p>{notes.test}</p>}
          {notes.saved && <p>{notes.saved}</p>}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2 border-t border-border pt-3">
        {leadingActions}
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || !draft.base_url.trim() || !draft.default_model.trim()}
          onClick={() => void form.testConnection()}
        >
          {form.pending === 'test' ? <Loader2 className="animate-spin" /> : <Sparkles />}
          {tx('settings.llm.testConnection')}
        </Button>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {form.canDelete && (
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void form.remove()}>
              {form.pending === 'delete' ? <Loader2 className="animate-spin" /> : <Trash2 />}
              {tx('settings.llm.deleteProvider')}
            </Button>
          )}
          <Button type="submit" size="sm" disabled={busy || !draft.name.trim()}>
            {form.pending === 'save' && <Loader2 className="animate-spin" />}
            {tx('settings.save')}
          </Button>
        </div>
      </div>
    </Surface>
  )
}

/** Name, protocol and Base URL rows. `idBase` namespaces the DOM ids (`<prefix>-<kind>-name`, …). */
export function ProviderIdentityFields<D extends AnyDraft>({
  draft,
  form,
  idBase,
  protocolOptions,
  onProtocolChange,
  baseUrlPlaceholder,
}: {
  draft: D
  form: EditorForm
  idBase: string
  protocolOptions: Array<{ value: string; label: string }>
  onProtocolChange: (protocol: D['protocol']) => void
  baseUrlPlaceholder: string
}) {
  const tx = useText()
  return (
    <>
      <div className="grid gap-4 sm:grid-cols-2">
        <div className="space-y-1.5">
          <Label htmlFor={`${idBase}-name`} className={FIELD_LABEL}>
            {tx('settings.llm.name')}
          </Label>
          <Input
            id={`${idBase}-name`}
            aria-label={tx('settings.llm.name')}
            value={draft.name}
            disabled={form.busy}
            onChange={(event) => form.patch({ name: event.target.value })}
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor={`${idBase}-protocol`} className={FIELD_LABEL}>
            {tx('settings.llm.protocol')}
          </Label>
          <NativeSelect
            id={`${idBase}-protocol`}
            aria-label={tx('settings.llm.protocol')}
            className="w-full"
            value={draft.protocol}
            disabled={form.busy}
            onChange={(event) => onProtocolChange(event.target.value as D['protocol'])}
          >
            {protocolOptions.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </NativeSelect>
        </div>
      </div>

      <div className="space-y-1.5">
        <Label htmlFor={`${idBase}-baseurl`} className={FIELD_LABEL}>
          {tx('settings.llm.baseUrl')}
        </Label>
        <Input
          id={`${idBase}-baseurl`}
          aria-label={tx('settings.llm.baseUrl')}
          value={draft.base_url}
          disabled={form.busy}
          placeholder={baseUrlPlaceholder}
          onChange={(event) => form.patch({ base_url: event.target.value })}
        />
      </div>
    </>
  )
}

export function ApiKeyField<D extends AnyDraft>({
  draft,
  form,
  id,
  hint,
}: {
  draft: D
  form: EditorForm
  id: string
  hint?: string
}) {
  const tx = useText()
  const keyKept = draft.hasApiKey && !draft.clearApiKey
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Label htmlFor={id} className={FIELD_LABEL}>
            {tx('settings.llm.apiKey')}
          </Label>
          {keyKept && draft.apiKeyHint && <Tag tone="success">{draft.apiKeyHint}</Tag>}
        </div>
        {keyKept && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={form.busy}
            onClick={() => form.patch({ apiKey: '', clearApiKey: true })}
          >
            {tx('settings.llm.clearApiKey')}
          </Button>
        )}
      </div>
      <div className="flex items-center gap-1.5">
        <Input
          id={id}
          aria-label={tx('settings.llm.apiKey')}
          className="min-w-0 flex-1"
          type={form.showApiKey ? 'text' : 'password'}
          autoComplete="off"
          value={draft.apiKey}
          disabled={form.busy}
          placeholder={
            draft.clearApiKey
              ? tx('settings.llm.keyCleared')
              : draft.hasApiKey && draft.apiKeyHint
                ? draft.apiKeyHint
                : tx('settings.llm.apiKeyPlaceholder')
          }
          onChange={(event) => form.patch({ apiKey: event.target.value, clearApiKey: false })}
        />
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          disabled={form.busy}
          aria-label={form.showApiKey ? tx('settings.llm.hideKey') : tx('settings.llm.showKey')}
          onClick={form.toggleApiKey}
        >
          {form.showApiKey ? <EyeOff className="size-4" /> : <Eye className="size-4" />}
        </Button>
      </div>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  )
}

import { Plus } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { NativeSelect } from '@/components/ui/native-select'
import { Surface } from '@/components/ui/surface'
import { useText } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import type { ProviderViewBase } from './provider-types'

interface ProviderGroupProps<V extends ProviderViewBase> {
  heading: string
  headingClassName?: string
  providers: V[]
  /** Id of the saved provider currently open in the editor. */
  selectedId: string | null
  /** Name of an unsaved "new provider" draft to list below the saved ones. */
  draftName?: string
  /** Shown instead of the list when there are no providers. */
  emptyText?: string
  presets: Array<{ id: string; name: string }>
  presetValue: string
  presetLabel?: string
  presetAriaLabel: string
  addLabel: string
  busy: boolean
  onSelect: (provider: V) => void
  onPresetChange: (presetId: string) => void
  onAdd: () => void
}

/** Sidebar block for one provider kind: saved rows, optional draft row and the preset picker. */
export function ProviderGroup<V extends ProviderViewBase>({
  heading,
  headingClassName,
  providers,
  selectedId,
  draftName,
  emptyText,
  presets,
  presetValue,
  presetLabel,
  presetAriaLabel,
  addLabel,
  busy,
  onSelect,
  onPresetChange,
  onAdd,
}: ProviderGroupProps<V>) {
  const tx = useText()
  const showList = providers.length > 0 || draftName !== undefined
  return (
    <>
      <span
        className={cn(
          'block px-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground',
          headingClassName,
        )}
      >
        {heading}
      </span>
      {!showList && emptyText && <Surface className="p-4 text-xs text-muted-foreground">{emptyText}</Surface>}

      {showList && (
        <Surface className="divide-y divide-border overflow-hidden">
          {providers.map((provider) => {
            const selected = selectedId === provider.id
            const statusText = !provider.enabled
              ? tx('settings.llm.disabled')
              : provider.available
                ? tx('settings.llm.available')
                : tx('settings.llm.unconfigured')
            return (
              <button
                key={provider.id}
                type="button"
                aria-current={selected ? 'true' : undefined}
                onClick={() => onSelect(provider)}
                className={cn(
                  'flex w-full items-start gap-2.5 px-3 py-2.5 text-left transition-colors hover:bg-accent/50',
                  selected && 'bg-accent',
                )}
              >
                <span
                  aria-hidden="true"
                  className={cn(
                    'mt-1.5 size-2 shrink-0 rounded-full',
                    !provider.enabled
                      ? 'bg-muted-foreground/40'
                      : provider.available
                        ? 'bg-status-success-fg'
                        : 'bg-status-warning-fg',
                  )}
                />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium text-foreground">{provider.name}</span>
                  <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">
                    {provider.default_model || provider.protocol?.toUpperCase()} · {statusText}
                  </span>
                </span>
              </button>
            )
          })}
          {draftName !== undefined && (
            <div className="flex items-start gap-2.5 bg-accent px-3 py-2.5 text-left">
              <span aria-hidden="true" className="mt-1.5 size-2 shrink-0 rounded-full bg-link" />
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium text-foreground">{draftName}</span>
                <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">{tx('workflows.draft')}</span>
              </span>
            </div>
          )}
        </Surface>
      )}

      <Surface className={cn('space-y-2', presetLabel ? 'p-3' : 'p-2.5')}>
        {presetLabel && <span className="block text-xs font-medium text-muted-foreground">{presetLabel}</span>}
        <NativeSelect
          aria-label={presetAriaLabel}
          className="w-full"
          value={presetValue}
          disabled={busy}
          onChange={(event) => onPresetChange(event.target.value)}
        >
          {presets.map((preset) => (
            <option key={preset.id} value={preset.id}>
              {preset.name}
            </option>
          ))}
        </NativeSelect>
        <Button type="button" size="sm" variant="outline" className="w-full" disabled={busy} onClick={onAdd}>
          <Plus />
          {addLabel}
        </Button>
      </Surface>
    </>
  )
}

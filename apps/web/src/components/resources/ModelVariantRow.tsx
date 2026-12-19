import { Trash2 } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { NativeSelect } from '@/components/ui/native-select'
import { Tag } from '@/components/ui/tag'
import { ResourceRow } from '@/components/resource-row'
import { useText } from '@/lib/i18n'
import { describeModel } from '@/lib/model-descriptions'
import type { ResourceAction, ResourceEntry } from '@/lib/resource-state'
import type { ResolvedVariantGroup } from './resource-readiness'

interface ModelVariantRowProps {
  entry: ResourceEntry
  /** Variant picker data for multi-variant models (Whisper, Qwen3-ASR); absent for single-file models. */
  group?: ResolvedVariantGroup
  busy: boolean
  selectDisabled: boolean
  deleteDisabled: boolean
  confirmingDelete: boolean
  onSelectVariant: (variantId: string) => void
  onRequestDelete: (downloadId: string) => void
  onConfirmDelete: (downloadId: string) => void
  onCancelDelete: () => void
  onAction: (action: ResourceAction, entry: ResourceEntry) => void
}

/** One local-model row: optional variant picker, "other installed variant" shortcut and two-step weight removal. */
export function ModelVariantRow({
  entry,
  group,
  busy,
  selectDisabled,
  deleteDisabled,
  confirmingDelete,
  onSelectVariant,
  onRequestDelete,
  onConfirmDelete,
  onCancelDelete,
  onAction,
}: ModelVariantRowProps) {
  const tx = useText()
  const current = group?.current
  const targetId = entry.downloadId ?? entry.id
  const label = [entry.name, entry.variant].filter(Boolean).join(' ')
  const altVariant =
    group && current && entry.status !== 'ready'
      ? group.installed.find((variant) => variant.id !== current.id)
      : undefined

  const variantControl =
    group && current ? (
      <NativeSelect
        size="sm"
        aria-label={tx(group.config.selectLabelKey)}
        className={group.config.selectClassName}
        disabled={selectDisabled}
        value={current.id}
        onChange={(event) => onSelectVariant(event.target.value)}
      >
        {group.variants.map((variant) => (
          <option key={variant.id} value={variant.id} title={describeModel(variant.id, tx)}>
            {variant.id}
            {variant.recommended ? ` (${tx('settings.resources.recommended')})` : ''}
            {variant.installed || variant.status === 'ready' ? ` · ${tx('resource.status.ready')}` : ''}
          </option>
        ))}
      </NativeSelect>
    ) : undefined

  const badge =
    entry.optional || altVariant ? (
      <span className="inline-flex items-center gap-1.5">
        {entry.optional && <Tag tone="neutral">{tx('settings.resources.optional')}</Tag>}
        {altVariant && (
          <button
            type="button"
            onClick={() => onSelectVariant(altVariant.id)}
            className="inline-flex cursor-pointer border-0 bg-transparent p-0"
          >
            <Tag tone="info">{tx('settings.resources.whisper.installedVariant', { variant: altVariant.id })}</Tag>
          </button>
        )}
      </span>
    ) : undefined

  const removeAction =
    entry.status !== 'ready' ? undefined : confirmingDelete ? (
      <div className="flex items-center gap-1.5">
        <Button
          variant="destructive"
          size="sm"
          disabled={deleteDisabled}
          aria-label={`${tx('settings.resources.confirmRemove')} ${label}`}
          onClick={() => onConfirmDelete(targetId)}
        >
          {tx('settings.resources.confirmRemove')}
        </Button>
        <Button variant="ghost" size="sm" disabled={deleteDisabled} onClick={onCancelDelete}>
          {tx('settings.resources.cancel')}
        </Button>
      </div>
    ) : (
      <Button
        variant="ghost"
        size="sm"
        disabled={deleteDisabled}
        aria-label={`${tx('settings.resources.deleteModel')} ${label}`}
        onClick={() => onRequestDelete(targetId)}
      >
        <Trash2 />
        {tx('settings.resources.remove')}
      </Button>
    )

  return (
    <ResourceRow
      compact
      entry={entry}
      subtitle={describeModel(current?.id, tx)}
      busy={busy}
      variantControl={variantControl}
      badge={badge}
      extraAction={removeAction}
      onAction={onAction}
    />
  )
}

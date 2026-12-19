import { useState } from 'react'
import { SectionCard } from '@/components/section-card'
import { Tag } from '@/components/ui/tag'
import { useText } from '@/lib/i18n'
import type { ResourceAction, ResourceEntry } from '@/lib/resource-state'
import { ModelVariantRow } from './ModelVariantRow'
import { isRowBusy, type ResolvedVariantGroup } from './resource-readiness'

interface ModelsSectionProps {
  entries: ResourceEntry[]
  groups: ResolvedVariantGroup[]
  requiredCount: number
  readyCount: number
  /** `checking` before the first inspection lands, which disables the variant pickers. */
  awaitingInspection: boolean
  checking: boolean
  preparing: boolean
  onSelectVariant: (entryId: string, variantId: string) => void
  onAction: (action: ResourceAction, entry: ResourceEntry) => void
  onDelete: (downloadId: string) => void
}

export function ModelsSection({
  entries,
  groups,
  requiredCount,
  readyCount,
  awaitingInspection,
  checking,
  preparing,
  onSelectVariant,
  onAction,
  onDelete,
}: ModelsSectionProps) {
  const tx = useText()
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)

  return (
    <SectionCard
      title={tx('settings.resources.local.models')}
      action={<Tag tone={readyCount === requiredCount && requiredCount > 0 ? 'success' : 'neutral'}>{readyCount} / {requiredCount}</Tag>}
    >
      <div className="divide-y divide-border px-4">
        {entries.map((entry) => (
          <ModelVariantRow
            key={entry.id}
            entry={entry}
            group={groups.find((group) => group.config.entryId === entry.id && group.current)}
            busy={isRowBusy(entry, { checkingWithoutInspection: awaitingInspection, preparing })}
            selectDisabled={awaitingInspection}
            deleteDisabled={checking || preparing}
            confirmingDelete={confirmDeleteId === (entry.downloadId ?? entry.id)}
            onSelectVariant={(variantId) => {
              setConfirmDeleteId(null)
              onSelectVariant(entry.id, variantId)
            }}
            onRequestDelete={setConfirmDeleteId}
            onConfirmDelete={(downloadId) => {
              setConfirmDeleteId(null)
              onDelete(downloadId)
            }}
            onCancelDelete={() => setConfirmDeleteId(null)}
            onAction={onAction}
          />
        ))}
      </div>
    </SectionCard>
  )
}

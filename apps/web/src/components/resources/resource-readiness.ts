import {
  mergeResourceEntries,
  toResourceEntryFromVariant,
  type ResourceEntry,
} from '@/lib/resource-state'
import type { MessageKey } from '@/locales'
import type { ResourceInventory, ResourcePreparation, WhisperVariant } from '@/runtime/setup-contracts'

/** Models that ship in several downloadable variants, each picked from a row-level selector. */
const VARIANT_GROUPS = [
  {
    entryId: 'whisper',
    label: 'Whisper',
    field: 'whisperVariants',
    selectLabelKey: 'settings.resources.whisper.selectVariant',
    selectClassName: 'w-52 shrink-0',
  },
  {
    entryId: 'qwen_asr',
    label: 'Qwen3-ASR',
    field: 'qwenAsrVariants',
    selectLabelKey: 'settings.resources.qwenAsr.selectVariant',
    selectClassName: 'w-60 shrink-0',
  },
] as const satisfies ReadonlyArray<{
  entryId: string
  label: string
  field: 'whisperVariants' | 'qwenAsrVariants'
  selectLabelKey: MessageKey
  selectClassName: string
}>

export type VariantSelection = Partial<Record<(typeof VARIANT_GROUPS)[number]['entryId'], string>>

export interface ResolvedVariantGroup {
  config: (typeof VARIANT_GROUPS)[number]
  variants: WhisperVariant[]
  /** The variant the row currently shows: explicit pick, else the active download, else recommended. */
  current?: WhisperVariant
  installed: WhisperVariant[]
}

const isTransferring = (variant: WhisperVariant) => variant.status === 'downloading' || variant.status === 'paused'

function resolveVariantGroups(
  inventory: ResourceInventory | undefined,
  inspection: ResourcePreparation | undefined,
  selection: VariantSelection,
): ResolvedVariantGroup[] {
  return VARIANT_GROUPS.map((config) => {
    const variants = inventory?.[config.field] ?? inspection?.[config.field] ?? []
    const picked = selection[config.entryId]
    const current =
      (picked ? variants.find((variant) => variant.id === picked) : undefined) ??
      variants.find(isTransferring) ??
      variants.find((variant) => variant.recommended) ??
      variants[0]
    return {
      config,
      variants,
      current,
      installed: variants.filter((variant) => variant.installed || variant.status === 'ready'),
    }
  })
}

function sumMissingBytes(entries: ResourceEntry[]): number {
  return entries.reduce((sum, entry) => {
    if (entry.status === 'ready') return sum
    const total = entry.progress?.total ?? 0
    const received = entry.progress?.received ?? 0
    return sum + Math.max(0, total - received)
  }, 0)
}

export interface ActiveTransfer {
  downloadId: string
  label: string
  status: 'downloading' | 'paused'
  received: number
  total: number
  speed: number
}

function findActiveTransfer(modelEntries: ResourceEntry[], groups: ResolvedVariantGroup[]): ActiveTransfer | null {
  for (const { config, variants } of groups) {
    const active =
      variants.find((variant) => variant.status === 'downloading') ?? variants.find((variant) => variant.status === 'paused')
    if (active) {
      return {
        downloadId: active.downloadId,
        label: `${config.label} · ${active.id}`,
        status: active.status === 'downloading' ? 'downloading' : 'paused',
        received: active.received,
        total: active.total,
        speed: active.speed ?? 0,
      }
    }
  }
  const entry = modelEntries.find((item) => item.status === 'preparing') ?? modelEntries.find((item) => item.status === 'paused')
  if (!entry) return null
  return {
    downloadId: entry.downloadId ?? entry.id,
    label: [entry.name, entry.variant].filter(Boolean).join(' · '),
    status: entry.status === 'preparing' ? 'downloading' : 'paused',
    received: entry.progress?.received ?? 0,
    total: entry.progress?.total ?? 0,
    speed: entry.progress?.speed ?? 0,
  }
}

const CORE_ENV_IDS = ['python', 'ffmpeg', 'dependencies', 'acceleration']

/** Everything the resources page shows, derived once from the controller snapshot. */
export function deriveResourceView(
  inventory: ResourceInventory | undefined,
  inspection: ResourcePreparation | undefined,
  selection: VariantSelection,
) {
  const entries = mergeResourceEntries(inspection?.entries ?? [], inventory?.resources?.entries)
  const environmentEntries = entries.filter((entry) => entry.group === 'environment')
  const modelEntries = entries.filter((entry) => entry.group === 'model')
  const groups = resolveVariantGroups(inventory, inspection, selection)
  const effectiveModelEntries = modelEntries.map((entry) => {
    const current = groups.find((group) => group.config.entryId === entry.id)?.current
    return current ? toResourceEntryFromVariant(entry, current) : entry
  })
  const preparing = inventory?.resources?.status === 'preparing'

  const whisperGroup = groups.find((group) => group.config.entryId === 'whisper')!
  const whisperEntry = modelEntries.find((entry) => entry.id === 'whisper')
  const currentWhisper = whisperGroup.current
  const anyWhisperReady = whisperEntry?.status === 'ready' || whisperGroup.installed.length > 0
  const missingPackages = new Set(
    inspection?.requirements.filter((req) => req.missingPackages?.length).map((req) => req.providerId),
  )
  const coreEnvMissingIds = environmentEntries
    .filter((entry) => CORE_ENV_IDS.includes(entry.id) && entry.status !== 'ready')
    .map((entry) => entry.id)
  const subtitleReady = coreEnvMissingIds.length === 0 && anyWhisperReady && !missingPackages.has('whisper')
  const targetWhisperId = currentWhisper?.downloadId ?? whisperEntry?.downloadId ?? whisperEntry?.id
  const subtitleMissingTargets = [
    ...coreEnvMissingIds.filter((id) => id !== 'dependencies'),
    ...(coreEnvMissingIds.includes('dependencies') || missingPackages.has('whisper') ? ['dependencies:whisper'] : []),
    ...(!anyWhisperReady && targetWhisperId ? [targetWhisperId] : []),
  ]
  const whisperMissingBytes = anyWhisperReady
    ? 0
    : currentWhisper
      ? Math.max(0, currentWhisper.total - currentWhisper.received)
      : whisperEntry
        ? sumMissingBytes([whisperEntry])
        : 0

  const requiredModelEntries = effectiveModelEntries.filter((entry) => !entry.optional)
  const otherModelEntries = requiredModelEntries.filter((entry) => entry.id !== 'whisper')
  const missingOtherModels = otherModelEntries.filter((entry) => entry.status !== 'ready')
  const missingDubbingPackages = otherModelEntries
    .filter((entry) => entry.status === 'ready' && missingPackages.has(entry.id))
    .map((entry) => `dependencies:${entry.id}`)
  const activeTransfer = findActiveTransfer(effectiveModelEntries, groups)

  return {
    environmentEntries,
    effectiveModelEntries,
    groups,
    preparing,
    subtitleReady,
    subtitleMissingTargets,
    subtitleMissingBytes: whisperMissingBytes,
    dubbingReady: subtitleReady && missingOtherModels.length === 0 && missingDubbingPackages.length === 0,
    dubbingMissingTargets: [
      ...new Set([
        ...subtitleMissingTargets,
        ...missingDubbingPackages,
        ...missingOtherModels.map((entry) => entry.downloadId ?? entry.id),
      ]),
    ],
    dubbingMissingBytes: whisperMissingBytes + sumMissingBytes(missingOtherModels),
    requiredModelEntries,
    modelReadyCount: requiredModelEntries.filter((entry) =>
      entry.id === 'whisper' ? anyWhisperReady : entry.status === 'ready',
    ).length,
    envReadyCount: environmentEntries.filter((entry) => entry.status === 'ready').length,
    activeTransfer,
    activeEnvEntry: !activeTransfer && preparing ? environmentEntries.find((entry) => entry.status === 'preparing') : undefined,
  }
}

/** Rows that can pause or resume stay clickable while a preparation is running. */
export function isRowBusy(
  entry: ResourceEntry,
  { checkingWithoutInspection, preparing }: { checkingWithoutInspection: boolean; preparing: boolean },
): boolean {
  if (entry.actions.includes('pause') || entry.actions.includes('resume')) return false
  return checkingWithoutInspection || preparing
}

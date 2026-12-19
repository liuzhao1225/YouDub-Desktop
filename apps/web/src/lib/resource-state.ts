import type { MessageKey } from '@/locales'

export type ResourceStatus = 'pending' | 'checking' | 'preparing' | 'paused' | 'ready' | 'failed' | 'blocked'
export type ResourcePhase = 'downloading' | 'installing' | 'verifying'
export type ResourceAction = 'prepare' | 'pause' | 'resume' | 'retry'

export interface ResourceEntry {
  id: string
  downloadId?: string
  name: string
  variant?: string
  group: 'environment' | 'model'
  optional?: boolean
  status: ResourceStatus
  phase?: ResourcePhase
  actions: ResourceAction[]
  dependencies: string[]
  detail?: string
  activity?: string
  error?: string
  source?: string
  progress?: { received: number; total: number; speed?: number }
}

/** Display-name message keys for environment steps; the one source for every resource surface. */
export const ENV_DISPLAY_NAMES: Record<string, MessageKey> = {
  acceleration: 'resource.inference',
  dependencies: 'resource.pythonDeps',
  resources: 'setup.resources',
  'youdub.download': 'resource.videoDownload',
}

export type ModelDownloadStatus = 'pending' | 'downloading' | 'paused' | 'ready' | 'failed'

/** The slice of a downloadable model variant that drives its resource row (structurally a `WhisperVariant`). */
export interface ModelVariantState {
  id: string
  downloadId: string
  status: ModelDownloadStatus
  received: number
  total: number
  speed?: number
  source?: string | null
  diskBytes?: number
  error?: string | null
}

/** Maps a model download status to the row status, phase and available actions. */
function projectDownloadStatus(status: ModelDownloadStatus): { status: ResourceStatus; phase?: ResourcePhase; actions: ResourceAction[] } {
  switch (status) {
    case 'downloading': return { status: 'preparing', phase: 'downloading', actions: ['pause'] }
    case 'paused': return { status: 'paused', phase: 'downloading', actions: ['resume'] }
    case 'failed': return { status: 'failed', actions: ['retry'] }
    case 'ready': return { status: 'ready', actions: [] }
    default: return { status: 'pending', actions: ['prepare'] }
  }
}

/** Projects the active variant of a multi-variant model (Whisper, Qwen3-ASR) onto its base resource entry. */
export function toResourceEntryFromVariant(entry: ResourceEntry, variant: ModelVariantState): ResourceEntry {
  const { status, phase, actions } = projectDownloadStatus(variant.status)
  const displayTotal = variant.diskBytes && variant.diskBytes > 0 ? variant.diskBytes : variant.total
  return {
    ...entry,
    downloadId: variant.downloadId,
    variant: variant.id,
    status,
    phase,
    actions,
    error: variant.error ?? undefined,
    source: variant.source ?? entry.source,
    progress:
      displayTotal > 0 || variant.received > 0
        ? { received: variant.received, total: displayTotal, speed: variant.speed }
        : undefined,
  }
}

type ResourceEntriesInput = {
  status?: string
  error?: string
  environment?: Array<{
    id: string; name: string; status: string; detail?: string; error?: string; source?: string; activity?: string
    phase?: ResourcePhase; progress?: { received: number; total: number; speed?: number }
  }>
  models?: Array<{
    id: string; name: string; variant?: string; optional?: boolean; status: string; received?: number; total?: number; speed?: number
    source?: string; error?: string
  }>
  requirements?: Array<{
    providerId: string; resourceId?: string; name?: string; downloadId?: string
    automatic?: boolean; ready?: boolean; dependencies?: string[]
  }>
}

function mapEnvStatus(status: string): ResourceStatus {
  if (status === 'running') return 'preparing'
  if (status === 'ready' || status === 'failed' || status === 'pending' || status === 'blocked') return status
  return 'pending'
}

export function resourceEntries(input: ResourceEntriesInput): ResourceEntry[] {
  const entries: ResourceEntry[] = []
  for (const step of input.environment ?? []) {
    const status = mapEnvStatus(step.status)
    entries.push({
      id: step.id,
      name: step.name,
      group: 'environment',
      status,
      phase: step.phase,
      actions: status === 'pending' ? ['prepare'] : status === 'failed' ? ['retry'] : [],
      dependencies: [],
      detail: step.detail,
      activity: step.activity,
      error: step.error,
      source: step.source,
      progress: step.progress,
    })
  }

  const reqByModelId = new Map<string, NonNullable<ResourceEntriesInput['requirements']>[number]>()
  for (const req of input.requirements ?? []) {
    const key = req.downloadId ?? req.resourceId ?? req.providerId
    reqByModelId.set(key, req)
  }

  for (const model of input.models ?? []) {
    const req = reqByModelId.get(model.id)
    const envBlocked = (req?.dependencies ?? []).length > 0 && input.environment?.some((e) => req!.dependencies!.includes(e.id) && e.status !== 'ready')
    // While the model phase is still running, a ready model is not yet reported as ready.
    const projected = projectDownloadStatus(model.status === 'ready' && input.status === 'models' ? 'pending' : (model.status as ModelDownloadStatus))
    const { status, phase, actions } = projected.status === 'pending' && envBlocked
      ? { status: 'blocked' as const, phase: undefined, actions: [] as ResourceAction[] }
      : projected
    entries.push({
      id: model.id,
      downloadId: req?.downloadId ?? model.id,
      name: model.name,
      variant: model.variant,
      group: 'model',
      ...(model.optional ? { optional: true } : {}),
      status,
      phase,
      actions,
      dependencies: req?.dependencies ?? [],
      source: model.source,
      error: model.error,
      progress: (model.total ?? 0) > 0 || (model.received ?? 0) > 0 ? { received: model.received ?? 0, total: model.total ?? 0, speed: model.speed } : undefined,
    })
  }
  return entries
}

export function mergeResourceEntries(inspected: ResourceEntry[], live?: ResourceEntry[]): ResourceEntry[] {
  if (!live?.length) return inspected
  if (!inspected.length) return live
  const byId = new Map(live.map((entry) => [entry.id, entry]))
  const merged = inspected.map((entry) => byId.get(entry.id) ?? entry)
  for (const entry of live) {
    if (!inspected.some((item) => item.id === entry.id)) merged.push(entry)
  }
  return merged
}

import type { useText } from '@/lib/i18n'
import {
  DEFAULT_IMAGE_PROVIDER,
  imageProfileLabel,
  mergeImageModels,
} from './provider-presets'
import type {
  ImageDraft,
  ImagePreset,
  ImageProviderView,
  LLMPreset,
  LLMProviderView,
  LlmDraft,
  ProbeResponse,
  ProviderViewBase,
} from './provider-types'

type TranslateFn = ReturnType<typeof useText>

/**
 * Everything that differs between the LLM and image provider forms; the shared
 * draft / save / test / delete state machine lives in `useProviderForm`.
 */
export interface ProviderKindSpec<V extends ProviderViewBase, D extends LlmDraft | ImageDraft, P extends { id: string }> {
  endpoint: string
  initialProviders: V[]
  /** Whether the last remaining saved provider may be deleted. */
  allowDeleteLast: boolean
  /** Whether connection probes carry `clear_api_key` (the LLM probe schema has no such field). */
  probeClearsKey: boolean
  toDraft(view: V): D
  draftFromPreset(preset: P, existing: V[]): D
  isDirty(draft: D, providers: V[]): boolean
  saveModels(draft: D): string[]
  describeProbe(tx: TranslateFn, result: ProbeResponse, draft: D): string
  /** Fields refreshed from the server when a late load meets a draft the user already edited. */
  mergeServer?(server: V, current: D): Partial<D>
}

function uniqueId(base: string, existing: ProviderViewBase[]): string {
  const taken = new Set(existing.map((item) => item.id))
  if (!taken.has(base)) return base
  let index = 2
  while (taken.has(`${base}-${index}`)) index += 1
  return `${base}-${index}`
}

function viewToDraft<P extends string>(view: ProviderViewBase, protocol: P) {
  return {
    id: view.id,
    name: view.name,
    protocol,
    preset: view.preset,
    base_url: view.base_url,
    default_model: view.default_model,
    models: [...(view.models ?? [])],
    enabled: view.enabled,
    requiresApiKey: view.requiresApiKey,
    hasApiKey: view.hasApiKey,
    apiKeyHint: view.apiKeyHint ?? '',
    available: view.available,
    unavailableReason: view.unavailableReason ?? '',
    apiKey: '',
    clearApiKey: false,
    isNew: false,
  }
}

function presetToDraft<P extends string>(
  preset: { id: string; name: string; base_url: string; default_model: string; models: string[] },
  protocol: P,
  requiresApiKey: boolean,
  existing: ProviderViewBase[],
) {
  return {
    id: uniqueId(preset.id || 'custom', existing),
    name: preset.name,
    protocol,
    preset: preset.id,
    base_url: preset.base_url,
    default_model: preset.default_model,
    models: [...preset.models],
    enabled: true,
    requiresApiKey,
    hasApiKey: false,
    apiKeyHint: '',
    available: false,
    unavailableReason: '',
    apiKey: '',
    clearApiKey: false,
    isNew: true,
  }
}

function sharedFieldsDirty(draft: LlmDraft | ImageDraft, base: ProviderViewBase, baseProtocol: string): boolean {
  return (
    draft.name !== base.name ||
    draft.protocol !== baseProtocol ||
    draft.base_url !== base.base_url ||
    draft.default_model !== base.default_model ||
    draft.enabled !== base.enabled ||
    Boolean(draft.apiKey.trim()) ||
    draft.clearApiKey
  )
}

export const llmSpec: ProviderKindSpec<LLMProviderView, LlmDraft, LLMPreset> = {
  endpoint: '/api/llm/providers',
  initialProviders: [],
  allowDeleteLast: true,
  probeClearsKey: false,
  toDraft: (view) => viewToDraft(view, view.protocol),
  draftFromPreset: (preset, existing) => presetToDraft(preset, preset.protocol, preset.requires_api_key, existing),
  isDirty(draft, providers) {
    if (draft.isNew) return true
    const base = providers.find((item) => item.id === draft.id)
    if (!base) return true
    return sharedFieldsDirty(draft, base, base.protocol) || draft.models.join('\n') !== base.models.join('\n')
  },
  saveModels(draft) {
    const current = draft.default_model.trim()
    return current ? Array.from(new Set([...draft.models, current])) : draft.models
  },
  describeProbe: (tx, result, draft) =>
    tx('settings.llm.testOk', { model: result.model || draft.default_model || '—', latencyMs: result.latencyMs ?? 0 }),
}

export const imageSpec: ProviderKindSpec<ImageProviderView, ImageDraft, ImagePreset> = {
  endpoint: '/api/image/providers',
  initialProviders: [DEFAULT_IMAGE_PROVIDER],
  allowDeleteLast: false,
  probeClearsKey: true,
  toDraft: (view) => viewToDraft(view, view.protocol ?? 'volcengine'),
  draftFromPreset: (preset, existing) => presetToDraft(preset, preset.protocol, true, existing),
  isDirty(draft, providers) {
    if (draft.isNew) return true
    const base = providers.find((item) => item.id === draft.id)
    if (!base) return true
    return sharedFieldsDirty(draft, base, base.protocol ?? 'volcengine')
  },
  saveModels: (draft) => mergeImageModels(draft.models, draft.default_model, true, draft.protocol),
  describeProbe(tx, result, draft) {
    const model = result.model || draft.default_model
    return tx('settings.image.testOk', {
      model: model || '—',
      profile: imageProfileLabel(tx, result.profile, model, draft.protocol),
      latencyMs: result.latencyMs ?? 0,
    })
  },
  mergeServer: (server, current) => ({ models: mergeImageModels(server.models, '', false, current.protocol) }),
}

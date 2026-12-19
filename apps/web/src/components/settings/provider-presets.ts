import type { MessageKey } from '@/locales'
import type { useText } from '@/lib/i18n'
import type { ImagePreset, ImageProtocolKind, ImageProviderView, LLMPreset } from './provider-types'

/**
 * LLM presets come from `/api/llm/presets`. This list only keeps the form usable
 * when that endpoint fails or returns nothing.
 */
const FALLBACK_LLM_PRESETS: LLMPreset[] = [
  {
    id: 'openai',
    name: 'OpenAI',
    protocol: 'openai',
    base_url: 'https://api.openai.com/v1',
    default_model: 'gpt-4o-mini',
    models: ['gpt-4o-mini'],
    requires_api_key: true,
  },
  {
    id: 'custom',
    name: 'Custom',
    protocol: 'openai',
    base_url: '',
    default_model: '',
    models: [],
    requires_api_key: true,
  },
]

export function resolveLlmPresets(serverPresets: LLMPreset[]): LLMPreset[] {
  return serverPresets.length > 0 ? serverPresets : FALLBACK_LLM_PRESETS
}

const SEEDREAM_MODELS = [
  'doubao-seedream-5-5-261028',
  'doubao-seedream-5-0-260128',
  'doubao-seedream-4-5-251128',
  'doubao-seedream-4-0-250828',
  'doubao-seededit-3-0-i2i-250628',
]

const OPENAI_IMAGE_MODELS = ['gpt-image-1.5', 'gpt-image-1', 'gpt-image-1-mini']

const GEMINI_IMAGE_MODELS = ['gemini-2.5-flash-image', 'gemini-3-pro-image-preview']

const OPENROUTER_IMAGE_MODELS = [
  'bytedance-seed/seedream-5-5',
  'google/gemini-2.5-flash-image',
  'black-forest-labs/flux.2-klein-4b',
]

export const IMAGE_PRESETS: ImagePreset[] = [
  {
    id: 'volcengine',
    name: '火山方舟 (Seedream)',
    protocol: 'volcengine',
    base_url: 'https://ark.cn-beijing.volces.com/api/v3',
    default_model: SEEDREAM_MODELS[0],
    models: [...SEEDREAM_MODELS],
  },
  {
    id: 'openai-image',
    name: 'OpenAI 兼容 (gpt-image)',
    protocol: 'openai',
    base_url: 'https://api.openai.com/v1',
    default_model: OPENAI_IMAGE_MODELS[0],
    models: [...OPENAI_IMAGE_MODELS],
  },
  {
    id: 'gemini-image',
    name: 'Google Gemini (Nano Banana)',
    protocol: 'gemini',
    base_url: 'https://generativelanguage.googleapis.com',
    default_model: GEMINI_IMAGE_MODELS[0],
    models: [...GEMINI_IMAGE_MODELS],
  },
  {
    id: 'openrouter-image',
    name: 'OpenRouter',
    protocol: 'openrouter',
    base_url: 'https://openrouter.ai/api/v1',
    default_model: OPENROUTER_IMAGE_MODELS[0],
    models: [...OPENROUTER_IMAGE_MODELS],
  },
]

/** Row shown before `/api/settings` reports any saved image provider. */
export const DEFAULT_IMAGE_PROVIDER: ImageProviderView = {
  id: 'volcengine',
  name: IMAGE_PRESETS[0].name,
  protocol: 'volcengine',
  preset: 'volcengine',
  base_url: IMAGE_PRESETS[0].base_url,
  default_model: IMAGE_PRESETS[0].default_model,
  models: [...IMAGE_PRESETS[0].models],
  enabled: true,
  requiresApiKey: true,
  hasApiKey: false,
  apiKeyHint: '',
  available: false,
  unavailableReason: null,
}

export function imagePresetForProtocol(protocol: ImageProtocolKind): ImagePreset {
  return IMAGE_PRESETS.find((item) => item.protocol === protocol) ?? IMAGE_PRESETS[0]
}

export function mergeImageModels(
  models: string[],
  current = '',
  putCurrentFirst = false,
  protocol: ImageProtocolKind = 'volcengine',
): string[] {
  const presetModels = imagePresetForProtocol(protocol).models
  const trimmed = current.trim()
  const extras = [...models, trimmed].filter((item) => item && !presetModels.includes(item))
  const ordered = putCurrentFirst && trimmed ? [trimmed, ...presetModels, ...extras] : [...presetModels, ...extras]
  return Array.from(new Set(ordered))
}

export type SeedreamProfile = 'seededit-3.0' | 'seedream-4.x' | 'seedream-5.5'

const SEEDREAM_PROFILE_KEYS: Record<SeedreamProfile, MessageKey> = {
  'seededit-3.0': 'settings.image.profile.seededit3',
  'seedream-4.x': 'settings.image.profile.seedream4',
  'seedream-5.5': 'settings.image.profile.seedream55',
}

export const SEEDREAM_PROFILE_PARAMS: Record<SeedreamProfile, string> = {
  'seededit-3.0': 'image: string · size: adaptive',
  'seedream-4.x': 'image: [...] · size: 2K · sequential_image_generation: disabled',
  'seedream-5.5': 'image: [...] · size: 2K',
}

// Mirrors backend/app/server/cover_translate.py resolve_seedream_profile.
export function detectSeedreamProfile(model: string): SeedreamProfile {
  const value = model.trim().toLowerCase()
  if (/seededit-3[-.]0/.test(value)) return 'seededit-3.0'
  if (
    /seedream-(4[-.]0|4[-.]5|5[-.]0-lite)/.test(value) ||
    ((value.includes('seedream-5-0') || value.includes('seedream-5.0')) &&
      !value.includes('pro') &&
      !value.includes('flash'))
  ) {
    return 'seedream-4.x'
  }
  return 'seedream-5.5'
}

type TranslateFn = ReturnType<typeof useText>

/** Localized compatibility-mode label for a model, honouring the profile the backend reports when it does. */
export function imageProfileLabel(
  tx: TranslateFn,
  rawProfile?: string,
  model = '',
  protocol: ImageProtocolKind = 'volcengine',
): string {
  if (rawProfile === 'seededit-3.0' || rawProfile === 'seedream-4.x' || rawProfile === 'seedream-5.5') {
    return tx(SEEDREAM_PROFILE_KEYS[rawProfile])
  }
  if (rawProfile === 'openai-images' || (!rawProfile && protocol === 'openai')) {
    return tx('settings.image.profile.openai')
  }
  if (rawProfile === 'gemini-image' || (!rawProfile && protocol === 'gemini')) {
    return tx('settings.image.profile.gemini')
  }
  if (rawProfile === 'openrouter-images' || (!rawProfile && protocol === 'openrouter')) {
    return tx('settings.image.profile.openrouter')
  }
  if (rawProfile) return rawProfile
  return tx(SEEDREAM_PROFILE_KEYS[detectSeedreamProfile(model)])
}

export function seedreamProfileLabel(tx: TranslateFn, model: string): string {
  return tx(SEEDREAM_PROFILE_KEYS[detectSeedreamProfile(model)])
}

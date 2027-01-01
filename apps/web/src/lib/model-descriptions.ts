import type { MessageKey } from '@/locales'

/**
 * Single source of truth for the short, localized description of each local
 * ASR model. The Resources page, Workbench quick selector and Workflow node
 * settings all read from here.
 */
export const LOCAL_ASR_MODEL_DESC_KEYS: Readonly<Record<string, MessageKey>> = {
  'SenseVoiceSmall-int8': 'setup.sensevoice',
  'large-v3-turbo': 'settings.resources.whisper.desc.large-v3-turbo',
  'large-v3': 'settings.resources.whisper.desc.large-v3',
  medium: 'settings.resources.whisper.desc.medium',
  small: 'settings.resources.whisper.desc.small',
  tiny: 'settings.resources.whisper.desc.tiny',
  'Qwen3-ASR-0.6B-hf': 'settings.resources.qwenAsr.desc.Qwen3-ASR-0.6B-hf',
  'Qwen3-ASR-1.7B-hf': 'settings.resources.qwenAsr.desc.Qwen3-ASR-1.7B-hf',
}

/** Locale key describing a local ASR model id, or undefined when the id has no known description. */
export function modelDescriptionKey(modelId: string | null | undefined): MessageKey | undefined {
  if (!modelId) return undefined
  return Object.prototype.hasOwnProperty.call(LOCAL_ASR_MODEL_DESC_KEYS, modelId) ? LOCAL_ASR_MODEL_DESC_KEYS[modelId] : undefined
}

/** Localized description for a local ASR model id, or undefined when unknown. */
export function describeModel(modelId: string | null | undefined, tx: (key: MessageKey) => string): string | undefined {
  const key = modelDescriptionKey(modelId)
  return key ? tx(key) : undefined
}

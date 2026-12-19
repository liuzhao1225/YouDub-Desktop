import type { ThemePreference } from '@/lib/theme'

export type ProtocolKind = 'openai' | 'anthropic' | 'gemini'
export type ImageProtocolKind = 'volcengine' | 'openai' | 'gemini' | 'openrouter'

export interface LLMPreset {
  id: string
  name: string
  protocol: ProtocolKind
  base_url: string
  default_model: string
  models: string[]
  requires_api_key: boolean
}

export interface ImagePreset {
  id: string
  name: string
  protocol: ImageProtocolKind
  base_url: string
  default_model: string
  models: string[]
}

/** Fields every provider row returned by the backend carries, regardless of LLM or image kind. */
export interface ProviderViewBase {
  id: string
  name: string
  protocol?: string
  preset: string
  base_url: string
  default_model: string
  models: string[]
  enabled: boolean
  requiresApiKey: boolean
  hasApiKey: boolean
  apiKeyHint: string
  available: boolean
  unavailableReason?: string | null
}

export interface LLMProviderView extends ProviderViewBase {
  protocol: ProtocolKind
  unavailableReason: string | null
}

export interface ImageProviderView extends ProviderViewBase {
  protocol?: ImageProtocolKind
}

/** Editable copy of a provider plus the transient API-key / new-row state of the form. */
export interface ProviderDraft<Protocol extends string = string> {
  id: string
  name: string
  protocol: Protocol
  preset: string
  base_url: string
  default_model: string
  models: string[]
  enabled: boolean
  requiresApiKey: boolean
  hasApiKey: boolean
  apiKeyHint: string
  available: boolean
  unavailableReason: string
  apiKey: string
  clearApiKey: boolean
  isNew: boolean
}

export type LlmDraft = ProviderDraft<ProtocolKind>
export type ImageDraft = ProviderDraft<ImageProtocolKind>

export interface ProbeResponse {
  ok: boolean
  latencyMs?: number
  model?: string
  profile?: string
  message?: string
}

export interface SettingsView {
  ui_language: string
  theme: ThemePreference
  data_dir: string | null
  default_data_dir: string
  proxy_url: string
  has_youtube_cookies?: boolean
  llm_providers?: LLMProviderView[]
  image_providers?: ImageProviderView[]
}

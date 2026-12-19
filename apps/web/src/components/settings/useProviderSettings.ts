import { useCallback, useEffect, useMemo, useState } from 'react'
import type { Request as ApiRequest } from '@/plugin/runtime/types'
import type { SettingsFocusSection } from '@/lib/settings-navigation'
import { DEFAULT_IMAGE_PROVIDER, IMAGE_PRESETS, resolveLlmPresets } from './provider-presets'
import { imageSpec, llmSpec } from './provider-specs'
import type { ImageProviderView, LLMPreset, LLMProviderView } from './provider-types'
import { useProviderForm } from './useProviderForm'

export type ProviderKind = 'llm' | 'image'

function errorMessage(failure: unknown): string {
  return failure instanceof Error ? failure.message : String(failure)
}

/** Models tab state: both provider forms, the shared error banner and which form is open. */
export function useProviderSettings(request: ApiRequest, focusSection?: SettingsFocusSection) {
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [activeKind, setActiveKind] = useState<ProviderKind>(focusSection === 'volcengine' ? 'image' : 'llm')
  const [serverPresets, setServerPresets] = useState<LLMPreset[]>([])
  const [selectedPreset, setSelectedPreset] = useState('openai')
  const [selectedImagePreset, setSelectedImagePreset] = useState('openai-image')
  const llm = useProviderForm(llmSpec, request, setError)
  const image = useProviderForm(imageSpec, request, setError)
  const presets = useMemo(() => resolveLlmPresets(serverPresets), [serverPresets])
  const { hydrate: hydrateLlm } = llm
  const { hydrate: hydrateImage } = image

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    void Promise.all([
      request<{ items: LLMProviderView[] }>('/api/llm/providers', { signal }),
      request<{ items: LLMPreset[] }>('/api/llm/presets', { signal }).catch(() => ({ items: [] as LLMPreset[] })),
    ])
      .then(([providers, presetList]) => {
        if (signal.aborted) return
        hydrateLlm(providers.items ?? [])
        setServerPresets(presetList.items ?? [])
      })
      .catch((failure) => {
        if (!signal.aborted) setError(errorMessage(failure))
      })
      .finally(() => {
        if (!signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [request, hydrateLlm])

  /** Image providers arrive with `GET /api/settings`. */
  const hydrateImageProviders = useCallback(
    (items?: ImageProviderView[]) => hydrateImage(items?.length ? items : [DEFAULT_IMAGE_PROVIDER]),
    [hydrateImage],
  )
  const reportLoadError = useCallback((message: string) => setError((current) => current || message), [])

  function selectLlmProvider(provider: LLMProviderView) {
    image.discardNew()
    llm.select(provider, activeKind === 'llm')
    setActiveKind('llm')
  }

  function selectImageProvider(provider: ImageProviderView) {
    llm.discardNew()
    image.select(provider, activeKind === 'image')
    setActiveKind('image')
  }

  function addLlmProvider(presetId = selectedPreset) {
    const preset = presets.find((item) => item.id === presetId) ?? presets[0]
    if (!preset) return
    image.discardNew()
    llm.addFromPreset(preset)
    setActiveKind('llm')
  }

  function addImageProvider(presetId = selectedImagePreset) {
    const preset = IMAGE_PRESETS.find((item) => item.id === presetId) ?? IMAGE_PRESETS[0]
    llm.discardNew()
    image.addFromPreset(preset)
    setActiveKind('image')
  }

  const active = activeKind === 'image' ? image : llm
  return {
    error,
    loading,
    activeKind,
    llm,
    image,
    presets,
    selectedPreset,
    selectedImagePreset,
    setSelectedPreset,
    setSelectedImagePreset,
    selectLlmProvider,
    selectImageProvider,
    addLlmProvider,
    addImageProvider,
    hydrateImageProviders,
    reportLoadError,
    canSaveActive: active.canSave,
    saveActive: active.save,
  }
}

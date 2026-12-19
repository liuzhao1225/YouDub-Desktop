import { useCallback, useRef, useState } from 'react'
import { useText } from '@/lib/i18n'
import type { Request as ApiRequest } from '@/plugin/runtime/types'
import type { ProviderKindSpec } from './provider-specs'
import type { ImageDraft, LlmDraft, ProbeResponse, ProviderViewBase } from './provider-types'

export type ProviderAction = 'test' | 'save' | 'delete' | 'discover'

interface ProviderNotes {
  discover: string
  test: string
  saved: string
}

const NO_NOTES: ProviderNotes = { discover: '', test: '', saved: '' }

function errorMessage(failure: unknown): string {
  return failure instanceof Error ? failure.message : String(failure)
}

function upsert<V extends { id: string }>(items: V[], saved: V): V[] {
  return items.some((item) => item.id === saved.id)
    ? items.map((item) => (item.id === saved.id ? saved : item))
    : [...items, saved]
}

/**
 * Draft / dirty / save / test / delete / clear-key state machine shared by the
 * LLM and image provider forms. `setError` is the tab-level error banner.
 */
export function useProviderForm<V extends ProviderViewBase, D extends LlmDraft | ImageDraft, P extends { id: string }>(
  spec: ProviderKindSpec<V, D, P>,
  request: ApiRequest,
  setError: (message: string) => void,
) {
  const tx = useText()
  const [providers, setProviders] = useState<V[]>(spec.initialProviders)
  const [draft, setDraft] = useState<D | null>(() =>
    spec.initialProviders[0] ? spec.toDraft(spec.initialProviders[0]) : null,
  )
  const [showApiKey, setShowApiKey] = useState(false)
  const [pending, setPending] = useState<ProviderAction | null>(null)
  const [notes, setNotes] = useState<ProviderNotes>(NO_NOTES)
  // True once the user edited the draft; a late server load must then not overwrite it.
  const touched = useRef(false)

  const firstDraft = (items: V[]): D | null => (items[0] ? spec.toDraft(items[0]) : null)

  const resetTransient = () => {
    setError('')
    setNotes(NO_NOTES)
    setShowApiKey(false)
  }

  const hydrate = useCallback(
    (items: V[]) => {
      const isTouched = touched.current
      setProviders(items)
      setDraft((current) => {
        if (!current) return items[0] ? spec.toDraft(items[0]) : null
        const server = items.find((item) => item.id === current.id)
        if (!isTouched) return server ? spec.toDraft(server) : items[0] ? spec.toDraft(items[0]) : null
        if (current.isNew && server) {
          const taken = new Set(items.map((item) => item.id))
          let index = 2
          while (taken.has(`${current.id}-${index}`)) index += 1
          return { ...current, id: `${current.id}-${index}` }
        }
        if (!server) return current
        return {
          ...current,
          hasApiKey: server.hasApiKey,
          apiKeyHint: server.apiKeyHint ?? '',
          available: server.available,
          unavailableReason: server.unavailableReason ?? '',
          ...spec.mergeServer?.(server, current),
        }
      })
    },
    [spec],
  )

  /** Opens a saved provider; re-selecting the open one keeps its unsaved edits. */
  function select(view: V, keepEditsOfSameProvider: boolean) {
    resetTransient()
    if (keepEditsOfSameProvider && draft?.id === view.id) return
    touched.current = false
    setDraft(spec.toDraft(view))
  }

  function addFromPreset(preset: P) {
    resetTransient()
    touched.current = true
    setDraft(spec.draftFromPreset(preset, providers))
  }

  /** Drops an unsaved "new provider" draft back to the first saved provider. */
  function discardNew() {
    if (!draft?.isNew) return
    touched.current = false
    setDraft(firstDraft(providers))
  }

  function patch(changes: Partial<D>) {
    touched.current = true
    setNotes((current) => ({ ...current, saved: '' }))
    setDraft((current) => (current ? { ...current, ...changes } : current))
  }

  function probeBody(current: D) {
    return {
      name: current.name.trim() || current.id,
      protocol: current.protocol,
      preset: current.preset,
      base_url: current.base_url.trim(),
      default_model: current.default_model.trim(),
      ...(current.apiKey.trim() ? { api_key: current.apiKey.trim() } : {}),
      ...(spec.probeClearsKey && current.clearApiKey ? { clear_api_key: true } : {}),
    }
  }

  function providerUrl(current: D, suffix = '') {
    return `${spec.endpoint}/${encodeURIComponent(current.id)}${suffix}`
  }

  async function run(action: ProviderAction, task: () => Promise<void>) {
    setPending(action)
    setError('')
    try {
      await task()
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      setPending(null)
    }
  }

  async function discoverModels() {
    if (!draft) return
    const target = draft
    setNotes((current) => ({ ...current, discover: '' }))
    await run('discover', async () => {
      const result = await request<{ items: string[] }>(providerUrl(target, '/models'), {
        method: 'POST',
        body: JSON.stringify(probeBody(target)),
      })
      const items = result.items ?? []
      touched.current = true
      setDraft((current) =>
        current && current.id === target.id
          ? { ...current, models: items, default_model: current.default_model.trim() || items[0] || '' }
          : current,
      )
      setNotes((current) => ({
        ...current,
        discover: items.length > 0 ? tx('settings.llm.discoveredCount', { count: items.length }) : tx('settings.llm.noModelsFound'),
      }))
    })
  }

  async function testConnection() {
    if (!draft) return
    const target = draft
    setNotes((current) => ({ ...current, test: '' }))
    await run('test', async () => {
      const result = await request<ProbeResponse>(providerUrl(target, '/test'), {
        method: 'POST',
        body: JSON.stringify(probeBody(target)),
      })
      if (result.ok) {
        setNotes((current) => ({ ...current, test: spec.describeProbe(tx, result, target) }))
      } else {
        setError(result.message || tx('settings.llm.connectionFailed'))
      }
    })
  }

  async function save() {
    if (!draft) return
    const target = draft
    setNotes((current) => ({ ...current, saved: '' }))
    await run('save', async () => {
      const saved = await request<V>(providerUrl(target), {
        method: 'PUT',
        body: JSON.stringify({
          name: target.name.trim() || target.id,
          protocol: target.protocol,
          preset: target.preset,
          base_url: target.base_url.trim(),
          default_model: target.default_model.trim(),
          models: spec.saveModels(target),
          enabled: target.enabled,
          ...(target.apiKey.trim() ? { api_key: target.apiKey.trim() } : {}),
          ...(target.clearApiKey ? { clear_api_key: true } : {}),
        }),
      })
      touched.current = false
      setProviders((current) => upsert(current, saved))
      setDraft(spec.toDraft(saved))
      setNotes((current) => ({ ...current, saved: tx('settings.saved') }))
    })
  }

  async function remove() {
    if (!draft) return
    const target = draft
    setError('')
    setNotes((current) => ({ ...current, saved: '' }))
    if (target.isNew) {
      touched.current = false
      setDraft(firstDraft(providers))
      return
    }
    await run('delete', async () => {
      await request(providerUrl(target), { method: 'DELETE' })
      const remaining = providers.filter((item) => item.id !== target.id)
      touched.current = false
      setProviders(remaining)
      setDraft(firstDraft(remaining))
    })
  }

  const busy = pending !== null
  return {
    providers,
    draft,
    dirty: draft ? spec.isDirty(draft, providers) : false,
    busy,
    pending,
    notes,
    showApiKey,
    canSave: Boolean(draft && !busy && draft.name.trim()),
    canDelete: Boolean(draft && (draft.isNew || spec.allowDeleteLast || providers.length > 1)),
    hydrate,
    select,
    addFromPreset,
    discardNew,
    patch,
    toggleApiKey: () => setShowApiKey((current) => !current),
    discoverModels,
    testConnection,
    save,
    remove,
  }
}

export type ProviderForm<V extends ProviderViewBase, D extends LlmDraft | ImageDraft, P extends { id: string }> = ReturnType<
  typeof useProviderForm<V, D, P>
>

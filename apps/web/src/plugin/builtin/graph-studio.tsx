import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { InlineAlert } from '@/components/inline-alert'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/select'
import { useI18n, useText } from '@/lib/i18n'
import { Loader2 } from '@/lib/icons'
import { describeModel } from '@/lib/model-descriptions'
import type { Text } from '@/locales'
import type { StudioDraftStore } from '@/runtime/studio-draft'
import { Link, text, type Bindings, type JsonObject, type NodeTypeDefinition, type WorkflowDocument, type WorkflowDocumentRecord } from '../sdk'
import { useObservableSource } from '../view-hooks'
import { WorkflowOptions, optionPillClassName } from './workflow-options'
import { WorkflowRun } from './workflow-run'
import { nodeDefinition, workflowTemplateTitle } from './workflow-utils'

export function workflowTitle(record: WorkflowDocumentRecord, tx: Text) {
  return record.origin === 'builtin' ? workflowTemplateTitle(record.document, tx) : record.document.title
}

export function applyQuickNodeOverride(
  baseDocument: WorkflowDocument,
  effectiveDocument: WorkflowDocument,
  types: NodeTypeDefinition[],
  currentDocOverrides: Record<string, JsonObject> | undefined,
  nodeId: string,
  config: JsonObject,
): Record<string, JsonObject> {
  const nextDocOverrides: Record<string, JsonObject> = { ...currentDocOverrides, [nodeId]: config }
  const sourceNode = effectiveDocument.nodes.find((item) => item.id === nodeId)
  if (!sourceNode) return nextDocOverrides
  for (const langKey of ['sourceLanguage', 'targetLanguage'] as const) {
    const nextVal = config[langKey]
    if (nextVal === undefined || nextVal === sourceNode.config[langKey]) continue
    for (const peer of baseDocument.nodes) {
      if (peer.id === nodeId) continue
      const peerDef = nodeDefinition(peer, types)
      if (peerDef?.ui?.quickFields?.includes(langKey)) continue
      const prop = peerDef?.configSchema.properties?.[langKey]
      if (!prop) continue
      const options = prop['x-options']
      if (!options || options.some((opt) => opt.value === nextVal)) {
        nextDocOverrides[peer.id] = {
          ...(nextDocOverrides[peer.id] ?? peer.config),
          [langKey]: nextVal,
        }
      }
    }
  }
  return nextDocOverrides
}

export function GraphStudio({ draftStore, request, navigate, useQuery, useSlot, useWorkflowDocuments, useWorkflowResources }: {
  draftStore: StudioDraftStore
} & Bindings<'request' | 'navigate' | 'useQuery' | 'useSlot' | 'useWorkflowDocuments' | 'useWorkflowResources'>) {
  const tx = useText(), { language } = useI18n()
  const documents = useWorkflowDocuments()
  const types = useQuery<{ items: NodeTypeDefinition[] }>('/api/node-types')
  const store = draftStore
  const { selectedGraph, draft, overrides, nodeOverrides } = useObservableSource(store)
  const setSelectedGraph = (value: string) => store.set('selectedGraph', value)
  const [locked, setLocked] = useState(false)
  const record = documents.data?.items.find((item) => item.id === selectedGraph) ?? documents.data?.items[0]
  if ((documents.error || types.error) && (!documents.data || !types.data)) return <div className="space-y-3"><InlineAlert>{documents.error || types.error}</InlineAlert><Button variant="outline" onClick={() => { documents.refresh(); types.refresh() }}>{tx('workflows.retry')}</Button></div>
  if (!documents.data || !types.data) return <p className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="size-4 animate-spin" />{tx('workflows.loading.workflows')}</p>
  if (!record) return <div className="space-y-3"><p className="text-sm text-muted-foreground">{tx('workflows.no.workflows.available')}</p><Link href="/workflows/new" className="text-sm text-link">{tx('workflows.create.workflow')}</Link></div>
  const changes = overrides[record.id]
  const nodeChanges = nodeOverrides[record.id]
  const allTypes = types.data.items
  const translationDefs = allTypes.filter((item) => item.provider.capability === 'translation' || item.type === 'youdub.translate')
  const availableTranslationDef =
    translationDefs.find((item) => item.provider.available && (item.provider.models?.length ?? 0) > 0) ??
    translationDefs.find((item) => item.provider.available)

  let autoBoundChanged = false
  const documentNodes = record.document.nodes.map((node) => {
    const cfgPatch = changes?.[node.id]
    const nPatch = nodeChanges?.[node.id]
    let nextProvider = nPatch?.provider ?? node.provider
    if (!nPatch?.provider && (node.type === 'youdub.translate' || nodeDefinition(node, allTypes)?.provider.capability === 'translation')) {
      const currentDef = translationDefs.find((item) => item.providerId === nextProvider.id)
      if ((!currentDef || !currentDef.provider.available) && availableTranslationDef && availableTranslationDef.providerId !== nextProvider.id) {
        const firstModel = availableTranslationDef.provider.models?.[0]
        const modelId = typeof firstModel === 'string' ? firstModel : firstModel?.id
        nextProvider = { id: availableTranslationDef.providerId, ...(modelId ? { model: modelId } : {}), device: 'remote' }
        autoBoundChanged = true
      }
    }
    const nextAutoContinue = nPatch?.autoContinue ?? node.autoContinue
    if (!cfgPatch && nextProvider === node.provider && nextAutoContinue === node.autoContinue) return node
    return {
      ...node,
      provider: nextProvider,
      autoContinue: nextAutoContinue,
      ...(cfgPatch ? { config: { ...node.config, ...cfgPatch } } : {}),
    }
  })
  const hasOverrides = Boolean(changes || (nodeChanges && Object.keys(nodeChanges).length > 0) || autoBoundChanged)
  const document = hasOverrides ? { ...record.document, nodes: documentNodes } : record.document

  const patchNodeOverride = (nodeId: string, patch: { provider?: { id: string; model?: string; device?: string }; autoContinue?: boolean }) => {
    store.set('nodeOverrides', (current) => ({
      ...current,
      [record.id]: {
        ...current[record.id],
        [nodeId]: { ...current[record.id]?.[nodeId], ...patch },
      },
    }))
  }

  // Quick ASR provider/model selector (Whisper + Qwen3-ASR)
  const recognizeNode = document.nodes.find((node) => node.type === 'youdub.transcribe' || node.type === 'youdub.recognize')
  const asrDefs = recognizeNode
    ? allTypes.filter((def) => def.type === recognizeNode.type && def.version === recognizeNode.typeVersion && (!def.provider.legacy || def.providerId === recognizeNode.provider.id))
    : []
  const asrModelChoices = asrDefs.flatMap((def) => {
    const models = def.provider.models ?? []
    return models.map((item) => {
      const modelId = typeof item === 'string' ? item : item.id
      const name = typeof item === 'string' ? item : (item.name || item.id)
      const ready = typeof item === 'string' ? true : item.available !== false
      const prefix = asrDefs.length > 1 && def.providerId === 'whisper' ? 'Whisper · ' : ''
      return {
        key: `${def.providerId}::${modelId}`,
        providerId: def.providerId,
        modelId,
        label: `${prefix}${name}`,
        shortLabel: def.providerId === 'qwen_asr' ? modelId.replace(/-hf$/, '') : modelId,
        description: describeModel(modelId, tx),
        ready,
      }
    })
  })
  const selectedAsrChoice = recognizeNode
    ? asrModelChoices.find((c) => c.providerId === recognizeNode.provider.id && c.modelId === (recognizeNode.provider.model || c.modelId))
      ?? asrModelChoices.find((c) => c.providerId === recognizeNode.provider.id)
    : undefined
  const whisperPill = recognizeNode && asrModelChoices.length > 1 ? (
    <Select
      value={selectedAsrChoice?.key ?? ''}
      onValueChange={(value) => {
        if (typeof value !== 'string' || locked) return
        const chosen = asrModelChoices.find((item) => item.key === value)
        if (!chosen) return
        patchNodeOverride(recognizeNode.id, {
          provider: {
            ...recognizeNode.provider,
            id: chosen.providerId,
            model: chosen.modelId,
            device: recognizeNode.provider.id === chosen.providerId ? (recognizeNode.provider.device ?? 'auto') : 'auto',
          },
        })
      }}
    >
      <SelectTrigger aria-label={tx('studio.quick.asrModel')} title={selectedAsrChoice?.description} disabled={locked} className={optionPillClassName}>
        <span className="text-subtle-foreground">{tx('studio.quick.asrModel')}</span>
        <span className="min-w-0 truncate font-medium">
          {selectedAsrChoice?.shortLabel || recognizeNode.provider.model || 'large-v3-turbo'}
        </span>
      </SelectTrigger>
      <SelectContent>
        {asrModelChoices.map((choice) => (
          <SelectItem key={choice.key} value={choice.key} title={choice.description}>
            {choice.label}{choice.ready ? ` · ${tx('resource.status.ready')}` : ''}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  ) : null

  // Quick Translation Provider/Model selector
  const translateNode = document.nodes.find((node) => node.type === 'youdub.translate')
  const translationModelChoices = translationDefs.flatMap((def) => {
    const models = def.provider.models ?? []
    const label = text(def.provider.label, language) || def.providerId
    if (!models.length) {
      return [{ key: `${def.providerId}::`, providerId: def.providerId, modelId: undefined as string | undefined, label, available: Boolean(def.provider.available) }]
    }
    return models.map((item) => {
      const modelId = typeof item === 'string' ? item : item.id
      return {
        key: `${def.providerId}::${modelId}`,
        providerId: def.providerId,
        modelId,
        label: `${label} · ${modelId}`,
        available: Boolean(def.provider.available),
      }
    })
  })
  const selectedTranslateChoice = translateNode
    ? translationModelChoices.find((c) => c.providerId === translateNode.provider.id && (!c.modelId || c.modelId === (translateNode.provider.model || c.modelId)))
      ?? translationModelChoices.find((c) => c.providerId === translateNode.provider.id)
    : undefined
  const translatePill = translateNode && translationDefs.length > 0 ? (
    <Select
      value={selectedTranslateChoice?.key ?? ''}
      onValueChange={(value) => {
        if (typeof value !== 'string' || locked) return
        if (value === '__configure__') {
          navigate('/settings/models')
          return
        }
        const chosen = translationModelChoices.find((item) => item.key === value)
        if (!chosen) return
        patchNodeOverride(translateNode.id, {
          provider: {
            id: chosen.providerId,
            ...(chosen.modelId ? { model: chosen.modelId } : {}),
            device: 'remote',
          },
        })
      }}
    >
      <SelectTrigger aria-label={tx('studio.quick.translationModel')} disabled={locked} className={optionPillClassName}>
        <span className="text-subtle-foreground">{tx('studio.quick.translationModel')}</span>
        <span className="min-w-0 truncate font-medium">
          {selectedTranslateChoice
            ? selectedTranslateChoice.label
            : translateNode.provider.model || translateNode.provider.id}
        </span>
      </SelectTrigger>
      <SelectContent>
        {translationModelChoices.map((choice) => (
          <SelectItem key={choice.key} value={choice.key}>
            {choice.label}{!choice.available ? ` · ${tx('settings.llm.unconfigured')}` : ''}
          </SelectItem>
        ))}
        <SelectItem value="__configure__">{tx('studio.quick.configureModels')}</SelectItem>
      </SelectContent>
    </Select>
  ) : null

  // Quick Review-Mode toggle
  const reviewableNodes = document.nodes.filter((node) => Boolean(nodeDefinition(node, allTypes)?.corrections))
  const isManualReview = reviewableNodes.some((node) => !node.autoContinue)
  const reviewModePill = reviewableNodes.length > 0 ? (
    <Select
      value={isManualReview ? 'manual' : 'auto'}
      onValueChange={(value) => {
        if ((value !== 'manual' && value !== 'auto') || locked) return
        const autoContinue = value === 'auto'
        store.set('nodeOverrides', (current) => {
          const prevDoc = { ...current[record.id] }
          for (const node of reviewableNodes) {
            prevDoc[node.id] = { ...prevDoc[node.id], autoContinue }
          }
          return { ...current, [record.id]: prevDoc }
        })
      }}
    >
      <SelectTrigger aria-label={tx('studio.quick.reviewMode')} disabled={locked} className={optionPillClassName}>
        <span className="text-subtle-foreground">{tx('studio.quick.reviewMode')}</span>
        <span className="min-w-0 truncate font-medium">
          {isManualReview ? tx('studio.quick.reviewManual') : tx('studio.quick.reviewAuto')}
        </span>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="manual">{tx('studio.quick.reviewManual')}</SelectItem>
        <SelectItem value="auto">{tx('studio.quick.reviewAuto')}</SelectItem>
      </SelectContent>
    </Select>
  ) : null

  const selector = <Select value={`graph:${record.id}`} onValueChange={(value) => { if (typeof value === 'string' && !locked && value.startsWith('graph:')) { setSelectedGraph(value.slice(6)) } }}>
    <SelectTrigger aria-label={tx('workflows.workflow')} disabled={locked} className={optionPillClassName}><span className="text-subtle-foreground">{tx('workflows.workflow')}</span><span className="min-w-0 truncate font-medium">{workflowTitle(record, tx)}</span></SelectTrigger>
    <SelectContent>{documents.data.items.map((item) => <SelectItem key={item.id} value={`graph:${item.id}`}>{workflowTitle(item, tx)}</SelectItem>)}</SelectContent>
  </Select>
  return <section className="space-y-4">
    {(documents.error || types.error) && <InlineAlert>{documents.error || types.error}</InlineAlert>}
    <WorkflowRun prominent submissionStore={store} draft={draft} onDraftChange={value => store.set('draft', value)} useWorkflowResources={useWorkflowResources} request={request} navigate={navigate} useSlot={useSlot} document={document} types={allTypes} revision={hasOverrides ? null : record.revision} onLockChange={setLocked} onStarted={() => { store.clearGraph(record.id); setLocked(false) }} afterInputs={<div className="flex flex-wrap items-center gap-2">{selector}{whisperPill}{translatePill}<WorkflowOptions document={document} types={allTypes} disabled={locked} useSlot={useSlot} onChange={(nodeId, config) => store.set('overrides', (current) => ({ ...current, [record.id]: applyQuickNodeOverride(record.document, document, allTypes, current[record.id], nodeId, config) }))} />{reviewModePill}</div>} />
  </section>
}

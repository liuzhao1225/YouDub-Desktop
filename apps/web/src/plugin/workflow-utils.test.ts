// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { translateMessage, type Text } from '@/locales'
import type { NodeTypeDefinition, WorkflowDocument } from './contracts'
import { canConnect, connect, endpointKey, parseWorkflow, removeNodes, serializeWorkflowEdits, workflowPortLabel, workflowTemplateTitle } from './builtin/workflow-utils'
import { applyQuickNodeOverride } from './builtin/graph-studio'

const type: NodeTypeDefinition = {
  type: 'audio.process', version: '1', providerId: 'test', operation: 'audio.process',
  label: 'Audio', category: 'audio', provider: { id: 'test', operations: [] },
  inputs: [{ id: 'audio', label: 'Audio', kind: 'artifact', acceptedSchemaIds: ['audio/wav/v1'], required: true }],
  outputs: [{ name: 'audio', kind: 'artifact', schemaId: 'audio/wav/v1', required: true }, { name: 'info', kind: 'json', schemaId: 'info/v1', required: true }],
  configSchema: {}, defaults: {},
}
function graph(): WorkflowDocument {
  return { format: 'youdub.workflow', formatVersion: 1, id: 'test', title: 'Test', inputs: [{ id: 'source', label: 'Audio', kind: 'artifact', schemaId: 'audio/wav/v1', required: true, acceptedMimeTypes: ['audio/*'], maxBytes: 100 }], nodes: ['a', 'b', 'c'].map((id) => ({ id, type: type.type, typeVersion: type.version, provider: { id: 'test' }, config: {}, autoContinue: true })), edges: [{ id: 'ab', source: { nodeId: 'a', portId: 'audio' }, target: { nodeId: 'b', portId: 'audio' } }, { id: 'bc', source: { nodeId: 'b', portId: 'audio' }, target: { nodeId: 'c', portId: 'audio' } }], outputs: [{ id: 'result', label: 'Audio', kind: 'artifact', schemaId: 'audio/wav/v1', required: true, source: { nodeId: 'c', portId: 'audio' } }], presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } } }
}
it.each([
  ['zh', '音频字幕', '音频配音', '音频', '配音音频', '原文字幕', '译文字幕'],
  ['en', 'Audio subtitles', 'Audio dubbing', 'Audio', 'Dubbed audio', 'Original subtitles', 'Translated subtitles'],
  ['ja', '音声字幕', '音声吹き替え', '音声', '吹き替え音声', '原文字幕', '翻訳字幕'],
])('localizes both audio templates and their ports in %s', (language, subtitles, dubbing, audio, dubbed, original, translated) => {
  const tx: Text = key => translateMessage(language, key)
  const subtitleDocument = { ...graph(), id: 'youdub.audio-subtitles', title: '音频字幕' }
  const dubbingDocument = { ...graph(), id: 'youdub.audio-dubbing', title: '音频配音' }
  const input = { id: 'audio', label: '音频' }
  expect(workflowTemplateTitle(subtitleDocument, tx)).toBe(subtitles)
  expect(workflowPortLabel(subtitleDocument, input, tx)).toBe(audio)
  expect(workflowPortLabel(subtitleDocument, { id: 'source-subtitles', label: '原文字幕' }, tx)).toBe(original)
  expect(workflowPortLabel(subtitleDocument, { id: 'translated-subtitles', label: '译文字幕' }, tx)).toBe(translated)
  expect(workflowTemplateTitle(dubbingDocument, tx)).toBe(dubbing)
  expect(workflowPortLabel(dubbingDocument, input, tx)).toBe(audio)
  expect(workflowPortLabel(dubbingDocument, { id: 'audio', label: '配音音频' }, tx)).toBe(dubbed)
})

describe('workflow connections', () => {
  it('rejects cycles, self-links and incompatible JSON ports before changing the graph', () => {
    const document = graph()
    expect(canConnect(document, [type], { nodeId: 'c', portId: 'audio' }, { nodeId: 'a', portId: 'audio' })).toBe(false)
    expect(canConnect(document, [type], { nodeId: 'a', portId: 'audio' }, { nodeId: 'a', portId: 'audio' })).toBe(false)
    expect(canConnect(document, [type], { nodeId: 'a', portId: 'info' }, { nodeId: 'b', portId: 'audio' })).toBe(false)
    expect(canConnect(document, [type], { nodeId: '$inputs', portId: 'source' }, { nodeId: 'a', portId: 'audio' })).toBe(true)
  })
  it('replaces only the selected input while preserving output fan-out', () => {
    const document = graph(), source = { nodeId: 'a', portId: 'audio' }, target = { nodeId: 'c', portId: 'audio' }
    expect(canConnect(document, [type], source, target)).toBe(true)
    const next = connect(document, source, target)
    expect(next.edges.filter((edge) => endpointKey(edge.source) === endpointKey(source))).toHaveLength(2)
    expect(next.edges.filter((edge) => endpointKey(edge.target) === endpointKey(target))).toHaveLength(1)
    expect(document.edges[1].source.nodeId).toBe('b')
  })
  it('updates a final output without adding an execution edge', () => {
    const next = connect(graph(), { nodeId: 'b', portId: 'audio' }, { nodeId: '$outputs', portId: 'result' })
    expect(next.edges).toHaveLength(2)
    expect(next.outputs[0].source.nodeId).toBe('b')
  })
  it('removes references to a deleted node while preserving unrelated branches', () => {
    const next = removeNodes(graph(), ['c'])
    expect(next.nodes.map((node) => node.id)).toEqual(['a', 'b'])
    expect(next.edges.map((edge) => edge.id)).toEqual(['ab'])
    expect(next.outputs).toEqual([])
  })
  it('rejects ComfyUI documents and future incompatible format versions', () => {
    expect(() => parseWorkflow('{"nodes":[],"links":[]}')).toThrow('Unsupported')
    expect(() => parseWorkflow(JSON.stringify({ ...graph(), formatVersion: 2 }))).toThrow('Unsupported')
    expect(parseWorkflow(JSON.stringify(graph()))).toEqual(graph())
  })
})

describe('workflow unsaved changes', () => {
  it('ignores canvas navigation and retains the viewport for saving and node-page drafts', () => {
    const document = graph(), saved = serializeWorkflowEdits(document)
    document.presentation.viewport = { x: 154.5, y: -89, zoom: 0.45 }
    const draft = parseWorkflow(JSON.stringify(document))
    expect(serializeWorkflowEdits(draft)).toBe(saved)
    expect(draft.presentation.viewport).toEqual({ x: 154.5, y: -89, zoom: 0.45 })
  })

  const edits: [string, (document: WorkflowDocument) => void][] = [
    ['name', (document) => { document.title = 'Renamed' }],
    ['parameters', (document) => { document.nodes[0].config.language = 'ja' }],
    ['provider', (document) => { document.nodes[0].provider.id = 'other' }],
    ['review checkpoint', (document) => { document.nodes[0].autoContinue = false }],
    ['nodes', (document) => { document.nodes.pop() }],
    ['connections', (document) => { document.edges.pop() }],
    ['inputs', (document) => { document.inputs[0].required = false }],
    ['outputs', (document) => { document.outputs[0].source.nodeId = 'a' }],
    ['node layout', (document) => { document.presentation.positions.a = { x: 100, y: 200 } }],
  ]
  it.each(edits)('detects %s edits even after viewing the canvas', (_, edit) => {
    const document = graph(), saved = serializeWorkflowEdits(document)
    document.presentation.viewport = { x: 120, y: 90, zoom: 0.5 }
    edit(document)
    expect(serializeWorkflowEdits(document)).not.toBe(saved)
  })

  it('clears unsaved state when an edit is reverted after zooming', () => {
    const document = graph(), saved = serializeWorkflowEdits(document)
    document.title = 'Edited'
    document.presentation.viewport.zoom = 0.5
    expect(serializeWorkflowEdits(document)).not.toBe(saved)
    document.title = 'Test'
    expect(serializeWorkflowEdits(document)).toBe(saved)
  })
})

const option = (value: string) => ({ value, label: value })
const languageOptions = {
  sourceLanguage: ['auto', 'en', 'ja'].map(option),
  targetLanguage: ['zh', 'en', 'ja'].map(option),
}
function languageType(name: string, keys: Array<keyof typeof languageOptions>): NodeTypeDefinition {
  return {
    type: `youdub.${name}`, version: '1.0.0', providerId: name, operation: `${name}/v1`, label: name, category: name,
    provider: { id: name, operations: [] }, inputs: [], outputs: [], defaults: {},
    configSchema: { type: 'object', properties: Object.fromEntries(keys.map(key => [key, { type: 'string', 'x-options': languageOptions[key] }])) },
  }
}
function languageNode(id: string, config: Record<string, string>) {
  return { id, type: `youdub.${id}`, typeVersion: '1.0.0', provider: { id }, config, autoContinue: true }
}

it('propagates quick sourceLanguage and targetLanguage overrides across every node that declares the option', () => {
  const types = [languageType('recognize', ['sourceLanguage']), languageType('translate', ['sourceLanguage', 'targetLanguage']), languageType('synthesize', ['targetLanguage']), languageType('export', ['sourceLanguage', 'targetLanguage'])]
  const doc: WorkflowDocument = {
    format: 'youdub.workflow', formatVersion: 1, id: 'youdub.subtitles-dubbing', title: '字幕＋配音', inputs: [], edges: [], outputs: [],
    nodes: [
      languageNode('recognize', { sourceLanguage: 'auto' }), languageNode('translate', { sourceLanguage: 'auto', targetLanguage: 'zh' }),
      languageNode('synthesize', { targetLanguage: 'zh' }), languageNode('export', { sourceLanguage: 'auto', targetLanguage: 'zh' }),
    ],
    presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  }
  const afterTarget = applyQuickNodeOverride(doc, doc, types, undefined, 'translate', { sourceLanguage: 'auto', targetLanguage: 'ja' })
  expect(afterTarget).toMatchObject({ translate: { targetLanguage: 'ja' }, synthesize: { targetLanguage: 'ja' }, export: { targetLanguage: 'ja' } })
  expect(afterTarget.recognize).toBeUndefined()

  const afterSource = applyQuickNodeOverride(doc, doc, types, afterTarget, 'recognize', { sourceLanguage: 'en' })
  expect(afterSource).toMatchObject({
    recognize: { sourceLanguage: 'en' }, translate: { sourceLanguage: 'en', targetLanguage: 'ja' }, export: { sourceLanguage: 'en', targetLanguage: 'ja' },
  })
})

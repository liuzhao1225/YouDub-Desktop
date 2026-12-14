// @vitest-environment node
import { describe, expect, it } from 'vitest'
import type { NodeTypeDefinition, WorkflowDocument } from './contracts'
import { schemaPortType, portType, portColor } from './builtin/workflow-port-colors'
import { OUTPUTS_ID, recommendNodes } from './builtin/workflow-utils'

describe('port colors', () => {
  it.each([
    ['video/mp4/v1', 'video'],
    ['audio/wav/v1', 'audio'],
    ['audio/file/v1', 'audio'],
    ['youdub.speechAudio/v1', 'audio'],
    ['youdub.speech-audio/v1', 'audio'],
    ['youdub.speakerReferences/v1', 'references'],
    ['youdub.references/v1', 'references'],
    ['youdub.transcript/v1', 'transcript'],
    ['youdub.translation/v1', 'translation'],
    ['application/x-subrip/v1', 'subtitles'],
    ['youdub.alignedSubtitles/v1', 'subtitles'],
    ['image/jpeg/v1', 'image'],
    ['image/png/v1', 'image'],
    ['image/file/v1', 'image'],
    ['youdub.mediaInfo/v1', 'mediaInfo'],
    ['youdub.media-info/v1', 'mediaInfo'],
    ['file/v1', 'file'],
    ['vendor.unknown/v1', 'file'],
  ] as const)('classifies %s as %s', (schemaId, expected) => {
    expect(schemaPortType(schemaId)).toBe(expected)
  })

  it('treats structured JSON without a content category as metadata', () => {
    expect(schemaPortType('youdub.dubbedTimeline/v1', 'json')).toBe('mediaInfo')
    expect(schemaPortType('youdub.coverMeta/v1', 'json')).toBe('mediaInfo')
    expect(schemaPortType('youdub.transcript/v1', 'json')).toBe('transcript')
    expect(schemaPortType('youdub.dubbedTimeline/v1', 'artifact')).toBe('file')
  })

  it('colors inputs by the single specific category they accept', () => {
    expect(portType({ kind: 'artifact', acceptedSchemaIds: ['file/v1', 'video/mp4/v1'] })).toBe('video')
    expect(portType({ kind: 'artifact', acceptedSchemaIds: ['application/x-subrip/v1', 'file/v1'] })).toBe('subtitles')
    expect(portType({ kind: 'artifact', acceptedSchemaIds: ['file/v1', 'video/mp4/v1', 'audio/file/v1', 'audio/wav/v1'] })).toBe('file')
    expect(portType({ kind: 'artifact', acceptedSchemaIds: [] })).toBe('file')
  })

  it('uses accepted MIME types for generic workflow file inputs', () => {
    expect(portType({ kind: 'artifact', schemaId: 'file/v1', acceptedMimeTypes: ['video/*'] })).toBe('video')
    expect(portType({ kind: 'artifact', schemaId: 'file/v1', acceptedMimeTypes: ['audio/*', 'audio/wav'] })).toBe('audio')
    expect(portType({ kind: 'artifact', schemaId: 'file/v1', acceptedMimeTypes: ['video/*', 'audio/*'] })).toBe('file')
    expect(portType({ kind: 'artifact', schemaId: 'audio/wav/v1', acceptedMimeTypes: ['video/*'] })).toBe('audio')
  })

  it('resolves each category to a theme variable', () => {
    expect(portColor('mediaInfo')).toBe('var(--workflow-port-mediaInfo)')
  })
})

function node(type: string, providerId: string, inputs: NodeTypeDefinition['inputs'], outputs: NodeTypeDefinition['outputs'], legacy = false): NodeTypeDefinition {
  return { type, version: '1', providerId, operation: type, label: type, category: 'test', provider: { id: providerId, operations: [], legacy }, inputs, outputs, configSchema: {}, defaults: {} }
}
const transcribe = node('speech.transcribe', 'whisper', [{ id: 'audio', label: 'Audio', kind: 'artifact', acceptedSchemaIds: ['audio/wav/v1'], required: true }], [{ name: 'transcript', kind: 'json', schemaId: 'youdub.transcript/v1', required: true }])
const translateA = node('text.translate', 'openai', [{ id: 'transcript', label: 'Transcript', kind: 'json', acceptedSchemaIds: ['youdub.transcript/v1'], required: true }], [{ name: 'translation', kind: 'json', schemaId: 'youdub.translation/v1', required: true }])
const translateB = { ...translateA, providerId: 'deepseek', provider: { id: 'deepseek', operations: [] } }
const translateLegacy = { ...translateA, providerId: 'legacy', provider: { id: 'legacy', operations: [], legacy: true } }
const subtitles = node('subtitles.align', 'align', [
  { id: 'transcript', label: 'Transcript', kind: 'json', acceptedSchemaIds: ['youdub.transcript/v1'], required: true },
  { id: 'translation', label: 'Translation', kind: 'json', acceptedSchemaIds: ['youdub.translation/v1'], required: false },
], [{ name: 'subtitles', kind: 'artifact', schemaId: 'application/x-subrip/v1', required: true }])
const separate = node('audio.separate', 'demucs', [{ id: 'video', label: 'Video', kind: 'artifact', acceptedSchemaIds: ['file/v1', 'video/mp4/v1'], required: true }], [{ name: 'vocals', kind: 'artifact', schemaId: 'audio/wav/v1', required: true }])
const types = [transcribe, translateA, translateB, translateLegacy, subtitles, separate]
function graph(): WorkflowDocument {
  return {
    format: 'youdub.workflow', formatVersion: 1, id: 'g', title: 'G',
    inputs: [{ id: 'video', label: 'Video', kind: 'artifact', schemaId: 'file/v1', required: true, acceptedMimeTypes: ['video/*'] }],
    outputs: [{ id: 'srt', label: 'Subtitles', kind: 'artifact', schemaId: 'application/x-subrip/v1', required: true, source: { nodeId: 'missing', portId: 'subtitles' } }],
    nodes: [{ id: 't', type: transcribe.type, typeVersion: '1', provider: { id: 'whisper' }, config: {}, autoContinue: true }],
    edges: [], presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  }
}
const summary = (items: ReturnType<typeof recommendNodes>) => items.map(({ definition, portId }) => `${definition.providerId}:${definition.type}.${portId}`)

describe('recommended nodes', () => {
  it('offers non-legacy nodes with a compatible input when dragging from an output', () => {
    expect(summary(recommendNodes(graph(), types, { nodeId: 't', portId: 'transcript', handleType: 'source' }))).toEqual([
      'openai:text.translate.transcript', 'deepseek:text.translate.transcript', 'align:subtitles.align.transcript',
    ])
  })

  it('offers nodes with a compatible output when dragging from an input', () => {
    expect(summary(recommendNodes(graph(), types, { nodeId: 't', portId: 'audio', handleType: 'target' }))).toEqual(['demucs:audio.separate.vocals'])
    expect(summary(recommendNodes(graph(), types, { nodeId: OUTPUTS_ID, portId: 'srt', handleType: 'target' }))).toEqual(['align:subtitles.align.subtitles'])
  })

  it('follows workflow input compatibility for the virtual input node', () => {
    expect(summary(recommendNodes(graph(), types, { nodeId: '$inputs', portId: 'video', handleType: 'source' }))).toEqual(['demucs:audio.separate.video'])
  })

  it('returns nothing for an unknown port and leaves the document unchanged', () => {
    const document = graph(), before = structuredClone(document)
    expect(recommendNodes(document, types, { nodeId: 't', portId: 'missing', handleType: 'source' })).toEqual([])
    expect(recommendNodes(document, types, { nodeId: 't', portId: 'transcript', handleType: 'source' })).toHaveLength(3)
    expect(document).toEqual(before)
  })
})

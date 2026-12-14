import type { MessageKey } from '@/locales'

/** Semantic data categories shown by port and edge colors. The color is a
 * secondary cue: every port keeps its text label. */
export const PORT_TYPES = ['video', 'audio', 'references', 'transcript', 'translation', 'subtitles', 'image', 'mediaInfo', 'file'] as const
export type PortType = typeof PORT_TYPES[number]
export type PortTypeSource = { kind?: 'artifact' | 'json'; schemaId?: string; acceptedSchemaIds?: string[]; acceptedMimeTypes?: string[] }

export const portTypeLabels: Record<PortType, MessageKey> = {
  video: 'workflow.port.type.video',
  audio: 'workflow.port.type.audio',
  references: 'workflow.port.type.references',
  transcript: 'workflow.port.type.transcript',
  translation: 'workflow.port.type.translation',
  subtitles: 'workflow.port.type.subtitles',
  image: 'workflow.port.type.image',
  mediaInfo: 'workflow.port.type.mediaInfo',
  file: 'workflow.port.type.file',
}

// Ordered: the first matching rule names the category. Separators are removed
// so `speech-audio`, `speech_audio` and `speechAudio` read the same.
const rules: [PortType, (family: string, name: string) => boolean][] = [
  ['video', (family) => family === 'video'],
  ['image', (family) => family === 'image'],
  ['subtitles', (family, name) => name.includes('subtitle') || name.includes('subrip')],
  ['references', (_, name) => name.includes('reference')],
  ['audio', (family, name) => family === 'audio' || name.includes('audio')],
  ['transcript', (_, name) => name.includes('transcript')],
  ['translation', (_, name) => name.includes('translation')],
  ['mediaInfo', (_, name) => name.includes('mediainfo')],
]

/** Classifies a single schema id (or MIME pattern such as `video/*`). */
export function schemaPortType(schemaId: string, kind?: 'artifact' | 'json'): PortType {
  const normalized = schemaId.toLowerCase()
  const family = normalized.split('/')[0]
  const name = normalized.replace(/[^a-z0-9/]/g, '')
  // Structured JSON payloads without a content category are metadata.
  return rules.find(([, test]) => test(family, name))?.[0] ?? (kind === 'json' ? 'mediaInfo' : 'file')
}

function common(types: PortType[]): PortType {
  const specific = [...new Set(types.filter((type) => type !== 'file'))]
  return specific.length === 1 ? specific[0] : 'file'
}

/** An input accepting several schemas has a color only when they share one
 * category beyond generic files. Generic file schemas fall back to the
 * MIME types the workflow input accepts. */
export function portType(port: PortTypeSource): PortType {
  const schemaIds = port.schemaId ? [port.schemaId] : port.acceptedSchemaIds ?? []
  const type = common(schemaIds.map((schemaId) => schemaPortType(schemaId, port.kind)))
  return type === 'file' && port.acceptedMimeTypes?.length ? common(port.acceptedMimeTypes.map((mime) => schemaPortType(mime))) : type
}

export function portColor(type: PortType) { return `var(--workflow-port-${type})` }

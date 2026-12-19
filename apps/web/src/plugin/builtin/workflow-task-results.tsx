import { useRef, useState } from 'react'
import { Disclosure } from '@/components/ui/disclosure'
import { Surface } from '@/components/ui/surface'
import { Tag } from '@/components/ui/tag'
import { buttonVariants } from '@/components/ui/button'
import { assetUrl } from '@/lib/asset-url'
import { useText } from '@/lib/i18n'
import { Download, ImageIcon } from '@/lib/icons'
import { useReleaseMediaOnUnmount } from '@/lib/media'
import { cn } from '@/lib/utils'
import type { JsonObject } from '../sdk'
import type { Translation } from './workflow-task-editors'

export type SpeechAudio = {
  segments: { id: string; audio: { id: string; schemaId: string }; sampleRate: number; channels: number; sampleCount: number }[]
}
type ArtifactRef = { id: string; schemaId: string }

export function artifactRef(value: unknown): ArtifactRef | undefined {
  if (!value || typeof value !== 'object') return undefined
  const { id, schemaId } = value as Partial<ArtifactRef>
  return typeof id === 'string' && typeof schemaId === 'string' ? { id, schemaId } : undefined
}

function Media({ url, video, label }: { url: string; video: boolean; label?: string }) {
  const audioRef = useRef<HTMLAudioElement>(null), videoRef = useRef<HTMLVideoElement>(null)
  useReleaseMediaOnUnmount(audioRef, url)
  useReleaseMediaOnUnmount(videoRef, url)
  return video
    ? <video ref={videoRef} aria-label={label} src={url} controls preload="metadata" className="max-h-96 w-full rounded-xl bg-black" />
    : <audio ref={audioRef} aria-label={label} src={url} controls preload="metadata" className="h-10 w-full min-w-0" />
}

function ArtifactImage({ url, label, className }: { url: string; label: string; className?: string }) {
  const tx = useText()
  const [failed, setFailed] = useState(false)
  return <div className={cn('flex aspect-video w-full items-center justify-center overflow-hidden rounded-xl bg-black ring-1 ring-border ring-inset', className)}>
    {failed
      ? <p role="status" className="flex items-center gap-2 px-4 text-center text-xs text-white/70"><ImageIcon className="size-4 shrink-0" />{tx('workflow.task.image.unavailable')}</p>
      : <img src={url} alt={label} loading="lazy" onError={() => setFailed(true)} className="size-full object-contain" />}
  </div>
}

function CoverFigure({ taskId, artifact, title, tone }: { taskId: string; artifact: ArtifactRef; title: string; tone?: 'success' }) {
  const tx = useText()
  const url = assetUrl(`/api/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifact.id)}`)
  return <figure className="m-0 min-w-0 space-y-2">
    <figcaption className="flex items-center justify-between gap-2">
      <span className="flex items-center gap-2 text-sm font-medium">{title}{tone && <Tag tone={tone}>{tx('workflow.task.cover.new')}</Tag>}</span>
      <a href={url} target="_blank" rel="noreferrer" className={buttonVariants({ variant: 'link', size: 'sm', className: 'shrink-0' })}><Download className="size-4" />{tx('workflow.task.open.image')}</a>
    </figcaption>
    <ArtifactImage url={url} label={title} />
  </figure>
}

function RawResult({ value }: { value: unknown }) {
  const tx = useText()
  return <Disclosure contained={true} title={tx('workflow.task.raw.data')}><pre className="mt-3 max-h-[32rem] overflow-auto whitespace-pre-wrap break-words rounded-lg bg-muted/40 p-3 text-xs leading-relaxed">{JSON.stringify(value, null, 2)}</pre></Disclosure>
}

export function SpeechResult({ taskId, value, translation, historical, raw }: { taskId: string; value: SpeechAudio; translation?: Translation; historical: boolean; raw: JsonObject }) {
  const tx = useText()
  return <div className="space-y-3">
    {historical && <p className="text-sm text-muted-foreground">{tx('workflow.task.this.historical.version.has.no.saved.text')}</p>}
    <Surface as="ol" className="divide-y divide-border overflow-hidden">{value.segments.map((segment, index) => {
      // The worker preserves the translation segment ID; array order is not an association.
      const matches = historical ? [] : translation?.segments.filter((item) => item.segment_id === segment.id) ?? []
      const sentence = matches.length === 1 ? matches[0].text : undefined
      const url = assetUrl(`/api/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(segment.audio.id)}`)
      const label = `${tx('workflow.task.speech')} ${index + 1}`
      return <li key={`${segment.id}-${index}`} aria-label={label} className="grid grid-cols-[2ch_minmax(0,1fr)] items-center gap-3 p-3 @min-[640px]/page:grid-cols-[2ch_minmax(0,1fr)_minmax(16rem,1fr)]">
        <span className="text-right text-xs tabular-nums text-muted-foreground" title={segment.id}>{index + 1}</span>
        <div className="min-w-0">{sentence ? <p className="whitespace-pre-wrap break-words text-sm leading-5">{sentence}</p> : !historical && <p className="text-sm text-muted-foreground">{tx('workflow.task.no.unique.matching.translation')}</p>}</div>
        <div className="col-start-2 flex min-w-0 items-center gap-2 @min-[640px]/page:col-start-auto"><div className="min-w-0 flex-1"><Media url={url} video={false} label={label} /></div><a href={url} download aria-label={`${tx('workflow.task.download.audio')} ${index + 1}`} title={tx('workflow.task.download.audio')} className={buttonVariants({ variant: 'link', size: 'icon', className: 'shrink-0' })}><Download className="size-4" /></a></div>
      </li>
    })}</Surface>
    <RawResult value={raw} />
  </div>
}

export function CoverResult({ taskId, source, cover, meta, raw }: { taskId: string; source: unknown; cover: unknown; meta: unknown; raw: JsonObject }) {
  const tx = useText()
  const output = artifactRef(cover)!
  const input = artifactRef(source)
  const info = (meta && typeof meta === 'object' ? meta : {}) as { model?: string; profile?: string; targetLanguage?: string; coverTitle?: string; aspectRatio?: string; width?: number; height?: number; prompt?: string; sourceCover?: unknown }
  const sourceImage = artifactRef(info.sourceCover) ?? (input?.schemaId.startsWith('image/') ? input : undefined)
  const languages: Record<string, string> = { en: tx('workflow.task.english'), zh: tx('workflow.task.chinese'), ja: tx('workflow.task.japanese') }
  const ratios: Record<string, string> = { '16:9': tx('workflow.task.cover.ratio.wide'), '4:3_padded': tx('workflow.task.cover.ratio.padded'), original: tx('workflow.task.cover.ratio.original') }
  const profiles: Record<string, string> = {
    'seededit-3.0': tx('settings.image.profile.seededit3'),
    'seedream-4.x': tx('settings.image.profile.seedream4'),
    'seedream-5.5': tx('settings.image.profile.seedream55'),
    'openai-images': tx('settings.image.profile.openai'),
    'gemini-image': tx('settings.image.profile.gemini'),
    'openrouter-images': tx('settings.image.profile.openrouter'),
  }
  const facts = [
    [tx('workflow.task.model'), info.model],
    [tx('workflow.task.cover.profile'), info.profile ? profiles[info.profile] || info.profile : undefined],
    [tx('workflow.task.cover.resolution'), info.width && info.height ? `${info.width} × ${info.height}` : undefined],
    [tx('workflow.task.aspect.ratio'), info.aspectRatio ? ratios[info.aspectRatio] || info.aspectRatio : undefined],
    [tx('workflow.task.target.language'), info.targetLanguage ? languages[info.targetLanguage] || info.targetLanguage : undefined],
    [tx('workflow.task.cover.title'), info.coverTitle],
  ].filter((fact): fact is [string, string] => Boolean(fact[1]))
  return <div className="space-y-4">
    <div className={cn('grid gap-4', sourceImage && '@min-[640px]/page:grid-cols-2')}>
      {sourceImage && <CoverFigure taskId={taskId} artifact={sourceImage} title={tx('workflow.task.cover.original')} />}
      <CoverFigure taskId={taskId} artifact={output} title={tx('workflow.task.cover.translated')} tone={sourceImage ? 'success' : undefined} />
    </div>
    {input && !sourceImage && <p className="text-xs text-muted-foreground">{tx('workflow.task.cover.source.video')}</p>}
    {facts.length > 0 && <Surface as="dl" className="grid gap-x-6 gap-y-3 p-4 @min-[640px]/page:grid-cols-3">
      {facts.map(([name, value]) => <div key={name} className="min-w-0"><dt className="text-xs text-muted-foreground">{name}</dt><dd className="mt-0.5 break-words text-sm">{value}</dd></div>)}
    </Surface>}
    {info.prompt && <Disclosure contained={true} title={tx('workflow.task.cover.prompt')}><p className="mt-3 whitespace-pre-wrap break-words text-xs leading-relaxed text-muted-foreground">{info.prompt}</p></Disclosure>}
    <RawResult value={raw} />
  </div>
}

export function ResultViewer({ taskId, value, labels = {} }: { taskId: string; value: unknown; labels?: Record<string, string> }) {
  const tx = useText()
  const artifacts = new Map<string, { id: string; schemaId: string; label: string }>()
  const visit = (item: unknown, label = '') => {
    if (!item || typeof item !== 'object') return
    const object = item as JsonObject
    if (typeof object.id === 'string' && typeof object.schemaId === 'string') artifacts.set(object.id, { id: object.id, schemaId: object.schemaId, label })
    else Object.entries(object).forEach(([key, child]) => visit(child, label || labels[key] || ''))
  }
  visit(value)
  const counts = new Map<string, number>(), seen = new Map<string, number>()
  for (const artifact of artifacts.values()) counts.set(artifact.label, (counts.get(artifact.label) ?? 0) + 1)
  return <div className="space-y-2">{[...artifacts.values()].map((artifact, index) => {
    const url = assetUrl(`/api/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifact.id)}`)
    const audio = artifact.schemaId.startsWith('audio/'), video = artifact.schemaId.startsWith('video/'), image = artifact.schemaId.startsWith('image/')
    seen.set(artifact.label, (seen.get(artifact.label) ?? 0) + 1)
    const label = artifact.label + ((counts.get(artifact.label) ?? 0) > 1 ? ` ${seen.get(artifact.label)}` : '')
    return <Surface as="div" key={artifact.id} className="space-y-3 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">{artifact.label && <span className="text-sm font-medium">{label}</span>}<a href={url} target="_blank" rel="noreferrer" className={buttonVariants({ variant: 'link', size: 'sm', className: 'ml-auto shrink-0' })}><Download className="size-4" />{audio ? tx('workflow.task.open.audio') : video ? tx('workflow.task.open.video') : image ? tx('workflow.task.open.image') : tx('workflow.task.open.file')}{!artifact.label && artifacts.size > 1 ? ` ${index + 1}` : ''}</a></div>
      {(audio || video) && <div className="min-w-0 flex-1"><Media url={url} video={video} /></div>}
      {image && <ArtifactImage url={url} label={label || tx('workflow.task.image')} />}
    </Surface>
  })}<RawResult value={value} /></div>
}

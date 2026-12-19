import { useLayoutEffect, useRef, useState, type ComponentProps, type SyntheticEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Surface } from '@/components/ui/surface'
import { Tag } from '@/components/ui/tag'
import { Textarea } from '@/components/ui/textarea'
import { assetUrl } from '@/lib/asset-url'
import { useText } from '@/lib/i18n'
import { Download, Search } from '@/lib/icons'
import { useReleaseMediaOnUnmount } from '@/lib/media'
import { cn } from '@/lib/utils'
import type { NodeDetailProps } from '../sdk'
import {
  canSplitSegment,
  canSplitSegmentManually,
  detectSegmentAnomalies,
  formatTranscriptAsSrt,
  splitTranscriptSegment,
  splitTranscriptSegmentAt,
  transcriptSrtFilename,
  type SegmentAnomaly,
} from './transcript-utils'

export type Transcript = {
  detected_language: string
  segments: { id: string | number; start_ms: number; end_ms: number; text: string; words?: unknown; speaker_id?: string; source_unmatched?: boolean }[]
}
export type Translation = {
  source_language: string
  target_language: string
  segments: { segment_id: string | number; text: string }[]
}

const ANOMALY_LABEL_KEYS = {
  overlong: 'workflow.task.anomaly.overlong',
  repetitive: 'workflow.task.anomaly.repetitive',
  short: 'workflow.task.anomaly.short',
  unmatched: 'workflow.task.anomaly.unmatched',
} as const satisfies Record<SegmentAnomaly, string>

function fitTextAreaHeight(element: HTMLTextAreaElement) {
  element.style.height = 'auto'
  element.style.height = `${element.scrollHeight + element.offsetHeight - element.clientHeight}px`
}

function SegmentTextArea({ value, ...props }: ComponentProps<'textarea'>) {
  const ref = useRef<HTMLTextAreaElement>(null)
  useLayoutEffect(() => { fitTextAreaHeight(ref.current!) }, [value])
  useLayoutEffect(() => {
    const element = ref.current!
    let width = element.getBoundingClientRect().width
    const observer = new ResizeObserver(() => {
      const nextWidth = element.getBoundingClientRect().width
      if (nextWidth !== width) { width = nextWidth; fitTextAreaHeight(element) }
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  return <Textarea {...props} ref={ref} rows={1} value={value} />
}

function downloadTextFile(filename: string, content: string, mimeType: string) {
  const blob = new Blob([content], { type: mimeType })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.style.display = 'none'
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function TranscriptEditor({ value, pairedTranslation, initialUnmatchedIds, readOnly, activeTimeMs = null, exportFilename, onChange, onRemoveSegment, onSeek }: {
  value: Transcript
  pairedTranslation?: Translation
  initialUnmatchedIds?: ReadonlySet<string>
  readOnly: boolean
  activeTimeMs?: number | null
  exportFilename?: string
  onChange(value: Transcript): void
  onRemoveSegment?(segmentId: string | number): void
  onSeek?(seconds: number, endSeconds?: number): void
}) {
  const tx = useText(), [search, setSearch] = useState(''), [onlyAnomalies, setOnlyAnomalies] = useState(false)
  const cursorOffsetsRef = useRef<Map<string, number>>(new Map())
  const translationById = new Map<string, string>(
    pairedTranslation?.segments.map((item) => [String(item.segment_id), item.text]) ?? [],
  )
  const annotated = value.segments.map((segment, index) => ({
    segment,
    index,
    anomalies: detectSegmentAnomalies(segment),
    pairedText: translationById.get(String(segment.id)) ?? '',
  }))
  const anomalyCount = annotated.filter((item) => item.anomalies.length > 0).length
  const showOnlyAnomalies = onlyAnomalies && anomalyCount > 0
  const visible = annotated.filter(({ segment, anomalies, pairedText }) => {
    if (showOnlyAnomalies && anomalies.length === 0) return false
    return !search || `${segment.text} ${pairedText}`.toLowerCase().includes(search.toLowerCase())
  })
  const hasExportableText = value.segments.some((segment) => segment.text.trim().length > 0)
  function update(index: number, patch: Partial<Transcript['segments'][number]>) {
    onChange({
      ...value,
      segments: value.segments.map((segment, i) => {
        if (i !== index) return segment
        const next = { ...segment, ...patch, words: null }
        if (patch.text !== undefined) {
          if (patch.text.trim().length > 0) {
            delete next.source_unmatched
          } else if (initialUnmatchedIds?.has(String(segment.id))) {
            next.source_unmatched = true
          }
        }
        return next
      }),
    })
  }
  function splitAt(index: number) {
    const nextSegments = splitTranscriptSegment(value.segments, index)
    if (nextSegments) onChange({ ...value, segments: nextSegments })
  }
  function splitManuallyAt(index: number) {
    const segment = value.segments[index]
    if (!segment) return
    const key = String(segment.id)
    const cursor = cursorOffsetsRef.current.get(key)
    const nextSegments = splitTranscriptSegmentAt(value.segments, index, cursor)
    if (nextSegments) {
      cursorOffsetsRef.current.delete(key)
      onChange({ ...value, segments: nextSegments })
    }
  }
  function exportSubtitles() {
    const srt = formatTranscriptAsSrt(value.segments)
    if (!srt) return
    downloadTextFile(exportFilename || 'transcript.srt', srt, 'application/x-subrip;charset=utf-8')
  }
  function recordCursor(segmentId: string | number, target: HTMLTextAreaElement) {
    if (typeof target.selectionStart === 'number') {
      cursorOffsetsRef.current.set(String(segmentId), target.selectionStart)
    }
  }
  return <section className="space-y-2">
    <div className="flex flex-wrap items-center gap-2">
      <div className="relative max-w-sm flex-1 min-w-48"><Input icon={<Search className="size-4" />} aria-label={tx('workflow.task.search.transcript')} placeholder={tx('workflow.task.search.transcript')} value={search} onChange={(event) => setSearch(event.target.value)} /></div>
      {anomalyCount > 0 && <Button type="button" size="sm" variant={showOnlyAnomalies ? 'secondary' : 'outline'} aria-pressed={showOnlyAnomalies} onClick={() => setOnlyAnomalies((current) => !current)}>{tx('workflow.task.anomaly.filter', { count: anomalyCount })}</Button>}
      <Button type="button" size="sm" variant="outline" className="ml-auto" disabled={!hasExportableText} onClick={exportSubtitles}><Download className="size-4" />{tx('workflow.task.export.subtitles')}</Button>
    </div>
    {!visible.length && <p className="py-4 text-sm text-muted-foreground" role="status">{tx('workflow.task.no.matching.text')}</p>}
    {visible.length > 0 && <Surface as="div" className="divide-y divide-border overflow-hidden">
      {visible.map(({ segment, index, anomalies, pairedText }) => {
        const playingHere = activeTimeMs !== null && activeTimeMs >= segment.start_ms && activeTimeMs <= segment.end_ms
        const splittable = !readOnly && !pairedTranslation && canSplitSegment(segment)
        const manuallySplittable = !readOnly && !pairedTranslation && canSplitSegmentManually(segment)
        const removable = !readOnly && Boolean(segment.source_unmatched) && Boolean(onRemoveSegment) && value.segments.length > 1
        return <div key={segment.id} className={cn('grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-3 gap-y-2 p-3 transition-colors @min-[720px]/page:grid-cols-[auto_auto_minmax(0,1fr)]', playingHere && 'bg-accent/35')}>
          <span className="flex h-9 min-w-[2ch] items-center justify-end text-xs tabular-nums text-muted-foreground" title={String(segment.id)}>{index + 1}</span>
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <div className="flex h-9 items-center gap-1">
              <Input className="w-20 tabular-nums" aria-label={`${tx('workflow.task.start')} ${index + 1}`} title={tx('workflow.task.start.s')} type="number" step="0.001" min="0" readOnly={readOnly} value={segment.start_ms / 1000} onChange={(event) => update(index, { start_ms: Math.round(Number(event.target.value) * 1000) })} />
              <span aria-hidden="true" className="text-xs text-subtle-foreground">—</span>
              <Input className="w-20 tabular-nums" aria-label={`${tx('workflow.task.end')} ${index + 1}`} title={tx('workflow.task.end.s')} type="number" step="0.001" min="0" readOnly={readOnly} value={segment.end_ms / 1000} onChange={(event) => update(index, { end_ms: Math.round(Number(event.target.value) * 1000) })} />
              <span aria-hidden="true" className="pr-1 text-xs text-subtle-foreground">s</span>
            </div>
            {onSeek && <Button type="button" size="sm" variant={playingHere ? 'secondary' : 'ghost'} aria-label={`${tx('workflow.task.locate')} ${index + 1}`} onClick={() => onSeek(segment.start_ms / 1000, segment.end_ms / 1000)}>{tx('workflow.task.locate')}</Button>}
            {manuallySplittable && <Button type="button" size="sm" variant="ghost" className="text-muted-foreground hover:text-foreground" aria-label={`${tx('workflow.task.split.manual')} ${index + 1}`} title={tx('workflow.task.split.manual.hint')} onMouseDown={(event) => event.preventDefault()} onClick={() => splitManuallyAt(index)}>{tx('workflow.task.split.manual')}</Button>}
          </div>
          <div className="col-start-2 min-w-0 space-y-1.5 @min-[720px]/page:col-start-auto">
            <SegmentTextArea
              aria-label={`${tx('workflow.task.transcript')} ${index + 1}`}
              placeholder={segment.source_unmatched ? tx('workflow.task.unmatched.source.placeholder') : undefined}
              readOnly={readOnly}
              value={segment.text}
              onSelect={(event) => recordCursor(segment.id, event.currentTarget)}
              onKeyUp={(event) => recordCursor(segment.id, event.currentTarget)}
              onClick={(event) => recordCursor(segment.id, event.currentTarget)}
              onChange={(event) => {
                recordCursor(segment.id, event.currentTarget)
                update(index, { text: event.target.value })
              }}
            />
            {segment.source_unmatched && pairedText && <p className="text-xs text-muted-foreground">{tx('workflow.task.unmatched.paired.translation', { text: pairedText })}</p>}
            {(anomalies.length > 0 || splittable || removable) && <div className="flex flex-wrap items-center gap-1.5">
              {anomalies.map((kind) => <Tag key={kind} tone={kind === 'unmatched' ? 'danger' : 'warning'}>{tx(ANOMALY_LABEL_KEYS[kind])}</Tag>)}
              {splittable && <Button type="button" size="sm" variant="ghost" className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground" aria-label={`${tx('workflow.task.split.punctuation')} ${index + 1}`} onClick={() => splitAt(index)}>{tx('workflow.task.split.punctuation')}</Button>}
              {removable && <Button type="button" size="sm" variant="ghost" className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground" aria-label={`${tx('workflow.task.unmatched.remove')} ${index + 1}`} onClick={() => onRemoveSegment?.(segment.id)}>{tx('workflow.task.unmatched.remove')}</Button>}
            </div>}
          </div>
        </div>
      })}
    </Surface>}
  </section>
}

export function TranscriptNodeDetails({ detail, outputs, draft, readOnly, onDraftChange }: NodeDetailProps) {
  const tx = useText()
  const audio = detail.inputs.audio as { id?: string; schemaId?: string } | undefined
  const sourceVideo = detail.sourceVideo
  const audioUrl = audio?.id ? assetUrl(`/api/tasks/${encodeURIComponent(detail.taskId)}/artifacts/${encodeURIComponent(audio.id)}`) : ''
  const videoUrl = sourceVideo?.id ? assetUrl(`/api/tasks/${encodeURIComponent(detail.taskId)}/artifacts/${encodeURIComponent(sourceVideo.id)}`) : ''
  const [audioOnly, setAudioOnly] = useState(false)
  const [failedVideoUrl, setFailedVideoUrl] = useState<string | null>(null)
  const videoRef = useRef<HTMLVideoElement>(null)
  const audioRef = useRef<HTMLAudioElement>(null)
  const clipEndRef = useRef<number | null>(null)
  const pendingSeekRef = useRef<number | null>(null)
  const programmaticPlayRef = useRef(false)
  const [activeTimeMs, setActiveTimeMs] = useState<number | null>(null)
  const videoFailed = Boolean(videoUrl) && failedVideoUrl === videoUrl
  const showVideo = Boolean(videoUrl) && !audioOnly && !videoFailed
  const activeUrl = showVideo ? videoUrl : audioUrl
  useReleaseMediaOnUnmount(videoRef, showVideo ? videoUrl : '')
  useReleaseMediaOnUnmount(audioRef, !showVideo ? audioUrl : '')
  const activeMedia = (): HTMLMediaElement | null => (showVideo ? videoRef.current : audioRef.current)
  function switchMediaMode(nextAudioOnly: boolean) {
    const current = activeMedia()
    if (current && Number.isFinite(current.currentTime) && current.currentTime > 0) {
      pendingSeekRef.current = current.currentTime
    }
    current?.pause?.()
    setAudioOnly(nextAudioOnly)
  }
  function handleLoadedMetadata(event: SyntheticEvent<HTMLMediaElement>) {
    if (pendingSeekRef.current !== null) {
      event.currentTarget.currentTime = pendingSeekRef.current
      pendingSeekRef.current = null
    }
  }
  function handleTimeUpdate(event: SyntheticEvent<HTMLMediaElement>) {
    const el = event.currentTarget
    setActiveTimeMs(Math.round(el.currentTime * 1000))
    if (clipEndRef.current !== null && el.currentTime >= clipEndRef.current) {
      el.pause()
      clipEndRef.current = null
    }
  }
  function handlePlay() {
    if (!programmaticPlayRef.current) clipEndRef.current = null
    programmaticPlayRef.current = false
  }
  function handlePause() {
    clipEndRef.current = null
  }
  const value = (draft.transcript ?? outputs.transcript) as Transcript | undefined
  return value ? <div className="space-y-3">
    {showVideo && <div className="sticky top-3 z-20 space-y-1.5 rounded-xl border border-border bg-background/95 p-2 shadow-sm backdrop-blur-sm">
      <video
        ref={videoRef}
        aria-label={tx('workflow.task.player.video.label')}
        controls
        preload="metadata"
        src={videoUrl}
        onLoadedMetadata={handleLoadedMetadata}
        onTimeUpdate={handleTimeUpdate}
        onPlay={handlePlay}
        onPause={handlePause}
        onError={() => { if (audioUrl) setFailedVideoUrl(videoUrl) }}
        className="max-h-56 w-full rounded-lg bg-black"
      />
      {audioUrl && <div className="flex justify-end">
        <Button type="button" size="sm" variant="ghost" className="h-6 px-2 text-xs text-muted-foreground hover:text-foreground" onClick={() => switchMediaMode(true)}>
          {tx('workflow.task.player.audio.only')}
        </Button>
      </div>}
    </div>}
    {!showVideo && audioUrl && <div className="sticky top-3 z-20 flex items-center gap-2 rounded-xl border border-border bg-background/95 p-2 shadow-sm backdrop-blur-sm">
      <audio
        ref={audioRef}
        controls
        preload="metadata"
        src={audioUrl}
        onLoadedMetadata={handleLoadedMetadata}
        onTimeUpdate={handleTimeUpdate}
        onPlay={handlePlay}
        onPause={handlePause}
        className="h-10 min-w-0 flex-1"
      />
      {videoUrl && !videoFailed && <Button type="button" size="sm" variant="outline" className="shrink-0" onClick={() => switchMediaMode(false)}>
        {tx('workflow.task.player.show.video')}
      </Button>}
    </div>}
    <TranscriptEditor
      value={value}
      readOnly={readOnly}
      activeTimeMs={activeTimeMs}
      exportFilename={transcriptSrtFilename(sourceVideo?.name, detail.taskId)}
      onSeek={activeUrl ? (seconds, endSeconds) => {
        const el = activeMedia()
        if (!el) return
        el.currentTime = seconds
        clipEndRef.current = endSeconds ?? null
        programmaticPlayRef.current = true
        void el.play?.()?.catch?.(() => {})
      } : undefined}
      onChange={(transcript) => onDraftChange({ ...draft, transcript })}
    />
  </div> : null
}

export function TranslationNodeDetails({ detail, outputs, draft, readOnly, onDraftChange }: NodeDetailProps) {
  const value = (draft.translation ?? outputs.translation) as Translation | undefined
  return value ? <TranslationEditor value={value} transcript={detail.inputs.transcript as Transcript | undefined} readOnly={readOnly} onChange={(translation) => onDraftChange({ ...draft, translation })} /> : null
}

export function TranslationEditor({ value, transcript, readOnly, onChange }: { value: Translation; transcript?: Transcript; readOnly: boolean; onChange(value: Translation): void }) {
  const tx = useText(), [search, setSearch] = useState('')
  const visible = value.segments.map((segment, index) => ({ segment, index, source: transcript?.segments.find((item) => item.id === segment.segment_id)?.text ?? '' })).filter(({ segment, source }) => !search || `${source} ${segment.text}`.toLowerCase().includes(search.toLowerCase()))
  return <section className="space-y-2">
    <div className="relative max-w-sm"><Input icon={<Search className="size-4" />} aria-label={tx('workflow.task.search.translation')} placeholder={tx('workflow.task.search.translation')} value={search} onChange={(event) => setSearch(event.target.value)} /></div>
    {!visible.length && <p className="py-4 text-sm text-muted-foreground" role="status">{tx('workflow.task.no.matching.text')}</p>}
    {visible.length > 0 && <Surface as="div" className="divide-y divide-border overflow-hidden">
      <div aria-hidden="true" className={`hidden gap-3 bg-muted/40 px-3 py-2 text-muted-foreground @min-[640px]/page:grid ${transcript ? 'grid-cols-[2ch_minmax(0,1fr)_minmax(0,1fr)]' : 'grid-cols-[2ch_minmax(0,1fr)]'}`}><span />{transcript && <span className="text-xs">{tx('workflow.task.transcript')}</span>}<span className="text-xs">{tx('workflow.task.translation')}</span></div>
      {visible.map(({ segment, index, source }) => <div key={segment.segment_id} className={`grid grid-cols-[2ch_minmax(0,1fr)] items-start gap-x-3 gap-y-2 p-3 ${transcript ? '@min-[640px]/page:grid-cols-[2ch_minmax(0,1fr)_minmax(0,1fr)]' : ''}`}>
        <span className="flex h-9 items-center justify-end text-xs tabular-nums text-muted-foreground" title={String(segment.segment_id)}>{index + 1}</span>
        {transcript && <div className="min-w-0"><span className="text-xs text-muted-foreground @min-[640px]/page:hidden">{tx('workflow.task.transcript')}</span><p className="py-1.5 whitespace-pre-wrap break-words text-sm leading-5">{source}</p></div>}
        <div className={`min-w-0 ${transcript ? 'col-start-2 @min-[640px]/page:col-start-auto' : ''}`}><span className="text-xs text-muted-foreground @min-[640px]/page:hidden">{tx('workflow.task.translation')}</span><SegmentTextArea aria-label={`${tx('workflow.task.translation')} ${index + 1}`} readOnly={readOnly} value={segment.text} onChange={(event) => onChange({ ...value, segments: value.segments.map((item, i) => i === index ? { ...item, text: event.target.value } : item) })} /></div>
      </div>)}
    </Surface>}
  </section>
}

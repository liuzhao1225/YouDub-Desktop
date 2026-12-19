import { Check, Loader2, RefreshCw } from '@/lib/icons'
import { InlineAlert } from '@/components/inline-alert'
import { ResourceRow } from '@/components/resource-row'
import { SectionCard } from '@/components/section-card'
import { Button } from '@/components/ui/button'
import { Tag } from '@/components/ui/tag'
import { useText } from '@/lib/i18n'
import type { ResourceAction, ResourceEntry } from '@/lib/resource-state'
import type { MessageKey } from '@/locales'
import type { Request } from '@/plugin/runtime/types'
import type { ResourcesController } from '@/plugin/runtime/workflow-resources'
import type { FFmpegSource, HardwareGuidance } from '@/runtime/setup-contracts'
import { FFmpegPathEditor } from './FFmpegPathEditor'
import { formatEnvironmentSubtitle, formatYtDlpStatus } from './resource-format'
import { isRowBusy } from './resource-readiness'
import type { useYtDlp } from './useYtDlp'

const FFMPEG_SOURCE_LABELS: Record<FFmpegSource, MessageKey> = {
  custom: 'settings.resources.ffmpeg.custom',
  system: 'settings.resources.ffmpeg.system',
  managed: 'settings.resources.ffmpeg.managed',
  missing: 'settings.resources.ffmpeg.missing',
}

const DOWNLOAD_TOOL_ID = 'youdub.download'

interface EnvironmentSectionProps {
  entries: ResourceEntry[]
  readyCount: number
  ytDlp: ReturnType<typeof useYtDlp>
  hardwareGuidance?: HardwareGuidance | null
  ffmpegPath: string
  request: Request
  controller: ResourcesController
  awaitingInspection: boolean
  preparing: boolean
  onAction: (action: ResourceAction, entry: ResourceEntry) => void
}

export function EnvironmentSection({
  entries,
  readyCount,
  ytDlp,
  hardwareGuidance,
  ffmpegPath,
  request,
  controller,
  awaitingInspection,
  preparing,
  onAction,
}: EnvironmentSectionProps) {
  const tx = useText()
  const { info, busy: updating } = ytDlp
  const hasDownloadEntry = entries.some((entry) => entry.id === DOWNLOAD_TOOL_ID)

  const updateButton =
    info?.installed && !ytDlp.hasUpdate && !updating ? (
      <Button
        variant="ghost"
        size="sm"
        className="text-muted-foreground hover:text-foreground"
        disabled={awaitingInspection || preparing}
        onClick={() => void ytDlp.update()}
      >
        <RefreshCw />
        {tx('settings.resources.ytdlp.update')}
      </Button>
    ) : null

  const statusSlot = updating ? (
    <span role="status" className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
      <Loader2 aria-hidden="true" className="size-3.5 animate-spin" />
      {tx('settings.resources.ytdlp.updating')}
    </span>
  ) : ytDlp.hasUpdate ? (
    <button
      type="button"
      disabled={preparing}
      aria-label={tx('settings.resources.ytdlp.update')}
      title={
        info?.latestVersion
          ? tx('settings.resources.ytdlp.updateTo', { version: info.latestVersion })
          : tx('settings.resources.ytdlp.update')
      }
      onClick={() => void ytDlp.update()}
      className="inline-flex cursor-pointer items-center gap-1.5 rounded-full border border-status-warning/35 bg-status-warning/10 px-2.5 py-0.5 text-xs font-medium text-status-warning-fg transition-colors hover:bg-status-warning/20 disabled:cursor-not-allowed disabled:opacity-50"
    >
      <RefreshCw className="size-3" />
      {tx('settings.resources.ytdlp.updateAvailable')}
    </button>
  ) : undefined

  return (
    <SectionCard
      title={tx('settings.resources.runtime.environment')}
      action={<Tag tone={readyCount === entries.length && entries.length > 0 ? 'success' : 'neutral'}>{readyCount} / {entries.length}</Tag>}
    >
      <div className="divide-y divide-border px-4">
        {entries.map((entry) => {
          const isDownloadTool = entry.id === DOWNLOAD_TOOL_ID
          const ffmpegSource: FFmpegSource | undefined =
            entry.id === 'ffmpeg' && entry.source && Object.hasOwn(FFMPEG_SOURCE_LABELS, entry.source)
              ? (entry.source as FFmpegSource)
              : undefined
          return (
            <ResourceRow
              key={entry.id}
              compact
              hideVariant={isDownloadTool}
              badge={ffmpegSource && <Tag tone="neutral">{tx(FFMPEG_SOURCE_LABELS[ffmpegSource])}</Tag>}
              entry={entry}
              subtitle={formatEnvironmentSubtitle(entry, info, hardwareGuidance, tx)}
              busy={isRowBusy(entry, { checkingWithoutInspection: awaitingInspection, preparing })}
              extraAction={isDownloadTool ? updateButton : undefined}
              statusSlot={isDownloadTool ? statusSlot : undefined}
              onAction={onAction}
            >
              {entry.id === 'ffmpeg' && (
                <FFmpegPathEditor key={ffmpegPath} path={ffmpegPath} request={request} controller={controller} busy={preparing} />
              )}
            </ResourceRow>
          )
        })}
        {info && !hasDownloadEntry && (
          <div className="flex flex-wrap items-center justify-between gap-3 py-4">
            <div className="min-w-0">
              <p className="text-sm font-medium">{tx('resource.videoDownload')}</p>
              <p className="text-xs text-muted-foreground">{formatYtDlpStatus(info, tx)}</p>
            </div>
            <div className="ml-auto flex items-center gap-2">
              {updateButton}
              {statusSlot}
            </div>
          </div>
        )}
        {ytDlp.notice && (
          <p role="status" className="flex items-center gap-1.5 py-3 text-xs text-status-success-fg">
            <Check className="size-3.5 shrink-0" />
            {ytDlp.notice}
          </p>
        )}
        {ytDlp.error && (
          <div className="py-3">
            <InlineAlert>{ytDlp.error}</InlineAlert>
          </div>
        )}
      </div>
    </SectionCard>
  )
}

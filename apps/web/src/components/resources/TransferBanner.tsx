import { Loader2, Pause, Play } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { Progress } from '@/components/ui/progress'
import { sizeLabel } from '@/lib/format'
import { useText } from '@/lib/i18n'
import type { ResourceEntry } from '@/lib/resource-state'
import { ENV_DISPLAY_NAMES } from '@/lib/resource-state'
import type { ActiveTransfer } from './resource-readiness'

interface TransferBannerProps {
  transfer: ActiveTransfer | null
  /** Environment step being prepared when no model download is running. */
  environmentEntry?: ResourceEntry
  onToggle: (action: 'pause' | 'resume', downloadId: string) => void
}

/** Live banner above the overview: the active model download, or the environment step being prepared. */
export function TransferBanner({ transfer, environmentEntry, onToggle }: TransferBannerProps) {
  const tx = useText()
  const environmentName = environmentEntry
    ? ENV_DISPLAY_NAMES[environmentEntry.id]
      ? tx(ENV_DISPLAY_NAMES[environmentEntry.id])
      : environmentEntry.name
    : ''
  const paused = transfer?.status === 'paused'

  return (
    <div className="space-y-2 border-b border-border bg-status-running/5 px-4 py-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2 text-xs font-medium">
          {paused ? (
            <Pause className="size-3.5 shrink-0 text-muted-foreground" />
          ) : (
            <Loader2 className="size-3.5 shrink-0 animate-spin text-status-running-fg" />
          )}
          <span className="truncate">
            {transfer
              ? tx(paused ? 'settings.resources.transfer.paused' : 'settings.resources.transfer.active', { name: transfer.label })
              : environmentEntry
                ? tx('settings.resources.transfer.active', { name: environmentName })
                : tx('settings.resources.transfer.preparingGeneric')}
          </span>
        </div>
        {!transfer && environmentEntry && (environmentEntry.source || environmentEntry.activity) && (
          <span className="ml-auto max-w-full truncate text-xs text-muted-foreground">
            {[environmentEntry.source, environmentEntry.activity].filter(Boolean).join(' · ')}
          </span>
        )}
        {transfer && (
          <div className="ml-auto flex items-center gap-3">
            <span className="text-xs tabular-nums text-muted-foreground">
              {sizeLabel(transfer.received)}
              {transfer.total > 0 ? ` / ${sizeLabel(transfer.total)}` : ''}
              {transfer.status === 'downloading' && transfer.speed > 0 ? ` · ${sizeLabel(transfer.speed)}/s` : ''}
            </span>
            <Button
              variant="outline"
              size="sm"
              onClick={() => onToggle(transfer.status === 'downloading' ? 'pause' : 'resume', transfer.downloadId)}
            >
              {transfer.status === 'downloading' ? <Pause /> : <Play />}
              {tx(transfer.status === 'downloading' ? 'resource.action.pause' : 'resource.action.resume')}
            </Button>
          </div>
        )}
      </div>
      {transfer ? (
        <Progress
          value={transfer.total > 0 ? transfer.received / transfer.total : undefined}
          label={transfer.label}
          paused={paused}
        />
      ) : (
        <Progress label={tx('settings.resources.transfer.preparingGeneric')} />
      )}
    </div>
  )
}

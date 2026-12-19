import type { ReactNode } from 'react'
import { ArrowRight, Check, Download } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { Tag } from '@/components/ui/tag'
import { sizeLabel } from '@/lib/format'
import { useText } from '@/lib/i18n'

interface PresetCardProps {
  title: string
  description: string
  ready: boolean
  missingBytes: number
  extra?: ReactNode
  action: ReactNode
}

function WorkflowPresetCard({ title, description, ready, missingBytes, extra, action }: PresetCardProps) {
  const tx = useText()
  return (
    <div className="flex flex-col justify-between gap-3 rounded-lg border border-border bg-elevated/40 p-4">
      <div className="space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-medium text-foreground">{title}</h3>
          <Tag tone={ready ? 'success' : 'neutral'}>
            {ready ? tx('settings.resources.preset.ready') : tx('resource.status.pending')}
          </Tag>
        </div>
        <p className="text-xs leading-relaxed text-muted-foreground">{description}</p>
        {!ready && missingBytes > 0 && (
          <p className="text-xs tabular-nums text-muted-foreground">
            {tx('settings.resources.preset.missingSize', { size: sizeLabel(missingBytes) })}
          </p>
        )}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
        <div className="min-w-0">{extra}</div>
        <div className="ml-auto flex items-center gap-2">{action}</div>
      </div>
    </div>
  )
}

interface PresetReadinessCardsProps {
  subtitle: { ready: boolean; missingBytes: number; missingTargets: string[] }
  dubbing: { ready: boolean; missingBytes: number; missingTargets: string[]; hardwareHint?: string }
  llmReady?: boolean
  /** Disables the prepare buttons while a check or preparation is running. */
  busy: boolean
  onPrepare: (targets: string[]) => void
  onOpenModels?: () => void
  onGoWorkbench?: () => void
}

/** "Subtitles" and "Dubbing" workflow cards: readiness, missing download size and a one-click prepare. */
export function PresetReadinessCards({
  subtitle,
  dubbing,
  llmReady,
  busy,
  onPrepare,
  onOpenModels,
  onGoWorkbench,
}: PresetReadinessCardsProps) {
  const tx = useText()
  const workbenchButton = onGoWorkbench ? (
    <Button variant="ghost" size="sm" onClick={onGoWorkbench}>
      {tx('settings.resources.preset.goWorkbench')}
      <ArrowRight />
    </Button>
  ) : null

  return (
    <div className="grid gap-3 p-4 md:grid-cols-2">
      <WorkflowPresetCard
        title={tx('settings.resources.preset.subtitles')}
        description={tx('settings.resources.preset.subtitlesDesc')}
        ready={subtitle.ready}
        missingBytes={subtitle.missingBytes}
        extra={
          llmReady === true ? (
            <span className="inline-flex items-center gap-1.5 text-xs text-status-success-fg">
              <Check className="size-3.5" />
              {tx('settings.resources.llm.ready')}
            </span>
          ) : llmReady === false && onOpenModels ? (
            <button
              type="button"
              onClick={onOpenModels}
              className="inline-flex items-center gap-1 text-xs font-medium text-link hover:underline"
            >
              {tx('settings.resources.llm.missing')}
              <ArrowRight className="size-3" />
            </button>
          ) : null
        }
        action={
          subtitle.missingTargets.length > 0 ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => onPrepare(subtitle.missingTargets)}>
              <Download />
              {tx('settings.resources.preset.prepareSubtitles')}
            </Button>
          ) : (
            workbenchButton
          )
        }
      />

      <WorkflowPresetCard
        title={tx('settings.resources.preset.dubbing')}
        description={tx('settings.resources.preset.dubbingDesc')}
        ready={dubbing.ready}
        missingBytes={dubbing.missingBytes}
        extra={dubbing.hardwareHint ? <span className="text-xs text-muted-foreground">{dubbing.hardwareHint}</span> : null}
        action={
          dubbing.missingTargets.length > 0 ? (
            <Button size="sm" disabled={busy} onClick={() => onPrepare(dubbing.missingTargets)}>
              <Download />
              {tx('settings.resources.preset.prepareAll')}
            </Button>
          ) : (
            workbenchButton
          )
        }
      />
    </div>
  )
}

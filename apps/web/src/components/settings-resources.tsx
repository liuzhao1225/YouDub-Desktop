import { useEffect, useMemo, useState } from 'react'
import { Loader2, RefreshCw, SlidersHorizontal } from '@/lib/icons'
import { InlineAlert } from '@/components/inline-alert'
import { PageHeader } from '@/components/page-layout'
import { SectionCard } from '@/components/section-card'
import { SetupDiagnostics } from '@/components/setup-diagnostics'
import { Button } from '@/components/ui/button'
import { EnvironmentSection } from '@/components/resources/EnvironmentSection'
import { ModelsSection } from '@/components/resources/ModelsSection'
import { PresetReadinessCards } from '@/components/resources/PresetReadinessCards'
import { StorageSummary } from '@/components/resources/StorageSummary'
import { TransferBanner } from '@/components/resources/TransferBanner'
import { formatDubbingHardwareHint } from '@/components/resources/resource-format'
import { deriveResourceView, type VariantSelection } from '@/components/resources/resource-readiness'
import { useYtDlp } from '@/components/resources/useYtDlp'
import type { EventStreamClient } from '@/lib/api'
import { useText } from '@/lib/i18n'
import type { ResourceAction, ResourceEntry } from '@/lib/resource-state'
import type { SettingsTab } from '@/lib/settings-navigation'
import { useObservableSource } from '@/plugin/view-hooks'
import { ResourcesController } from '@/plugin/runtime/workflow-resources'
import type { Request } from '@/plugin/runtime/types'
import { resourceSetupState } from '@/runtime/setup-contracts'

export interface SettingsResourcesProps {
  request: Request
  controller?: ResourcesController
  title: string
  events?: EventStreamClient
  onOpenSettings?: (tab?: SettingsTab) => void
  onNavigate?: (path: string) => void
}

/** SSE events that invalidate a resources snapshot (the shared controller subscribes to them itself). */
const INVALIDATING_EVENTS = ['resources.updated', 'settings.updated', 'providers.updated'] as const

export function SettingsResources({ request, controller: sharedController, title, events, onOpenSettings, onNavigate }: SettingsResourcesProps) {
  const tx = useText()
  const localController = useMemo(() => (sharedController ? null : new ResourcesController(request)), [request, sharedController])
  const controller = sharedController ?? localController!
  const { inventory, inspection, checking, error } = useObservableSource(controller)
  const [selection, setSelection] = useState<VariantSelection>({})
  const ytDlp = useYtDlp(request, controller, inventory?.ytDlp ?? inspection?.ytDlp)

  // A shared controller is invalidated by the app-level event wiring; only a controller owned here listens itself.
  useEffect(() => {
    if (!events || !localController) return
    const unsubscribers = INVALIDATING_EVENTS.map((name) => events.on(name, () => localController.invalidate()))
    return () => unsubscribers.forEach((unsubscribe) => unsubscribe())
  }, [events, localController])

  const state = inventory && resourceSetupState(inventory, inspection)
  const view = deriveResourceView(inventory, inspection, selection)
  const awaitingInspection = checking && !inspection
  const busy = checking || view.preparing
  const hardwareGuidance = inspection?.hardwareGuidance ?? inventory?.hardwareGuidance
  const storage = inspection?.storage ?? inventory?.storage
  const act = (action: ResourceAction, entry: ResourceEntry) =>
    action === 'prepare'
      ? controller.prepareResource(entry.downloadId ?? entry.id)
      : controller.action(action, entry.downloadId ?? entry.id)
  const showEnvironment = Boolean(inspection) && (view.environmentEntries.length > 0 || Boolean(inventory?.ytDlp))

  const headerActions = (
    <div className="flex flex-wrap items-center gap-2">
      {onOpenSettings && (
        <Button variant="outline" size="sm" onClick={() => onOpenSettings('general')}>
          <SlidersHorizontal />
          {tx('settings.resources.openStorageSettings')}
        </Button>
      )}
      <Button
        variant="ghost"
        size="sm"
        disabled={checking}
        onClick={() => {
          controller.check()
          void ytDlp.recheck(true)
        }}
      >
        <RefreshCw className={checking ? 'animate-spin' : undefined} />
        {tx('settings.resources.check.again')}
      </Button>
    </div>
  )

  return (
    <div className="space-y-8">
      <PageHeader title={title} actions={headerActions} />
      {error && <InlineAlert>{error}</InlineAlert>}
      {!inspection && (
        <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
          {checking && <Loader2 className="size-4 animate-spin" />}
          {tx(checking ? 'settings.resources.checking.resources' : 'settings.resources.environment.not.checked')}
        </p>
      )}

      {inspection && (
        <SectionCard title={tx('settings.resources.overview.title')}>
          {(view.activeTransfer || view.preparing) && (
            <TransferBanner
              transfer={view.activeTransfer}
              environmentEntry={view.activeEnvEntry}
              onToggle={(action, downloadId) => controller.action(action, downloadId)}
            />
          )}
          <PresetReadinessCards
            subtitle={{ ready: view.subtitleReady, missingBytes: view.subtitleMissingBytes, missingTargets: view.subtitleMissingTargets }}
            dubbing={{
              ready: view.dubbingReady,
              missingBytes: view.dubbingMissingBytes,
              missingTargets: view.dubbingMissingTargets,
              hardwareHint: formatDubbingHardwareHint(hardwareGuidance, tx),
            }}
            llmReady={inspection.llmReady ?? inventory?.llmReady}
            busy={busy}
            onPrepare={(targets) => controller.prepareResources(targets)}
            onOpenModels={onOpenSettings && (() => onOpenSettings('llm'))}
            onGoWorkbench={onNavigate && (() => onNavigate('/'))}
          />
          {storage?.dataDir && (
            <StorageSummary storage={storage} onOpenGeneralSettings={onOpenSettings && (() => onOpenSettings('general'))} />
          )}
        </SectionCard>
      )}

      {showEnvironment && (
        <EnvironmentSection
          entries={view.environmentEntries}
          readyCount={view.envReadyCount}
          ytDlp={ytDlp}
          hardwareGuidance={hardwareGuidance}
          ffmpegPath={inventory?.ffmpegPath ?? ''}
          request={request}
          controller={controller}
          awaitingInspection={awaitingInspection}
          preparing={view.preparing}
          onAction={act}
        />
      )}

      {inspection && view.effectiveModelEntries.length > 0 && (
        <ModelsSection
          entries={view.effectiveModelEntries}
          groups={view.groups}
          requiredCount={view.requiredModelEntries.length}
          readyCount={view.modelReadyCount}
          awaitingInspection={awaitingInspection}
          checking={checking}
          preparing={view.preparing}
          onSelectVariant={(entryId, variantId) => setSelection((current) => ({ ...current, [entryId]: variantId }))}
          onAction={act}
          onDelete={(downloadId) => controller.action('delete', downloadId)}
        />
      )}
      <SetupDiagnostics state={state} requestError={error} />
    </div>
  )
}

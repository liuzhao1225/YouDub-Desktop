import { FolderOpen } from '@/lib/icons'
import { Button } from '@/components/ui/button'
import { Tag } from '@/components/ui/tag'
import { getDesktopBridge } from '@/lib/desktop-bridge'
import { sizeLabel } from '@/lib/format'
import { useText } from '@/lib/i18n'
import type { ResourceStorageInfo } from '@/runtime/setup-contracts'

/** Models directory, disk usage and proxy status footer of the overview card. */
export function StorageSummary({ storage, onOpenGeneralSettings }: { storage: ResourceStorageInfo; onOpenGeneralSettings?: () => void }) {
  const tx = useText()
  const bridge = getDesktopBridge()
  const modelsDir = storage.modelsDir

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border bg-muted/25 px-4 py-2.5 text-xs text-muted-foreground">
      <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1">
        <span className="inline-flex min-w-0 items-center gap-1.5" title={modelsDir ?? storage.dataDir ?? undefined}>
          <FolderOpen className="size-3.5 shrink-0" />
          <span className="shrink-0">{tx('settings.resources.storage.dir')}:</span>
          <span className="max-w-[18rem] truncate font-mono text-foreground sm:max-w-[26rem]">
            {modelsDir ?? storage.dataDir}
          </span>
        </span>
        <span className="tabular-nums">{tx('settings.resources.storage.used', { size: sizeLabel(storage.diskBytes) })}</span>
        {storage.proxyConfigured ? (
          <Tag tone="success">{tx('settings.resources.proxy.configured')}</Tag>
        ) : onOpenGeneralSettings ? (
          <button
            type="button"
            onClick={onOpenGeneralSettings}
            className="inline-flex items-center gap-1 text-xs text-link hover:underline"
          >
            {tx('settings.resources.proxy.direct')}
          </button>
        ) : (
          <Tag tone="neutral">{tx('settings.resources.proxy.direct')}</Tag>
        )}
      </div>
      {bridge?.openPath && modelsDir && (
        <Button variant="ghost" size="sm" onClick={() => void bridge.openPath(modelsDir)}>
          <FolderOpen />
          {tx('settings.resources.storage.openDir')}
        </Button>
      )}
    </div>
  )
}

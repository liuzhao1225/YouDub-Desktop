import { useEffect, useMemo, useState } from 'react'
import { useText } from '@/lib/i18n'
import type { Request } from '@/plugin/runtime/types'
import type { ResourcesController } from '@/plugin/runtime/workflow-resources'
import type { YtDlpInfo } from '@/runtime/setup-contracts'

const YT_DLP_CHECK_PATH = '/api/resources/yt-dlp/check'

const isYtDlpInfo = (value: unknown): value is YtDlpInfo =>
  Boolean(value) && typeof (value as YtDlpInfo).installed === 'boolean'

/** yt-dlp version probe and in-place updater shared by the environment rows. */
export function useYtDlp(request: Request, controller: ResourcesController, base: YtDlpInfo | undefined) {
  const tx = useText()
  const [probe, setProbe] = useState<YtDlpInfo | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  // Background probes stay silent: offline environments degrade without error banners.
  async function recheck(force: boolean) {
    try {
      const result = await request<YtDlpInfo>(force ? `${YT_DLP_CHECK_PATH}?force=true` : YT_DLP_CHECK_PATH)
      if (isYtDlpInfo(result)) setProbe(result)
    } catch {
      // see above
    }
  }

  useEffect(() => {
    let cancelled = false
    void request<YtDlpInfo>(YT_DLP_CHECK_PATH)
      .then((result) => {
        if (!cancelled && isYtDlpInfo(result)) setProbe(result)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [request])

  async function update() {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const result = await request<{ ok?: boolean; version?: string | null; updated?: boolean }>(
        '/api/resources/yt-dlp/update',
        { method: 'POST' },
      )
      if (result?.updated === false && result?.version) {
        setNotice(tx('settings.resources.ytdlp.alreadyLatest', { version: result.version }))
      } else if (result?.version) {
        setNotice(tx('settings.resources.ytdlp.updated', { version: result.version }))
      } else {
        setNotice(tx('settings.resources.ytdlp.updatedGeneric'))
      }
      if (result?.version) {
        setProbe({
          version: result.version,
          installed: true,
          latestVersion: result.version,
          updateAvailable: false,
          checked: true,
        })
      }
      controller.check()
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure))
    } finally {
      setBusy(false)
    }
  }

  const info: YtDlpInfo | undefined = useMemo(() => {
    if (!base && !probe) return undefined
    const version = probe?.version ?? base?.version ?? null
    return {
      version,
      installed: probe?.installed ?? base?.installed ?? Boolean(version),
      latestVersion: probe?.latestVersion ?? base?.latestVersion,
      updateAvailable: probe?.updateAvailable ?? base?.updateAvailable,
      checked: probe?.checked ?? base?.checked,
    }
  }, [base, probe])

  return { info, busy, error, notice, hasUpdate: Boolean(info?.installed && info.updateAvailable), recheck, update }
}

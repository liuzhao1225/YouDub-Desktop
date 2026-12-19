import type { useText } from '@/lib/i18n'
import type { ResourceEntry } from '@/lib/resource-state'
import type { HardwareGuidance, YtDlpInfo } from '@/runtime/setup-contracts'

export type TranslateFn = ReturnType<typeof useText>

function formatMemoryGb(value: number): string {
  return Math.abs(value - Math.round(value)) < 0.05 ? String(Math.round(value)) : value.toFixed(1)
}

function formatHardwareGuidance(guidance: HardwareGuidance | null | undefined, tx: TranslateFn): string | undefined {
  if (!guidance) return undefined
  if (guidance.tier === 'cpu') return tx('settings.resources.hardware.cpu')
  if (typeof guidance.memoryGb !== 'number' || guidance.memoryGb <= 0) return undefined
  const memory = formatMemoryGb(guidance.memoryGb)
  const device = guidance.deviceName
  if (guidance.backend === 'mps' || guidance.backend === 'mlx') {
    if (guidance.tier === 'recommended') return tx('settings.resources.hardware.mpsRecommended', { device, memory })
    if (guidance.tier === 'tight') return tx('settings.resources.hardware.mpsTight', { device, memory })
    if (guidance.tier === 'low') return tx('settings.resources.hardware.mpsLow', { device, memory })
    return undefined
  }
  if (guidance.tier === 'recommended') return tx('settings.resources.hardware.cudaRecommended', { device, memory })
  if (guidance.tier === 'tight') return tx('settings.resources.hardware.cudaTight', { device, memory })
  if (guidance.tier === 'low') return tx('settings.resources.hardware.cudaLow', { device, memory })
  return undefined
}

export function formatDubbingHardwareHint(guidance: HardwareGuidance | null | undefined, tx: TranslateFn): string | undefined {
  if (!guidance) return undefined
  if (guidance.tier === 'cpu') return tx('settings.resources.hardware.dubbingCpuHint')
  if (guidance.backend === 'mps' || guidance.backend === 'mlx' || typeof guidance.memoryGb !== 'number' || guidance.memoryGb <= 0) return undefined
  const memory = formatMemoryGb(guidance.memoryGb)
  if (guidance.tier === 'tight') return tx('settings.resources.hardware.dubbingTightHint', { memory })
  if (guidance.tier === 'low') return tx('settings.resources.hardware.dubbingLowHint', { memory })
  return undefined
}

/** One-line yt-dlp status: installed version plus whether an update is pending or the install is current. */
export function formatYtDlpStatus(
  info: Pick<YtDlpInfo, 'version' | 'updateAvailable' | 'latestVersion' | 'checked'>,
  tx: TranslateFn,
): string {
  if (!info.version) return tx('settings.resources.ytdlp.notInstalled')
  if (info.updateAvailable && info.latestVersion) {
    return `yt-dlp ${info.version} → ${info.latestVersion}`
  }
  if (info.checked && info.latestVersion) return `yt-dlp ${info.version} · ${tx('settings.resources.ytdlp.latest')}`
  return `yt-dlp ${info.version}`
}

export function formatEnvironmentSubtitle(
  entry: ResourceEntry,
  ytDlp: YtDlpInfo | undefined,
  hardwareGuidance: HardwareGuidance | null | undefined,
  tx: TranslateFn,
): string | undefined {
  if (entry.id === 'youdub.download') {
    if (entry.status === 'preparing') return entry.activity || entry.detail
    if (entry.status === 'failed') return undefined
    const version = ytDlp?.version || entry.variant
    if (!version) return tx('settings.resources.ytdlp.notInstalled')
    return formatYtDlpStatus({ ...ytDlp, version }, tx)
  }
  const raw = entry.detail
  if (entry.id === 'acceleration' && entry.status === 'ready') {
    const guided = formatHardwareGuidance(hardwareGuidance, tx)
    if (guided) return guided
  }
  if (!raw) return undefined
  if (raw === 'Compute venv has not been created yet.') return tx('settings.resources.detail.venvMissing')
  if (raw === 'FFmpeg binary not found.') return tx('settings.resources.detail.ffmpegMissing')
  if (raw.startsWith('Missing packages: ')) {
    return tx('settings.resources.detail.missingPackages', { packages: raw.slice('Missing packages: '.length) })
  }
  if (raw.startsWith('Backend: ')) {
    return tx('settings.resources.detail.backend', { backend: raw.slice('Backend: '.length).toUpperCase() })
  }
  return raw
}

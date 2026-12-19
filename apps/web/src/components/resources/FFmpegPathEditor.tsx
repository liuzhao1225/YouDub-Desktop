import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useText } from '@/lib/i18n'
import type { Request } from '@/plugin/runtime/types'
import type { ResourcesController } from '@/plugin/runtime/workflow-resources'

/** Custom FFmpeg path: saving an empty value falls back to auto-detection. */
export function FFmpegPathEditor({ path, request, controller, busy }: {
  path: string
  request: Request
  controller: ResourcesController
  busy: boolean
}) {
  const tx = useText()
  const [draft, setDraft] = useState(path)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  async function save() {
    setSaving(true)
    setError('')
    try {
      await request('/api/settings', { method: 'PATCH', body: JSON.stringify({ ffmpeg_path: draft.trim() }) })
      controller.check()
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <form className="flex items-center gap-2" onSubmit={(event) => { event.preventDefault(); void save() }}>
        <Input
          aria-label={tx('settings.resources.ffmpeg.path')}
          placeholder={tx('settings.resources.ffmpeg.placeholder')}
          value={draft}
          disabled={saving || busy}
          onChange={(event) => { setDraft(event.target.value); setError('') }}
        />
        <Button type="submit" size="sm" variant="outline" disabled={saving || busy || draft.trim() === path}>
          {tx('settings.save')}
        </Button>
      </form>
      {error && <p role="alert" className="break-words text-xs text-status-danger-fg">{error}</p>}
    </>
  )
}

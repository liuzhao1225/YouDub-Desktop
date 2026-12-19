import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { UploadSlot } from './builtin/media-upload'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

it('rejects SPA HTML fallback responses when loading the sample video', async () => {
  const onChange = vi.fn()
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response('<!doctype html><html></html>', {
      status: 200,
      headers: { 'content-type': 'text/html; charset=utf-8' },
    }),
  )

  render(
    <LanguageProvider>
      <UploadSlot
        slot={{ name: 'video', label: '视频', required: true, acceptedMimeTypes: ['video/*'] }}
        disabled={false}
        alternative={false}
        onChange={onChange}
      />
    </LanguageProvider>,
  )

  await userEvent.setup().click(screen.getByRole('button', { name: '使用黄仁勋采访视频' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('jensen-en.mp4 is unavailable in this build.')
  expect(onChange).not.toHaveBeenCalled()
})

it('accepts binary video responses when loading the sample video', async () => {
  const onChange = vi.fn()
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(new Uint8Array([0, 0, 0, 24]), {
      status: 200,
      headers: { 'content-type': 'video/mp4' },
    }),
  )

  render(
    <LanguageProvider>
      <UploadSlot
        slot={{ name: 'video', label: '视频', required: true, acceptedMimeTypes: ['video/*'] }}
        disabled={false}
        alternative={false}
        onChange={onChange}
      />
    </LanguageProvider>,
  )

  await userEvent.setup().click(screen.getByRole('button', { name: '使用黄仁勋采访视频' }))
  expect(onChange).toHaveBeenCalledTimes(1)
  const file = onChange.mock.calls[0][0] as File
  expect(file.name).toBe('jensen-en.mp4')
  expect(file.type).toBe('video/mp4')
  expect(file.size).toBe(4)
})

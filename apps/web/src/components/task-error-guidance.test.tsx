import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SettingsActionContext } from '@/lib/settings-navigation'
import { LanguageProvider } from '@/test/language-provider'
import { TaskErrorAlert, resolveTaskErrorGuidance, taskErrorSummary } from './task-error-guidance'

afterEach(() => {
  cleanup()
  window.localStorage.clear()
  vi.restoreAllMocks()
})

describe('TaskErrorAlert', () => {
  it('renders actionable cookie setup guidance for YOUTUBE_COOKIES_REQUIRED and hides raw yt-dlp details behind disclosure', async () => {
    const openSettings = vi.fn()
    const rawMsg =
      "DownloadError: ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies for the authentication."

    render(
      <SettingsActionContext.Provider value={openSettings}>
        <LanguageProvider>
          <TaskErrorAlert error={{ code: 'YOUTUBE_COOKIES_REQUIRED', message: rawMsg }} />
        </LanguageProvider>
      </SettingsActionContext.Provider>,
    )

    expect(screen.getByText('YouTube 需要登录验证')).toBeInTheDocument()
    expect(screen.getByText(/导出 cookies\.txt/)).toBeInTheDocument()
    expect(screen.queryByText(/--cookies-from-browser/)).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: '配置 YouTube Cookies' }))
    expect(openSettings).toHaveBeenCalledWith('general', 'youtube-cookies')

    await userEvent.click(screen.getByRole('button', { name: '查看原始错误信息' }))
    expect(screen.getByText(rawMsg)).toBeVisible()
  })

  it('routes a missing-format failure to the resources page or to YouTube cookie settings', async () => {
    const user = userEvent.setup()
    const openSettings = vi.fn()
    const navigate = vi.fn()
    render(
      <SettingsActionContext.Provider value={openSettings}>
        <LanguageProvider>
          <TaskErrorAlert error={{ code: 'DOWNLOAD_NO_FORMATS', message: 'No video formats found!' }} navigate={navigate} />
        </LanguageProvider>
      </SettingsActionContext.Provider>,
    )
    await user.click(screen.getByRole('button', { name: '更新 yt-dlp' }))
    expect(navigate).toHaveBeenCalledWith('/resources')
    await user.click(screen.getByRole('button', { name: '检查 YouTube Cookies' }))
    expect(openSettings).toHaveBeenCalledWith('general', 'youtube-cookies')
  })

  it('keeps generic unknown error messages unchanged', () => {
    render(
      <LanguageProvider>
        <TaskErrorAlert error={{ code: 'FAILED', message: 'Fifth node unavailable' }} />
      </LanguageProvider>,
    )

    expect(screen.getByRole('alert')).toHaveTextContent('Fifth node unavailable')
    expect(screen.queryByRole('button', { name: '查看原始错误信息' })).not.toBeInTheDocument()
  })
})

describe('resolveTaskErrorGuidance', () => {
  const tx = (key: string) => key
  const cookies = { kind: 'settings', tab: 'general', section: 'youtube-cookies' }
  const proxy = { kind: 'settings', tab: 'general', section: 'proxy' }
  const resources = { kind: 'route', path: '/resources' }
  it.each([
    ['expired cookies by code', { code: 'YOUTUBE_COOKIES_EXPIRED', message: 'x' }, 'youtubeCookiesExpired', [cookies]],
    ['cookies required by code', { code: 'YOUTUBE_COOKIES_REQUIRED', message: 'x' }, 'youtubeCookiesRequired', [cookies]],
    ['legacy STAGE_FAILED bot check', { code: 'STAGE_FAILED', message: 'ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies for the authentication.' }, 'youtubeCookiesRequired', [cookies]],
    ['no formats by code', { code: 'DOWNLOAD_NO_FORMATS', message: 'No video formats found!' }, 'downloadNoFormats', [resources, cookies]],
    ['SABR-only STAGE_FAILED', { code: 'STAGE_FAILED', message: 'DownloadError: SABR-only streaming experiment for the current session.' }, 'downloadNoFormats', [resources, cookies]],
    ['network error', { code: 'DOWNLOAD_NETWORK_ERROR', message: 'Unable to download webpage: timed out' }, 'downloadNetwork', [proxy]],
    ['unavailable video', { code: 'STAGE_FAILED', message: 'DownloadError: ERROR: [youtube] aaaaaaaaaaa: This video is unavailable' }, 'videoUnavailable', [proxy]],
    ['image auth', { code: 'IMAGE_AUTH_ERROR', message: '401 Unauthorized' }, 'imageAuth', [{ kind: 'settings', tab: 'llm', section: 'volcengine' }]],
    ['LLM auth', { code: 'llm_auth', message: '401 Unauthorized: invalid API key' }, 'llmAuth', [{ kind: 'settings', tab: 'llm' }]],
    ['LLM quota', { code: 'STAGE_FAILED', message: 'insufficient_quota' }, 'llmQuota', [{ kind: 'settings', tab: 'llm' }]],
  ])('maps %s to its category and exact action targets', (_name, error, category, actions) => {
    expect(resolveTaskErrorGuidance(error, tx)).toMatchObject({ category, actions })
  })

  it('titles recognized failures and passes unrecognized messages through', () => {
    expect(taskErrorSummary({ code: 'STAGE_FAILED', message: "Sign in to confirm you're not a bot" }, tx)).toBe('task.error.youtubeCookiesRequired.title')
    expect(resolveTaskErrorGuidance({ code: 'FAILED', message: 'Fifth node unavailable' }, tx)).toBeNull()
    expect(taskErrorSummary({ code: 'FAILED', message: 'Fifth node unavailable' }, tx)).toBe('Fifth node unavailable')
  })
})

describe('translation connection failures', () => {
  it.each([
    ['LLM_NETWORK_ERROR', 'connection refused', 'llmNetwork'],
    ['llm_network', 'proxy error', 'llmNetwork'],
    ['LLM_REQUEST_FAILED', 'RemoteProtocolError', 'llmNetwork'],
    ['LLM_NETWORK_ERROR', 'Failed translating segment s1: timed out', 'llmNetwork'],
    ['LLM_TIMEOUT', 'ConnectTimeout', 'llmTimeout'],
    ['llm_timeout', 'timed out', 'llmTimeout'],
    ['TRANSLATION_FAILED', 'Failed translating segment s1: connection reset', 'llmNetwork'],
    ['TRANSLATION_FAILED', 'Failed translating segment s1: ConnectTimeout', 'llmNetwork'],
    ['TRANSLATION_FAILED', 'Failed translating segment s1: ReadTimeout', 'llmTimeout'],
    ['TRANSLATION_FAILED', 'Failed translating segment s1: timed out', 'llmTimeout'],
    ['STAGE_FAILED', 'All connection attempts failed', 'llmNetwork'],
    ['DOWNLOAD_NETWORK_ERROR', 'ProxyError: connection reset', 'downloadNetwork'],
    ['LLM_QUOTA_EXCEEDED', 'Too many requests', 'llmQuota'],
  ])('classifies %s with %s', (code, message, category) => {
    expect(resolveTaskErrorGuidance({ code, message }, key => key)?.category).toBe(category)
  })

  it.each([
    ['TRANSLATION_FAILED', 'All connection attempts failed', '无法连接翻译服务'],
    ['LLM_TIMEOUT', 'ReadTimeout', '翻译服务响应超时'],
  ])('links %s to model and proxy settings and keeps diagnostics collapsed', async (code, reason, title) => {
    const openSettings = vi.fn()
    const message = 'Failed translating segment segment-000001 after 3 attempts: ' + reason
    render(
      <SettingsActionContext.Provider value={openSettings}>
        <LanguageProvider><TaskErrorAlert error={{ code, message }} /></LanguageProvider>
      </SettingsActionContext.Provider>,
    )
    expect(screen.getByText(title)).toBeVisible()
    expect(screen.queryByText(message)).not.toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: '打开模型设置' }))
    expect(openSettings).toHaveBeenCalledWith('llm', undefined)
    await user.click(screen.getByRole('button', { name: '检查代理设置' }))
    expect(openSettings).toHaveBeenCalledWith('general', 'proxy')
    await user.click(screen.getByRole('button', { name: '查看原始错误信息' }))
    expect(screen.getByText(message)).toBeVisible()
  })
})

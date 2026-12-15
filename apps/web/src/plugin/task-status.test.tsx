import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import type { TaskView } from './sdk'
import { translateMessage } from '@/locales'
import { taskProgressMessage, TaskProgress, TaskState } from './builtin/task-status'

const task: TaskView = {
  id: 'task', attempt: 1, status: 'running', sourceName: 'video.mp4', createdAt: '2026-10-09T00:00:00Z',
  workflowId: 'test', workflowVersion: '1', config: {}, outputs: [], allowedActions: [],
  steps: [{ id: 'first', label: '前一步', status: 'completed', progress: 1 }, { id: 'current', label: '生成配音', status: 'running', progress: 0.25 }],
}
afterEach(() => { cleanup(); window.localStorage.clear() })

it('labels numerical progress as the current step, while retaining completed step counts', () => {
  render(<LanguageProvider><TaskProgress task={task} /></LanguageProvider>)
  expect(screen.getByText('生成配音 · 25%')).toBeInTheDocument()
  expect(screen.getByText('已完成 1/2 步')).toBeInTheDocument()
  expect(screen.getByRole('progressbar', { name: '生成配音 进度' })).toHaveAttribute('aria-valuenow', '25')
})

it.each([
  ['queued', '排队中'], ['waiting', '等待中'], ['cancelling', '正在取消'],
  ['succeeded', '已完成'], ['failed', '失败'], ['cancelled', '已取消'],
] as const)('keeps %s distinct and never presents an old running step as live progress', (status, label) => {
  render(<LanguageProvider><TaskState status={status} /><TaskProgress task={{ ...task, status }} /></LanguageProvider>)
  expect(screen.getByText(label)).toBeInTheDocument()
  expect(screen.queryByRole('progressbar')).not.toBeInTheDocument()
  expect(screen.queryByText(/25%/)).not.toBeInTheDocument()
  if (['succeeded', 'failed', 'cancelled'].includes(status)) expect(screen.queryByText('生成配音')).not.toBeInTheDocument()
})

it.each([
  ['Done', '已完成', '完了'],
  ['Approved', '已确认', '確認済み'],
  ['Awaiting review', '待确认', '確認待ち'],
  ['Reused', '已复用上次结果', '前回の結果を再利用しました'],
  ['Starting workflow...', '正在启动工作流…', 'ワークフローを開始しています…'],
  ['Continuing workflow...', '正在继续执行工作流…', 'ワークフローを続行しています…'],
  ['Awaiting human review', '等待人工确认', 'ユーザーの確認待ち'],
  ['Completed', '已完成', '完了'],
  ['Resuming task...', '正在恢复任务…', 'タスクを再開しています…'],
  ['Cancelling task...', '正在取消任务…', 'タスクをキャンセルしています…'],
  ['Cancelled', '已取消', 'キャンセル済み'],
  ['Running translate...', '正在执行「翻译」…', '「翻訳」を実行しています…'],
  ['Unmatched source subtitles (2)', '有 2 条译文字幕未匹配到原文，请人工确认', '2 件の翻訳字幕に対応する原文がありません。確認が必要です'],
  ['custom progress', 'custom progress', 'custom progress'],
])('localizes the DAG message %s without changing custom messages', (message, zh, ja) => {
  expect(taskProgressMessage(message, (key, params) => translateMessage('zh', key, params), '翻译')).toBe(zh)
  expect(taskProgressMessage(message, (key, params) => translateMessage('ja', key, params), '翻訳')).toBe(ja)
})

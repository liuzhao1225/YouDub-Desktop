import { TestFeatureProvider, testHost, type TestContext } from './test-bindings'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { type NodeTypeDefinition, type TaskView, type WorkflowDocument } from './sdk'
import { Studio } from './builtin/studio'
import { bindTestComponent } from './test-bindings'

const Page = bindTestComponent(Studio, ['draftStore', 'request', 'navigate', 'useQuery', 'useSlot', 'useWorkflowDocuments', 'useWorkflowResources'])

const baseDefinitions: NodeTypeDefinition[] = [
  {
    type: 'youdub.transcribe',
    version: '1.0.0',
    providerId: 'whisper',
    operation: 'transcribe',
    provider: { id: 'whisper', operations: [] },
    label: '识别',
    category: 'text',
    inputs: [],
    outputs: [],
    defaults: {},
    configSchema: {
      type: 'object',
      properties: {
        sourceLanguage: { type: 'string', enum: ['auto', 'en', 'ja'], 'x-title': '原文语言' },
        initialPrompt: { type: 'string', 'x-title': '识别提示词' },
      },
    },
    ui: { quickFields: ['sourceLanguage'] },
  },
]

const downloadDefinition: NodeTypeDefinition = {
  type: 'youdub.download',
  version: '1',
  label: '下载视频',
  category: 'media',
  providerId: 'youdub.download',
  provider: { id: 'youdub.download', operations: [] },
  operation: 'download',
  inputs: [],
  outputs: [{ name: 'video', kind: 'artifact', schemaId: 'video/mp4/v1', required: true }],
  configSchema: {
    type: 'object',
    properties: {
      proxyPort: { type: 'integer', minimum: 0, maximum: 65535, default: 0, 'x-title': '本机 HTTP 代理端口（0 为直连）' },
    },
  },
  defaults: { proxyPort: 0 },
}

function makeWorkflow(id = 'youdub.subtitles', title = '字幕翻译', inputId = 'video'): WorkflowDocument {
  return {
    format: 'youdub.workflow',
    formatVersion: 1,
    id,
    title,
    inputs: [{ id: inputId, label: '视频', kind: 'artifact', schemaId: 'file/v1', required: true, acceptedMimeTypes: ['video/*'] }],
    outputs: [],
    nodes: [
      { id: 'recognize', label: '第一段识别', type: 'youdub.transcribe', typeVersion: '1.0.0', provider: { id: 'whisper' }, config: { sourceLanguage: 'auto', initialPrompt: 'preserved' }, autoContinue: false },
      { id: 'recognize-second', label: '第二段识别', type: 'youdub.transcribe', typeVersion: '1.0.0', provider: { id: 'whisper' }, config: { sourceLanguage: 'en', initialPrompt: 'second' }, autoContinue: false },
    ],
    edges: [],
    presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  }
}

function createContext(request: (path: string, init?: RequestInit) => Promise<unknown>, push = vi.fn()): TestContext {
  const defaultDoc = makeWorkflow()
  const context = {
    apiClient: {
      request: async (path: string, init?: RequestInit) => {
        if (path.startsWith('/api/workflow-documents?')) {
          return { items: [{ id: defaultDoc.id, revision: 0, origin: 'builtin', document: defaultDoc }] }
        }
        if (path === '/api/node-types') return { items: baseDefinitions }
        if (path.includes('/resources/check')) return { status: 'ready', requirements: [] }
        if (path.includes('/validate')) return { valid: true, diagnostics: [] }
        return request(path, init)
      },
    },
    navigation: { push },
  } as TestContext
  testHost(context)
  return context
}

function mount(request: (path: string, init?: RequestInit) => Promise<unknown>, direct = false) {
  const push = vi.fn()
  const context = direct ? ({ apiClient: { request }, navigation: { push } } as TestContext) : createContext(request, push)
  render(<TestFeatureProvider context={context}><LanguageProvider><Page /></LanguageProvider></TestFeatureProvider>)
  return push
}

afterEach(() => { cleanup(); window.localStorage.clear() })

it('describes local ASR models and submits the selected SenseVoice model with an automatic device', async () => {
  const template = makeWorkflow()
  template.nodes[0].provider.device = 'cuda'
  const [base] = baseDefinitions
  const asrDefinitions: NodeTypeDefinition[] = [
    { ...base, provider: { id: 'whisper', operations: [], label: 'Whisper', models: [{ id: 'large-v3-turbo' }, { id: 'large-v3' }, { id: 'tiny' }] } },
    { ...base, providerId: 'qwen_asr', provider: { id: 'qwen_asr', operations: [], label: 'Qwen3-ASR', models: [{ id: 'Qwen3-ASR-0.6B-hf' }, { id: 'custom-asr' }] } },
    { ...base, providerId: 'sensevoice', provider: { id: 'sensevoice', operations: [], label: 'SenseVoice', models: [{ id: 'SenseVoiceSmall-int8', name: 'SenseVoice Small INT8 (CPU)', devices: ['cpu'] }] } },
  ]
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/workflow-documents?')) return { items: [{ id: template.id, revision: 1, origin: 'builtin', document: template }] }
    if (path === '/api/node-types') return { items: asrDefinitions }
    if (path.includes('/resources/check')) return { status: 'ready', requirements: [] }
    if (path.includes('/validate')) return { valid: true, diagnostics: [] }
    if (path.startsWith('/api/tasks?')) return { items: [] }
    if (path === '/api/tasks' && init?.method === 'POST') throw new Error('Connection interrupted')
    throw new Error(`Unexpected request ${path}`)
  })
  mount(request, true)
  const trigger = await screen.findByLabelText('识别模型')
  expect(trigger).toHaveAttribute('title', '快且准确（推荐）')
  const user = userEvent.setup()
  await user.click(trigger)
  expect(await screen.findByRole('menuitem', { name: /large-v3 / })).toHaveAttribute('title', '准确度最高，体积最大')
  expect(screen.getByRole('menuitem', { name: /tiny/ })).toHaveAttribute('title', '最小最快，适合测试')
  expect(screen.getByRole('menuitem', { name: /Qwen3-ASR-0.6B/ })).toHaveAttribute('title', '轻量快速，中文与中英混合表现优秀（推荐）')
  expect(screen.getByRole('menuitem', { name: /custom-asr/ })).not.toHaveAttribute('title')
  const senseVoiceHint = '离线 CPU 识别 · 普通话、粤语、英语、日语和韩语'
  const senseVoice = screen.getByRole('menuitem', { name: /SenseVoice Small INT8/ })
  expect(senseVoice).toHaveAttribute('title', senseVoiceHint)
  await user.click(senseVoice)
  expect(trigger).toHaveTextContent('SenseVoiceSmall-int8')
  expect(trigger).toHaveAttribute('title', senseVoiceHint)

  const input = screen.getByLabelText('视频 *')
  fireEvent.drop(input.parentElement!, { dataTransfer: { files: [new File(['video'], 'speech.mp4', { type: 'video/mp4' })] } })
  const start = screen.getByRole('button', { name: '开始处理' })
  await waitFor(() => expect(start).toBeEnabled())
  await user.click(start)
  await screen.findByText('Connection interrupted')
  const body = request.mock.calls.find(([path, init]) => path === '/api/tasks' && init?.method === 'POST')![1]!.body as FormData
  const { graphDocument } = JSON.parse(String(body.get('request')))
  expect(graphDocument.nodes[0].provider).toEqual({ id: 'sensevoice', model: 'SenseVoiceSmall-int8', device: 'auto' })
  expect(graphDocument.nodes[1].provider).toEqual({ id: 'whisper' })
})

it('keeps dropped media across workflows and edits only each node’s declared basic settings for this run', async () => {
  const template = makeWorkflow()
  const another = makeWorkflow('another', '另一个工作流', 'renamed-video')
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/workflow-documents?')) return { items: [template, another].map((document) => ({ id: document.id, revision: 1, origin: 'builtin', document })) }
    if (path === '/api/node-types') return { items: baseDefinitions }
    if (path.includes('/resources/check')) return { status: 'ready', requirements: [] }
    if (path.includes('/validate')) return { valid: true, diagnostics: [] }
    if (path.startsWith('/api/tasks?')) return { items: [] }
    if (path === '/api/tasks' && init?.method === 'POST') throw new Error('Connection interrupted')
    throw new Error(`Unexpected request ${path}`)
  })
  mount(request, true)
  await screen.findByText('拖入视频，或点击选择文件')
  const user = userEvent.setup()
  expect(screen.queryByLabelText('识别提示词')).not.toBeInTheDocument()
  const input = screen.getByLabelText('视频 *')
  fireEvent.drop(input.parentElement!, { dataTransfer: { files: [new File(['video'], 'dropped.mp4', { type: 'video/mp4' })] } })
  await user.click(screen.getByLabelText('第一段识别 · 原文语言'))
  await user.click(await screen.findByRole('menuitem', { name: 'ja' }))
  expect(screen.getByLabelText('第二段识别 · 原文语言')).toHaveTextContent('en')
  await user.click(screen.getByLabelText('工作流'))
  await user.click(await screen.findByRole('menuitem', { name: '另一个工作流' }))
  expect(screen.getByText('dropped.mp4')).toBeInTheDocument()
  await user.click(screen.getByLabelText('工作流'))
  await user.click(await screen.findByRole('menuitem', { name: template.title }))
  expect(screen.getByLabelText('第一段识别 · 原文语言')).toHaveTextContent('ja')
  expect(template.nodes[0].config.sourceLanguage).toBe('auto')
  await waitFor(() => expect(screen.getByRole('button', { name: '开始处理' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: '开始处理' }))
  await screen.findByText('Connection interrupted')
  const body = request.mock.calls.find(([path, init]) => path === '/api/tasks' && init?.method === 'POST')![1]!.body as FormData
  const submitted = JSON.parse(String(body.get('request')))
  expect(submitted).toMatchObject({ workflowId: 'youdub.graph', documentRevision: null })
  expect(submitted.graphDocument.nodes[0].config).toEqual({ sourceLanguage: 'ja', initialPrompt: 'preserved' })
  expect(submitted.graphDocument.nodes[1].config.sourceLanguage).toBe('en')
  expect(submitted.graphDocument.nodes[0].autoContinue).toBe(false)
  expect((body.get('input.video') as File).name).toBe('dropped.mp4')
  expect(screen.getByLabelText('工作流')).toBeDisabled()
  expect(screen.getByLabelText('第一段识别 · 原文语言')).toBeDisabled()
})

it('submits declared input slots and keeps workflow and input locked on an uncertain creation until it is explicitly cleared', async () => {
  const firstDoc = makeWorkflow('first', '第一个工作流')
  const secondDoc = makeWorkflow('second', '另一个工作流', 'other-video')
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/workflow-documents?')) return { items: [firstDoc, secondDoc].map((document) => ({ id: document.id, revision: 1, origin: 'builtin', document })) }
    if (path === '/api/node-types') return { items: baseDefinitions }
    if (path.includes('/resources/check')) return { status: 'ready', requirements: [] }
    if (path.includes('/validate')) return { valid: true, diagnostics: [] }
    if (path.startsWith('/api/tasks?')) return { items: [], hasMore: false, limit: 12, offset: 0 }
    if (init?.method === 'DELETE') return undefined
    throw new Error('Connection interrupted')
  })
  mount(request, true)
  const input = await screen.findByLabelText('视频 *')
  const user = userEvent.setup()
  await user.upload(input, new File(['video'], 'input.mp4', { type: 'video/mp4' }))
  await waitFor(() => expect(screen.getByRole('button', { name: '开始处理' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: '开始处理' }))
  await screen.findByText('Connection interrupted')
  const first = request.mock.calls.find(([path, init]) => path === '/api/tasks' && init?.method === 'POST')![1]!.body as FormData
  const firstRequest = JSON.parse(first.get('request') as string)
  expect(firstRequest).toMatchObject({ workflowId: 'youdub.graph', config: {} })
  expect((first.get('input.video') as File).name).toBe('input.mp4')
  expect(screen.getByLabelText('工作流')).toBeDisabled()
  expect(input).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '查询创建结果' }))
  await waitFor(() => expect(request).toHaveBeenCalledWith(`/api/tasks/${firstRequest.id}`, undefined))
  expect(input).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '放弃本次提交并修改' }))
  await waitFor(() => expect(input).toBeEnabled())
  expect(request).toHaveBeenCalledWith(`/api/imports/${firstRequest.id}`, { method: 'DELETE' })
  await waitFor(() => expect(screen.getByRole('button', { name: '工作流' })).toBeEnabled())
  await user.click(screen.getByLabelText('工作流'))
  await user.click(screen.getByRole('menuitem', { name: '另一个工作流' }))
  expect(screen.getByLabelText('工作流')).toHaveTextContent('另一个工作流')
})

it('counts review nodes even while their independent branch is running', async () => {
  const active: TaskView = {
    id: 'review',
    status: 'running',
    attempt: 1,
    sourceName: 'review.mp4',
    createdAt: '2026-10-09T01:00:00Z',
    workflowId: 'youdub.graph',
    workflowVersion: '1',
    config: {},
    outputs: [],
    allowedActions: [],
    steps: [
      { id: 'translate', label: '翻译', status: 'awaiting_review', progress: 1 },
      { id: 'audio', label: '生成配音', status: 'running', progress: 0.5 },
    ],
  }
  mount(vi.fn(async () => ({ items: [active], hasMore: false })))
  const review = await screen.findByRole('link', { name: '1 个节点待确认' })
  expect(review).toHaveAttribute('href', '/tasks/review/nodes/translate')
  expect(screen.getByRole('link', { name: '1 个任务正在处理' })).toBeInTheDocument()
  expect(screen.getByRole('progressbar', { name: '生成配音 进度' })).toHaveAttribute('aria-valuenow', '50')
})

it('runs straight through for an auto-continue template and the review-mode pill toggles manual review on reviewable nodes', async () => {
  const template = makeWorkflow()
  template.nodes.forEach((node) => { node.autoContinue = true })
  const definitions = [{ ...baseDefinitions[0], corrections: { outputPorts: ['transcript'], schemaIds: [] } }]
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/workflow-documents?')) return { items: [{ id: template.id, revision: 1, origin: 'builtin', document: template }] }
    if (path === '/api/node-types') return { items: definitions }
    if (path.includes('/resources/check')) return { status: 'ready', requirements: [] }
    if (path.includes('/validate')) return { valid: true, diagnostics: [] }
    if (path.startsWith('/api/tasks?')) return { items: [] }
    if (path === '/api/tasks' && init?.method === 'POST') throw new Error('Connection interrupted')
    throw new Error(`Unexpected request ${path}`)
  })
  mount(request, true)
  await screen.findByText('拖入视频，或点击选择文件')
  const user = userEvent.setup()
  const pill = await screen.findByLabelText('校对模式')
  expect(pill).toHaveTextContent('自动完成')
  await user.click(pill)
  await user.click(await screen.findByRole('menuitem', { name: '人工校对' }))
  expect(screen.getByLabelText('校对模式')).toHaveTextContent('人工校对')
  await user.click(screen.getByLabelText('校对模式'))
  await user.click(await screen.findByRole('menuitem', { name: '自动完成' }))
  expect(screen.getByLabelText('校对模式')).toHaveTextContent('自动完成')
  await user.click(screen.getByLabelText('校对模式'))
  await user.click(await screen.findByRole('menuitem', { name: '人工校对' }))
  fireEvent.drop(screen.getByLabelText('视频 *').parentElement!, { dataTransfer: { files: [new File(['video'], 'clip.mp4', { type: 'video/mp4' })] } })
  await waitFor(() => expect(screen.getByRole('button', { name: '开始处理' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: '开始处理' }))
  await screen.findByText('Connection interrupted')
  const body = request.mock.calls.find(([path, init]) => path === '/api/tasks' && init?.method === 'POST')![1]!.body as FormData
  const submitted = JSON.parse(String(body.get('request')))
  expect(submitted.graphDocument.nodes.map((node: { autoContinue: boolean }) => node.autoContinue)).toEqual([false, false])
  expect(template.nodes.every((node) => node.autoContinue)).toBe(true)
})

it('keeps active tasks separate from recent results and links to their detail pages', async () => {
  const task = (id: string, status: TaskView['status']): TaskView => ({
    id,
    status,
    attempt: 1,
    sourceName: `${id}.mp4`,
    createdAt: '2026-10-09T01:00:00Z',
    workflowId: 'youdub.graph',
    workflowVersion: '1.0.0',
    config: {},
    steps: [],
    outputs: [],
    allowedActions: [],
    cover: { url: `/cover/${id}.jpg` },
  })
  const items = [task('running', 'running'), task('completed', 'succeeded'), task('failed', 'failed'), task('cancelling', 'cancelling')]
  items[0].steps = [{ id: 'synthesize', label: '生成配音', status: 'running', progress: null }, { id: 'export', label: '导出', status: 'pending', progress: null }]
  const push = mount(vi.fn(async () => ({ items, hasMore: false, limit: 12, offset: 0 })))
  const active = await screen.findByRole('region', { name: '进行中' })
  const recent = screen.getByRole('region', { name: '最近任务' })
  expect(active).toHaveTextContent('running.mp4')
  expect(active).toHaveTextContent('cancelling.mp4')
  expect(active).not.toHaveTextContent('completed.mp4')
  expect(active).toHaveTextContent('生成配音')
  expect(active).toHaveTextContent('已完成 0/2 步')
  expect(active.querySelector('img')).toHaveAttribute('src', '/cover/running.jpg')
  expect(active.querySelector('progress')).toBeNull()
  expect(recent).toHaveTextContent('completed.mp4')
  expect(recent).toHaveTextContent('failed.mp4')
  expect(recent).not.toHaveTextContent('running.mp4')
  expect(recent.querySelector('img')).toHaveAttribute('src', '/cover/completed.jpg')
  await userEvent.setup().click(screen.getByRole('link', { name: /completed.mp4/ }))
  expect(push).toHaveBeenCalledWith('/tasks/completed')
})

it('places the link first, switches between sources and submits a canonical URL without a file', async () => {
  const doc = makeWorkflow()
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/workflow-documents?')) return { items: [{ id: doc.id, revision: 1, origin: 'builtin', document: doc }] }
    if (path === '/api/node-types') return { items: [...baseDefinitions, downloadDefinition] }
    if (path.includes('/resources/check')) return { status: 'ready', requirements: [] }
    if (path.includes('/validate')) return { valid: true, diagnostics: [] }
    if (init?.method === 'POST') return { id: 'download' }
    return { items: [], hasMore: false, limit: 12, offset: 0 }
  })
  const push = mount(request, true)
  const user = userEvent.setup()
  const link = await screen.findByLabelText('视频链接')
  const file = screen.getByLabelText('视频 *') as HTMLInputElement
  expect(link.compareDocumentPosition(file) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.getByRole('button', { name: '开始处理' })).toBeDisabled()
  await user.upload(file, new File(['video'], 'clip.mp4', { type: 'video/mp4' }))
  await user.type(link, 'https://youtu.be/jNQXAC9IVRw')
  expect(file.files).toHaveLength(0)
  expect(screen.queryByText('clip.mp4')).not.toBeInTheDocument()
  await user.upload(file, new File(['video'], 'clip.mp4', { type: 'video/mp4' }))
  expect(link).toHaveValue('')
  await user.type(link, 'http://127.0.0.1/secret')
  await user.tab()
  expect(screen.getByRole('button', { name: '开始处理' })).toBeDisabled()
  expect(screen.getByText('仅支持 YouTube 和 Bilibili 视频链接')).toBeInTheDocument()
  await user.clear(link)
  await user.type(link, 'https://youtu.be/jNQXAC9IVRw')
  const proxy = screen.getByRole('spinbutton', { name: '本机 HTTP 代理端口（0 为直连）' })
  fireEvent.change(proxy, { target: { value: '7897' } })
  await user.click(screen.getByRole('button', { name: '下载并处理' }))
  await waitFor(() => expect(push).toHaveBeenCalledWith('/tasks/download'))
  const body = request.mock.calls.find(([path, init]) => path === '/api/tasks' && init?.method === 'POST')![1]!.body as FormData
  const submitted = JSON.parse(body.get('request') as string)
  expect(submitted.nodeRuntimeInputs['source-download']).toEqual({ url: 'https://www.youtube.com/watch?v=jNQXAC9IVRw' })
  expect(submitted.graphDocument.nodes[0].config.proxyPort).toBe(7897)
  expect(body.has('input.video')).toBe(false)
})

it('retains a submission across a route unmount and does not navigate from its late response', async () => {
  let finish!: (task: { id: string }) => void
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/tasks?')) return { items: [] }
    if (path === '/api/tasks' && init?.method === 'POST') return new Promise<{ id: string }>(resolve => { finish = resolve })
    throw new Error('Unexpected request ' + path)
  })
  const push = vi.fn()
  const context = createContext(request, push)
  const show = () => render(<TestFeatureProvider context={context}><LanguageProvider><Page /></LanguageProvider></TestFeatureProvider>)
  const first = show(), user = userEvent.setup()
  const input = await screen.findByLabelText('视频 *')
  await user.upload(input, new File(['data'], 'pending.mp4', { type: 'video/mp4' }))
  await waitFor(() => expect(screen.getByRole('button', { name: '开始处理' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: '开始处理' }))
  await waitFor(() => expect(finish).toBeDefined())
  first.unmount()
  await act(async () => finish({ id: 'created-while-away' }))
  expect(push).not.toHaveBeenCalled()
  show()
  expect(await screen.findByText('pending.mp4')).toBeInTheDocument()
  expect(screen.getByLabelText('视频 *')).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '查询创建结果' }))
  expect(push).toHaveBeenCalledWith('/tasks/created-while-away')
  expect(request.mock.calls.filter(([path, init]) => path === '/api/tasks' && init?.method === 'POST')).toHaveLength(1)
})

const draftDefinitions: NodeTypeDefinition[] = [
  {
    type: 'test.process', version: '1', providerId: 'test', operation: 'process', label: '处理', category: 'media',
    provider: { id: 'test', operations: [] }, inputs: [], outputs: [], configSchema: {}, defaults: {},
    runtimeInputSchema: { type: 'object', properties: { note: { type: 'string', 'x-title': '运行备注' } } },
  },
  {
    type: 'test.text', version: '1', providerId: 'test', operation: 'text', label: '文本处理', category: 'text',
    provider: { id: 'test', operations: [] }, inputs: [], outputs: [], configSchema: {}, defaults: {},
  },
  downloadDefinition,
]

function draftGraph(id: string, title: string, input: WorkflowDocument['inputs'][number], node: { id: string; type: string }): WorkflowDocument {
  return {
    format: 'youdub.workflow', formatVersion: 1, id, title, inputs: [input],
    nodes: [{ ...node, typeVersion: '1', provider: { id: 'test' }, config: {}, autoContinue: true }],
    edges: [], outputs: [], presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  }
}

function mountDrafts() {
  const documents = [
    draftGraph('first', '第一个工作流', { id: 'document', label: '文档', kind: 'artifact', schemaId: 'text/plain/v1', required: true, acceptedMimeTypes: ['text/plain'], maxBytes: 100 }, { id: 'text-node', type: 'test.text' }),
    draftGraph('second', '第二个工作流', { id: 'video', label: '视频', kind: 'artifact', schemaId: 'video/mp4/v1', required: true, acceptedMimeTypes: ['video/*'], maxBytes: 100 }, { id: 'process', type: 'test.process' }),
  ]
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith('/api/workflow-documents?')) return { items: documents.map(document => ({ id: document.id, revision: 1, origin: 'builtin', document })) }
    if (path === '/api/node-types') return { items: draftDefinitions }
    if (path.endsWith('/resources/check')) return { status: 'ready', requirements: [] }
    if (path.endsWith('/validate')) return { valid: true, diagnostics: [] }
    if (path.startsWith('/api/tasks?')) return { items: [] }
    if (path === '/api/tasks' && init?.method === 'POST') throw new Error('Connection interrupted')
    if (path.startsWith('/api/imports/') && init?.method === 'DELETE') return undefined
    throw new Error(`Unexpected request ${path}`)
  })
  const context = {
    apiClient: { request }, navigation: { push: vi.fn() },
    slots: { subscribe: () => () => {}, getSnapshot: () => 0, list: () => [] },
    effect: (effect: () => unknown) => effect(),
  } as unknown as TestContext
  const page = <TestFeatureProvider context={context}><LanguageProvider><Page /></LanguageProvider></TestFeatureProvider>
  const view = render(page)
  return { request, user: userEvent.setup(), revisit: () => { view.rerender(<div>设置</div>); view.rerender(page) } }
}

async function selectWorkflow(user: ReturnType<typeof userEvent.setup>, title: string) {
  await user.click(screen.getByRole('button', { name: '工作流' }))
  await user.click(await screen.findByRole('menuitem', { name: title }))
}

it('retains the workflow, File and node runtime options after visiting settings and submits them', async () => {
  const { request, user, revisit } = mountDrafts()
  await screen.findByLabelText('文档 *')
  await selectWorkflow(user, '第二个工作流')
  const file = new File(['video'], 'settings-return.mp4', { type: 'video/mp4' })
  await user.upload(screen.getByLabelText('视频 *'), file)
  await user.type(screen.getByLabelText('运行备注'), '设置返回保留')
  revisit()
  expect(await screen.findByText('settings-return.mp4')).toBeVisible()
  expect(screen.getByRole('button', { name: '工作流' })).toHaveTextContent('第二个工作流')
  expect(screen.getByLabelText('运行备注')).toHaveValue('设置返回保留')
  await selectWorkflow(user, '第一个工作流')
  expect(screen.queryByText('settings-return.mp4')).not.toBeInTheDocument()
  expect(screen.queryByLabelText('运行备注')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '开始处理' })).toBeDisabled()
  await selectWorkflow(user, '第二个工作流')
  expect(screen.getByLabelText('运行备注')).toHaveValue('设置返回保留')
  await waitFor(() => expect(screen.getByRole('button', { name: '开始处理' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: '开始处理' }))
  await screen.findByText('Connection interrupted')
  const body = request.mock.calls.find(([path]) => path === '/api/tasks')![1]!.body as FormData
  expect(body.get('input.video')).toBe(file)
  expect(JSON.parse(String(body.get('request')))).toMatchObject({ graphDocument: { id: 'second' }, nodeRuntimeInputs: { process: { note: '设置返回保留' } } })
})

it('stops inactive graph resource checks, preserves its URL and reuses the completed check on return', async () => {
  const { request, user } = mountDrafts()
  await screen.findByLabelText('文档 *')
  await selectWorkflow(user, '第二个工作流')
  fireEvent.change(screen.getByLabelText('视频链接'), { target: { value: 'https://youtu.be/abcdefghijk' } })
  await waitFor(() => expect(screen.getByRole('button', { name: '下载并处理' })).toBeEnabled())
  const checks = () => request.mock.calls.filter(([path]) => path.endsWith('/resources/check'))
  const signal = checks().at(-1)![1]!.signal!
  expect(signal.aborted).toBe(false)
  await selectWorkflow(user, '第一个工作流')
  await waitFor(() => expect(signal.aborted).toBe(true))
  const countWhileHidden = checks().length
  await user.upload(screen.getByLabelText('文档 *'), new File(['text'], 'document.txt', { type: 'text/plain' }))
  await waitFor(() => expect(screen.getByRole('button', { name: '开始处理' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: '开始处理' }))
  await screen.findByText('Connection interrupted')
  expect(screen.queryByRole('button', { name: '下载并处理' })).not.toBeInTheDocument()
  expect(checks()).toHaveLength(countWhileHidden)
  await user.click(screen.getByRole('button', { name: '放弃本次提交并修改' }))
  await waitFor(() => expect(screen.getByRole('button', { name: '工作流' })).toBeEnabled())
  await selectWorkflow(user, '第二个工作流')
  expect(screen.getByLabelText('视频链接')).toHaveValue('https://youtu.be/abcdefghijk')
  await waitFor(() => expect(screen.getByRole('button', { name: '下载并处理' })).toBeEnabled())
  expect(checks()).toHaveLength(countWhileHidden)
  expect(JSON.parse(String(checks().at(-1)![1]!.body)).document.id).toBe('second')
})

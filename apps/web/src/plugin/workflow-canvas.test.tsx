import { createRef, useEffect, useRef } from 'react'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { useI18n } from '@/lib/i18n'
import type { NodeTypeDefinition, TaskStep, WorkflowDocument } from './contracts'
import { createNode, WorkflowCanvas } from './builtin/workflow-canvas'
const subtitlesTemplate: WorkflowDocument = {
  format: 'youdub.workflow',
  formatVersion: 1,
  id: 'youdub.subtitles',
  title: '字幕翻译',
  inputs: [{ id: 'video', label: '视频', kind: 'artifact', schemaId: 'file/v1', required: true, acceptedMimeTypes: ['video/*'] }],
  outputs: [
    { id: 'source-subtitles', label: '原文字幕', kind: 'artifact', schemaId: 'application/x-subrip/v1', required: true, source: { nodeId: 'export', portId: 'source-subtitles' } },
    { id: 'translated-subtitles', label: '译文字幕', kind: 'artifact', schemaId: 'application/x-subrip/v1', required: true, source: { nodeId: 'export', portId: 'translated-subtitles' } },
  ],
  nodes: [],
  edges: [],
  presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
}

const flow = vi.hoisted(() => ({
  screenToFlowPosition: vi.fn(() => ({ x: 1200, y: -300 })),
  fitView: vi.fn<(options?: object) => Promise<boolean>>(async () => true), setViewport: vi.fn(async () => true),
  getNodesBounds: vi.fn(() => ({ x: -320, y: 0, width: 2000, height: 400 })),
  getViewport: vi.fn(() => ({ x: -500, y: 30, zoom: 0.75 })),
}))
const flowProps = vi.hoisted(() => ({ current: {} as Record<string, any> }))
vi.mock('@xyflow/react', () => ({
  Position: { Left: 'left', Right: 'right' }, Background: () => null,
  Handle: ({ type, id, 'aria-label': label, 'data-port-type': portType }: { type: string; id: string; 'aria-label': string; 'data-port-type': string }) => <span data-testid={`handle:${type}:${id}`} aria-label={label} data-port-type={portType} />,
  Controls: ({ fitViewOptions }: { fitViewOptions: object }) => <button onClick={() => flow.fitView(fitViewOptions)}>适应画布</button>,
  ReactFlow: (props: { nodes: { id: string; type: string; data: unknown; position: { x: number; y: number } }[]; nodeTypes: Record<string, React.ComponentType<Record<string, unknown>>>; onInit(value: unknown): void; children?: React.ReactNode }) => {
    const { nodes, nodeTypes, onInit, children } = props
    flowProps.current = props
    const initialize = useRef(onInit)
    useEffect(() => { initialize.current(flow) }, [])
    return <div className="react-flow__pane" data-testid="pane">{nodes.map((node) => { const Node = nodeTypes[node.type]; return <div key={node.id} className="react-flow__node" data-testid={node.id} data-position={JSON.stringify(node.position)}><Node data={node.data} /></div> })}{children}</div>
  },
}))
const type: NodeTypeDefinition = { type: 'test.node', version: '1', providerId: 'test', operation: 'test', label: '测试节点', category: 'test', provider: { id: 'test', operations: [] }, inputs: [], outputs: [], configSchema: { type: 'object', properties: { language: { type: 'string', title: '语言', enum: ['zh', 'en'] } } }, defaults: { language: 'zh' }, ui: { quickFields: ['language'] } }
function graph(): WorkflowDocument { return { format: 'youdub.workflow', formatVersion: 1, id: 'graph', title: 'Graph', nodes: ['a', 'b', 'c'].map((id) => ({ id, type: type.type, typeVersion: '1', provider: { id: 'test' }, config: { language: 'zh' }, autoContinue: id === 'c' })), inputs: [], outputs: [], edges: [], presentation: { positions: {}, viewport: { x: -600, y: 50, zoom: 0.5 } } } }
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.restoreAllMocks(); window.localStorage.clear() })

it('new local nodes use automatic devices and remote nodes retain remote execution', () => {
  for (const devices of [['cpu'], ['cpu', 'cuda:0'], ['mps', 'cpu']]) {
    const definition = { ...type, provider: { ...type.provider, execution: 'local' as const, models: [{ id: 'model', devices }] } }
    expect(createNode(definition).provider).toEqual({ id: type.providerId, model: 'model', device: 'auto' })
    expect(createNode({ ...definition, provider: { ...definition.provider, execution: 'remote' } }).provider.device).toBe('remote')
  }
})

it('updates built-in canvas ports when switching languages without rewriting the workflow', async () => {
  const document = { ...structuredClone(subtitlesTemplate), id: 'youdub.subtitles', title: '字幕翻译', nodes: [], edges: [] } as WorkflowDocument
  const change = vi.fn()
  function LanguageSwitch() {
    const { setLanguage } = useI18n()
    return <><button onClick={() => setLanguage('ja')}>日本語</button><button onClick={() => setLanguage('en')}>English</button></>
  }
  render(<LanguageProvider><LanguageSwitch /><WorkflowCanvas document={document} types={[]} onChange={change} onOpen={() => {}} /></LanguageProvider>)
  const user = userEvent.setup()
  await user.click(screen.getByRole('button', { name: '日本語' }))
  expect(screen.getByTestId('$inputs')).toHaveTextContent('動画')
  expect(screen.getByTestId('$outputs')).toHaveTextContent('原文字幕')
  expect(screen.getByTestId('$outputs')).toHaveTextContent('翻訳字幕')
  await user.click(screen.getByRole('button', { name: 'English' }))
  expect(screen.getByTestId('$inputs')).toHaveTextContent('Video')
  expect(screen.getByTestId('$outputs')).toHaveTextContent('Original subtitles')
  expect(screen.getByTestId('$outputs')).toHaveTextContent('Translated subtitles')
  expect(document.inputs[0].label).toBe('视频')
  expect(change).not.toHaveBeenCalled()
})

it('places clicked nodes using the current viewport and preserves the graph', async () => {
  const document = graph(), change = vi.fn(), selected = vi.fn()
  const add = createRef<((type: NodeTypeDefinition) => void) | null>()
  render(<LanguageProvider><WorkflowCanvas document={document} types={[type]} addNodeRef={add} onChange={change} onSelect={selected} onOpen={() => {}} fitOnLoad /></LanguageProvider>)
  expect(flow.fitView).toHaveBeenCalledWith({ padding: 0.12, minZoom: 0.75, maxZoom: 1 })
  act(() => add.current!(type))
  expect(flow.screenToFlowPosition).toHaveBeenCalledOnce()
  const next = change.mock.calls[0][0] as WorkflowDocument
  const added = next.nodes.at(-1)!
  expect(next.presentation.positions[added.id]).toEqual({ x: 1200, y: -300 })
  expect(next.nodes).toHaveLength(document.nodes.length + 1)
  expect(selected).toHaveBeenCalledWith(added.id)
  expect(document.nodes).toHaveLength(3)
})

it('shows a review action on every waiting node and read-only result actions elsewhere', async () => {
  const open = vi.fn(), steps: TaskStep[] = [{ id: 'a', label: 'A', status: 'awaiting_review', progress: 1, message: '正在提取原始音频' }, { id: 'b', label: 'B', status: 'awaiting_review', progress: 1 }, { id: 'c', label: 'C', status: 'completed', progress: 1 }]
  const { container } = render(<LanguageProvider><WorkflowCanvas document={graph()} types={[type]} steps={steps} readOnly onOpen={open} /></LanguageProvider>)
  expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
  expect(document.querySelector('[aria-haspopup="menu"]')).not.toBeInTheDocument()
  expect(screen.getAllByRole('button', { name: '确认结果' })).toHaveLength(2)
  expect(screen.getAllByRole('button', { name: '查看结果' })).toHaveLength(1)
  expect(container.querySelectorAll('.workflow-node-review')).toHaveLength(2)
  expect(screen.queryByText('正在提取原始音频')).not.toBeInTheDocument()
  expect(screen.getAllByText('人工确认')).toHaveLength(2)
  expect(screen.queryByText('需确认结果')).not.toBeInTheDocument()
  await userEvent.setup().click(screen.getAllByRole('button', { name: '确认结果' })[1])
  expect(open).toHaveBeenCalledWith('b')
})

it('preserves a draft viewport and locks edit controls during submission', () => {
  const add = createRef<((type: NodeTypeDefinition) => void) | null>()
  render(<LanguageProvider><WorkflowCanvas document={graph()} types={[type]} addNodeRef={add} disabled fitOnLoad={false} onOpen={() => {}} /></LanguageProvider>)
  expect(flow.fitView).not.toHaveBeenCalled()
  expect(add.current).toBeNull()
  screen.getAllByRole('checkbox').forEach((input) => expect(input).toBeDisabled())
  screen.getAllByRole('button', { name: '完整设置' }).forEach((button) => expect(button).toBeDisabled())
})

it('positions boundary cards around the actual parallel layout without empty input cards', () => {
  const document = graph()
  document.presentation.positions = { a: { x: 0, y: -180 }, b: { x: 0, y: 440 }, c: { x: 330, y: 130 } }
  document.outputs = [{ id: 'result', label: '结果', kind: 'artifact', schemaId: 'file/v1', required: true, source: { nodeId: 'c', portId: 'file' } }]
  const { rerender } = render(<LanguageProvider><WorkflowCanvas document={document} types={[type]} onOpen={() => {}} /></LanguageProvider>)
  expect(screen.queryByTestId('$inputs')).not.toBeInTheDocument()
  expect(screen.getByTestId('$outputs')).toHaveAttribute('data-position', JSON.stringify({ x: 650, y: 130 }))
  expect(document.presentation.positions.$outputs).toBeUndefined()
  const withInputs = { ...document, inputs: [{ id: 'source', label: '素材', kind: 'artifact' as const, schemaId: 'file/v1', required: true, acceptedMimeTypes: [], maxBytes: 100 }] }
  rerender(<LanguageProvider><WorkflowCanvas document={withInputs} types={[type]} onOpen={() => {}} /></LanguageProvider>)
  expect(screen.getByTestId('$inputs')).toHaveAttribute('data-position', JSON.stringify({ x: -320, y: 130 }))
  rerender(<LanguageProvider><WorkflowCanvas document={{ ...withInputs, presentation: { ...document.presentation, positions: { ...document.presentation.positions, $outputs: { x: 700, y: 200 } } } }} types={[type]} onOpen={() => {}} /></LanguageProvider>)
  expect(screen.getByTestId('$outputs')).toHaveAttribute('data-position', JSON.stringify({ x: 700, y: 200 }))
})

it('opens unfinished nodes without promising results', async () => {
  const open = vi.fn(), steps: TaskStep[] = [{ id: 'a', label: 'A', status: 'pending', progress: 0 }, { id: 'b', label: 'B', status: 'running', progress: 0.2 }]
  render(<LanguageProvider><WorkflowCanvas document={graph()} types={[type]} steps={steps} readOnly onOpen={open} /></LanguageProvider>)
  expect(screen.queryByRole('button', { name: '查看结果' })).not.toBeInTheDocument()
  expect(screen.getAllByRole('button', { name: '查看节点' })).toHaveLength(3)
  await userEvent.setup().click(screen.getAllByRole('button', { name: '查看节点' })[0])
  expect(open).toHaveBeenCalledWith('a')
})

it('keeps the initial long graph readable at its start while manual fit can show all nodes', async () => {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1000)
  render(<LanguageProvider><WorkflowCanvas document={graph()} types={[type]} fitOnLoad onOpen={() => {}} /></LanguageProvider>)
  await waitFor(() => expect(flow.setViewport).toHaveBeenCalledWith({ x: 272, y: 30, zoom: 0.75 }))
  expect(flow.fitView).toHaveBeenCalledOnce()
  await userEvent.setup().click(screen.getByRole('button', { name: '适应画布' }))
  expect(flow.fitView).toHaveBeenLastCalledWith({ padding: 0.12, maxZoom: 1 })
})


it('keeps saved task labels and unique output ports when a node plugin is unavailable', () => {
  const document = graph()
  document.edges = [
    { id: 'ab', source: { nodeId: 'a', portId: 'translation' }, target: { nodeId: 'b', portId: 'text' } },
    { id: 'ac', source: { nodeId: 'a', portId: 'translation' }, target: { nodeId: 'c', portId: 'text' } },
  ]
  const steps: TaskStep[] = [
    { id: 'a', label: { default: 'Translate', translations: { zh: '翻译' } }, status: 'completed', progress: 1, message: '正在翻译' },
    { id: 'b', label: '处理', status: 'waiting', progress: 0, message: '等待服务响应' },
  ]
  render(<LanguageProvider><WorkflowCanvas document={document} types={[]} steps={steps} readOnly onOpen={() => {}} /></LanguageProvider>)
  expect(screen.getByText('翻译')).toBeInTheDocument()
  expect(screen.getAllByText('缺少节点插件')).toHaveLength(3)
  expect(screen.getAllByText('translation')).toHaveLength(1)
  expect(screen.queryByText('正在翻译')).not.toBeInTheDocument()
  expect(screen.getByText('等待服务响应')).toBeInTheDocument()
})

function portNode(type: string, providerId: string, label: string, providerLabel: string, inputs: NodeTypeDefinition['inputs'], outputs: NodeTypeDefinition['outputs']): NodeTypeDefinition {
  return { type, version: '1', providerId, operation: type, label, category: 'test', provider: { id: providerId, label: providerLabel, operations: [] }, inputs, outputs, configSchema: {}, defaults: {} }
}
const transcribe = portNode('speech.transcribe', 'whisper', '语音识别', 'Whisper', [{ id: 'audio', label: '音频', kind: 'artifact', acceptedSchemaIds: ['audio/wav/v1'], required: true }], [{ name: 'transcript', label: '转写', kind: 'json', schemaId: 'youdub.transcript/v1', required: true }])
const translateA = portNode('text.translate', 'openai', '文本翻译', 'OpenAI', [{ id: 'transcript', label: '原文', kind: 'json', acceptedSchemaIds: ['youdub.transcript/v1'], required: true }], [{ name: 'translation', label: '译文', kind: 'json', schemaId: 'youdub.translation/v1', required: true }])
const translateB = { ...translateA, providerId: 'deepseek', provider: { id: 'deepseek', label: 'DeepSeek', operations: [] } }
const translateLegacy = { ...translateA, providerId: 'legacy', provider: { id: 'legacy', label: '旧翻译', operations: [], legacy: true } }
const align = portNode('subtitles.align', 'align', '字幕对齐', 'Align', [{ id: 'transcript', label: '文稿', kind: 'json', acceptedSchemaIds: ['youdub.transcript/v1'], required: true }], [{ name: 'subtitles', label: '字幕', kind: 'artifact', schemaId: 'application/x-subrip/v1', required: true }])
const separate = portNode('audio.separate', 'demucs', '人声分离', 'Demucs', [{ id: 'video', label: '视频', kind: 'artifact', acceptedSchemaIds: ['file/v1', 'video/mp4/v1'], required: true }], [{ name: 'vocals', label: '人声', kind: 'artifact', schemaId: 'audio/wav/v1', required: true }])
const portTypes = [transcribe, translateA, translateB, translateLegacy, align, separate]
function portGraph(): WorkflowDocument {
  return {
    format: 'youdub.workflow', formatVersion: 1, id: 'ports', title: 'Ports',
    inputs: [{ id: 'video', label: '视频', kind: 'artifact', schemaId: 'file/v1', required: true, acceptedMimeTypes: ['video/*'] }],
    outputs: [{ id: 'srt', label: '字幕文件', kind: 'artifact', schemaId: 'application/x-subrip/v1', required: true, source: { nodeId: 's', portId: 'subtitles' } }],
    nodes: [
      { id: 't', type: transcribe.type, typeVersion: '1', provider: { id: 'whisper' }, config: {}, autoContinue: true },
      { id: 's', type: align.type, typeVersion: '1', provider: { id: 'align' }, config: {}, autoContinue: true },
    ],
    edges: [{ id: 'ts', source: { nodeId: 't', portId: 'transcript' }, target: { nodeId: 's', portId: 'transcript' } }],
    presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  }
}
function renderPorts(document = portGraph(), props: { readOnly?: boolean } = {}) {
  const change = vi.fn(), select = vi.fn()
  render(<LanguageProvider><WorkflowCanvas document={document} types={portTypes} onChange={change} onSelect={select} onOpen={() => {}} {...props} /></LanguageProvider>)
  return { change, select }
}
function dragToPane(origin: { nodeId: string; handleId: string; handleType: 'source' | 'target' }, target: Element = screen.getByTestId('pane')) {
  act(() => flowProps.current.onConnectStart(new MouseEvent('mousedown'), origin))
  const release = new MouseEvent('mouseup', { clientX: 300, clientY: 200 })
  Object.defineProperty(release, 'target', { value: target })
  act(() => flowProps.current.onConnectEnd(release, { isValid: null, toNode: null }))
}

it('colors handles and edges by the data type of their port', () => {
  renderPorts()
  expect(screen.getByTestId('handle:source:transcript')).toHaveAttribute('data-port-type', 'transcript')
  expect(screen.getByTestId('handle:target:audio')).toHaveAttribute('data-port-type', 'audio')
  expect(screen.getByTestId('handle:source:subtitles')).toHaveAttribute('data-port-type', 'subtitles')
  expect(screen.getByTestId('handle:source:video')).toHaveAttribute('data-port-type', 'video')
  expect(screen.getByTestId('handle:target:srt')).toHaveAttribute('data-port-type', 'subtitles')
  expect(screen.getByTestId('handle:source:transcript')).toHaveAttribute('aria-label', '语音识别 转写')
  expect(screen.getByTestId('t')).toHaveTextContent('音频 *')
  expect(flowProps.current.edges.map((edge: { id: string; style: Record<string, string> }) => [edge.id, edge.style['--xy-edge-stroke']])).toEqual([
    ['ts', 'var(--workflow-port-transcript)'], ['output:srt', 'var(--workflow-port-subtitles)'],
  ])
})

it('opens compatible nodes for a wire released on the canvas, filters them and connects the chosen node', async () => {
  const { change, select } = renderPorts()
  dragToPane({ nodeId: 't', handleId: 'transcript', handleType: 'source' })
  const dialog = screen.getByRole('dialog', { name: '推荐节点' })
  expect(dialog).toHaveTextContent('转写文稿')
  expect(screen.getByRole('combobox', { name: '搜索节点' })).toHaveFocus()
  expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['文本翻译OpenAI连接到 原文', '文本翻译DeepSeek连接到 原文', '字幕对齐连接到 文稿'])
  const user = userEvent.setup()
  await user.keyboard('deepseek')
  expect(screen.getAllByRole('option')).toHaveLength(1)
  await user.keyboard('{Enter}')
  const next = change.mock.calls[0][0] as WorkflowDocument
  const added = next.nodes.at(-1)!
  expect(added).toMatchObject({ type: 'text.translate', provider: { id: 'deepseek' } })
  expect(next.presentation.positions[added.id]).toEqual({ x: 1200, y: -300 })
  expect(next.edges.at(-1)).toMatchObject({ source: { nodeId: 't', portId: 'transcript' }, target: { nodeId: added.id, portId: 'transcript' } })
  expect(Object.keys(next.edges.at(-1)!.source)).toEqual(['nodeId', 'portId'])
  expect(select).toHaveBeenCalledWith(added.id)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
})

it('connects a new upstream node when the wire starts from an input', async () => {
  const { change } = renderPorts()
  dragToPane({ nodeId: 't', handleId: 'audio', handleType: 'target' })
  expect(screen.getByRole('dialog', { name: '推荐节点' })).toHaveTextContent('音频')
  await userEvent.setup().click(screen.getByRole('option', { name: /人声分离/ }))
  const next = change.mock.calls[0][0] as WorkflowDocument
  const added = next.nodes.at(-1)!
  expect(next.edges.at(-1)).toMatchObject({ source: { nodeId: added.id, portId: 'vocals' }, target: { nodeId: 't', portId: 'audio' } })
})

it('moves through recommendations with arrow keys and dismisses with Escape or an outside click', async () => {
  const { change } = renderPorts()
  const user = userEvent.setup()
  dragToPane({ nodeId: 't', handleId: 'transcript', handleType: 'source' })
  const optionElements = () => screen.getAllByRole('option')
  const scrolled: string[] = []
  for (const el of optionElements()) {
    el.scrollIntoView = vi.fn(() => { scrolled.push(el.textContent ?? '') })
  }
  const options = () => optionElements().map((option) => option.getAttribute('aria-selected'))
  expect(options()).toEqual(['true', 'false', 'false'])
  await user.keyboard('{ArrowUp}')
  expect(options()).toEqual(['false', 'false', 'true'])
  expect(scrolled.at(-1)).toContain('字幕对齐')
  await user.keyboard('{ArrowDown}{ArrowDown}')
  expect(options()).toEqual(['false', 'true', 'false'])
  expect(scrolled.at(-1)).toContain('DeepSeek')
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  dragToPane({ nodeId: 't', handleId: 'transcript', handleType: 'source' })
  await user.click(screen.getByTestId('pane'))
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  dragToPane({ nodeId: 't', handleId: 'transcript', handleType: 'source' })
  act(() => flowProps.current.onMoveStart())
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(change).not.toHaveBeenCalled()
})

it('shows empty states for ports without compatible nodes and for unmatched searches', async () => {
  renderPorts()
  dragToPane({ nodeId: 's', handleId: 'subtitles', handleType: 'source' })
  expect(screen.getByRole('dialog', { name: '推荐节点' })).toHaveTextContent('字幕')
  expect(screen.getByRole('status')).toHaveTextContent('没有可连接此端口的节点')
  await userEvent.setup().keyboard('{Escape}')
  dragToPane({ nodeId: 't', handleId: 'transcript', handleType: 'source' })
  await userEvent.setup().keyboard('nothing')
  expect(screen.getByRole('status')).toHaveTextContent('没有匹配的节点')
})

it('does not open the picker after a completed connection, a release on a node, or in read-only canvases', () => {
  const { change } = renderPorts()
  act(() => flowProps.current.onConnectStart(new MouseEvent('mousedown'), { nodeId: 't', handleId: 'transcript', handleType: 'source' }))
  act(() => flowProps.current.onConnect({ source: 't', sourceHandle: 'transcript', target: 's', targetHandle: 'transcript' }))
  const release = new MouseEvent('mouseup')
  Object.defineProperty(release, 'target', { value: screen.getByTestId('pane') })
  act(() => flowProps.current.onConnectEnd(release, { isValid: true }))
  expect(change).toHaveBeenCalledOnce()
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  dragToPane({ nodeId: 't', handleId: 'transcript', handleType: 'source' }, screen.getByTestId('s'))
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  cleanup()
  renderPorts(portGraph(), { readOnly: true })
  expect(flowProps.current.onConnectStart).toBeUndefined()
  expect(flowProps.current.onConnectEnd).toBeUndefined()
})

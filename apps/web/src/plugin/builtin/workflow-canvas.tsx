import { taskErrorSummary } from '@/components/task-error-guidance'
import { Surface } from '@/components/ui/surface'
import { Progress } from '@/components/ui/progress'
import { Input } from '@/components/ui/input'
import { NativeSelect, Choice } from '@/components/ui/native-select'
import { Button } from '@/components/ui/button'
import { memo, useEffect, useMemo, useRef, useState, type CSSProperties, type RefObject } from 'react'
import { Background, Controls, Handle, Position, ReactFlow, type Connection, type Node, type NodeProps, type OnConnectEnd, type OnConnectStart, type ReactFlowInstance } from '@xyflow/react'
import { ExternalLink, FileInput, FileOutput, Workflow, X } from '@/lib/icons'
import { text, type Endpoint, type GraphNode, type NodeTypeDefinition, type TaskStep, type WorkflowDocument } from '../sdk'
import { useI18n, useText } from '@/lib/i18n'
import { cn } from '@/lib/utils'
import { TaskState, taskProgressMessage } from './task-status'
import { fieldOptions, fieldType, fieldValue, nodeModel } from '@/runtime/schema-fields'
import { canConnect, connect, INPUTS_ID, nodeDefinition, OUTPUTS_ID, recommendNodes, removeNodes, workflowPortLabel, type NodeRecommendation, type PortOrigin } from './workflow-utils'
import { portColor, portType, portTypeLabels, type PortType } from './workflow-port-colors'
import { WorkflowNodePicker, type NodePickerItem } from './workflow-node-picker'
import '@xyflow/react/dist/style.css'
import './workflow.css'

type CardData = {
  label: string; node?: GraphNode; definition?: NodeTypeDefinition; status?: TaskStep
  inputs: { id: string; label: string; type: PortType; required: boolean; connected: boolean }[]
  outputs: { id: string; label: string; type: PortType }[]
  readOnly: boolean; disabled: boolean; missing: boolean; virtual?: 'input' | 'output'
  change?(node: GraphNode): void; open?(): void
}
type FlowNode = Node<CardData, 'workflow'>
type PickerItem = NodePickerItem & { recommendation: NodeRecommendation }
const NODE_COLUMN_SPACING = 320

const NodeCard = memo(function NodeCard({ data, selected }: NodeProps<FlowNode>) {
  const tx = useText(), { language } = useI18n()
  const node = data.node
  return <div className={cn('workflow-node', selected && 'workflow-node-selected', data.status?.status === 'awaiting_review' && 'workflow-node-review', data.missing && 'workflow-node-missing')}>
    <div className="workflow-node-drag flex items-center gap-2 border-b border-border px-4 py-3">
      {data.virtual === 'input' ? <FileInput className="size-4 text-link" /> : data.virtual === 'output' ? <FileOutput className="size-4 text-link" /> : <Workflow className="size-4 text-status-running-fg" />}
      <strong className="min-w-0 flex-1 truncate text-sm">{data.label}</strong>
      {data.status && <TaskState status={data.status.status} />}
    </div>
    {data.missing && <p className="px-4 pt-3 text-xs text-status-danger-fg">{tx("workflow.canvas.missing.node.plugin")}</p>}
    <div className="grid grid-cols-2 gap-x-3 py-3 text-[11px]">
      <div className="space-y-2">{data.inputs.map((port) => <div className="relative min-h-5 pr-1 pl-4" key={port.id}>
        <Handle type="target" position={Position.Left} id={port.id} data-port-type={port.type} isConnectable={!data.readOnly && !data.disabled} aria-label={`${data.label} ${port.label}`} />
        <span className={cn(port.required && !port.connected && !data.readOnly && 'text-status-warning-fg')}>{port.label}{port.required ? ' *' : ''}</span>
      </div>)}</div>
      <div className="space-y-2">{data.outputs.map((port) => <div className="relative min-h-5 pr-4 pl-1 text-right" key={port.id}>
        <span>{port.label}</span><Handle type="source" position={Position.Right} id={port.id} data-port-type={port.type} isConnectable={!data.readOnly && !data.disabled} aria-label={`${data.label} ${port.label}`} />
      </div>)}</div>
    </div>
    {node && <>
      {!!data.definition?.ui?.quickFields?.length && <div className="nodrag nowheel space-y-2 border-t border-border px-4 py-3">
        {data.definition.ui.quickFields.slice(0, 3).map((key) => {
          const schema = data.definition?.configSchema.properties?.[key]
          if (!schema || !['string', 'number', 'integer', 'boolean'].includes(fieldType(schema) ?? '')) return null
          const type = fieldType(schema), { options, constrained } = fieldOptions(schema, nodeModel(node, data.definition))
          const value = node.config[key]
          if (constrained && value !== undefined && !options.some(option => option.value === value)) options.unshift({ value, label: `${String(value)} · ${tx("workflow.canvas.unavailable")}`, disabled: true })
          return <div className="flex items-center justify-between gap-2 text-xs" key={key}><span className="truncate">{text(schema['x-title'] ?? schema.title, language) || key}</span>
            {data.readOnly ? <span className="max-w-28 truncate text-muted-foreground" title={String(node.config[key] ?? '')}>{type === 'boolean' ? node.config[key] ? tx("workflow.canvas.on") : tx("workflow.canvas.off") : String(node.config[key] ?? '—')}</span> : type === 'boolean' && !constrained ? <Choice className="[&_span]:sr-only" aria-label={text(schema['x-title'] ?? schema.title, language) || key} disabled={data.disabled} checked={Boolean(node.config[key])} onChange={(event) => data.change?.({ ...node, config: { ...node.config, [key]: event.target.checked } })} /> : constrained ? <NativeSelect aria-label={text(schema['x-title'] ?? schema.title, language) || key} disabled={data.disabled} className="w-28" value={String(node.config[key] ?? '')} onChange={(event) => data.change?.({ ...node, config: { ...node.config, [key]: options.find(option => String(option.value) === event.target.value)?.value } })}><option value="">—</option>{options.map(option => <option key={String(option.value)} value={String(option.value)} disabled={option.disabled}>{text(option.label, language)}</option>)}</NativeSelect> : <Input aria-label={text(schema['x-title'] ?? schema.title, language) || key} disabled={data.disabled} type={type === 'string' ? 'text' : 'number'} className="w-28" value={String(node.config[key] ?? '')} onChange={(event) => data.change?.({ ...node, config: { ...node.config, [key]: fieldValue(schema, event.target.value) } })} />}
          </div>
        })}
      </div>}
      <div className="nodrag flex items-center justify-between gap-2 border-t border-border px-4 py-2.5 text-xs">
        {data.readOnly ? <span className="text-muted-foreground">{node.autoContinue ? tx("workflow.canvas.auto.continue") : tx("workflow.canvas.manual.review")}</span> : <Choice className="flex items-center gap-2" label={tx("workflow.canvas.auto.continue")} disabled={data.disabled} checked={node.autoContinue} onChange={(event) => data.change?.({ ...node, autoContinue: event.target.checked })} />}
        <Button variant={data.status?.status === 'awaiting_review' ? 'default' : 'link'} size="sm" type="button" disabled={data.disabled} onClick={data.open}>{data.readOnly ? data.status?.status === 'awaiting_review' ? tx("workflow.canvas.review.result") : data.status?.status === 'completed' ? tx("workflow.canvas.view.results") : tx("workflow.canvas.view.node") : tx("workflow.canvas.full.settings")}<ExternalLink className="size-3" /></Button>
      </div>
    </>}
    {data.virtual && !data.readOnly && <div className="nodrag flex justify-end border-t border-border px-4 py-2.5 text-xs"><Button variant="link" size="sm" disabled={data.disabled} onClick={data.open}>{tx("workflow.canvas.full.settings")}<ExternalLink className="size-3" /></Button></div>}
    {!data.status?.error && data.status?.status !== 'completed' && data.status?.status !== 'awaiting_review' && data.status?.message && <p className="truncate px-4 pb-3 text-xs text-muted-foreground">{taskProgressMessage(data.status.message, tx, data.label)}</p>}
    {data.status?.error && <p className="px-4 pb-3 text-xs text-status-danger-fg">{taskErrorSummary(data.status.error, tx)}</p>}
    {data.status?.status === 'running' && data.status.progress != null && <Progress value={data.status.progress} label={data.label} />}
  </div>
})
const nodeTypes = { workflow: NodeCard }
const NO_STEPS: TaskStep[] = []

export function WorkflowCanvas({ document, types, readOnly = false, disabled = false, fitOnLoad = false, steps = NO_STEPS, selected, addNodeRef, onReady, onSelect, onChange, onCheckpoint, onOpen }: {
  document: WorkflowDocument; types: NodeTypeDefinition[]; readOnly?: boolean; steps?: TaskStep[]
  disabled?: boolean; fitOnLoad?: boolean; addNodeRef?: RefObject<((type: NodeTypeDefinition) => void) | null>; onReady?(): void
  selected?: string; onSelect?(id?: string): void; onChange?(document: WorkflowDocument, checkpoint?: boolean): void; onCheckpoint?(): void; onOpen(id: string): void
}) {
  const tx = useText(), { language } = useI18n()
  const [flow, setFlow] = useState<ReactFlowInstance<FlowNode> | null>(null)
  const container = useRef<HTMLDivElement>(null)
  const [selectedEdge, setSelectedEdge] = useState<string>()
  const [viewPositions, setViewPositions] = useState<Record<string, { x: number; y: number }>>({})
  // Controlled nodes must retain React Flow's measurements. Rebuilding their
  // data after an edit without these values resets visibility and port bounds.
  const [measurements, setMeasurements] = useState<Record<string, { width: number; height: number }>>({})
  const editable = !readOnly && !disabled
  // A drag that ends without `onConnect` keeps its origin for the node picker.
  const pendingConnection = useRef<PortOrigin | null>(null)
  const [connecting, setConnecting] = useState<PortType>()
  const [picker, setPicker] = useState<{ origin: PortOrigin; type: PortType; anchor: { x: number; y: number }; bounds: { width: number; height: number }; position: { x: number; y: number } }>()
  const nodes: FlowNode[] = useMemo(() => {
    const stepsById = new Map<string, TaskStep>()
    for (const step of steps) if (!stepsById.has(step.id)) stepsById.set(step.id, step)
    const connectedTargetPorts = new Set<string>()
    const incomingByNode = new Map<string, WorkflowDocument['edges']>(), outgoingByNode = new Map<string, WorkflowDocument['edges']>()
    for (const edge of document.edges) {
      connectedTargetPorts.add(`${edge.target.nodeId}\0${edge.target.portId}`)
      const incoming = incomingByNode.get(edge.target.nodeId), outgoing = outgoingByNode.get(edge.source.nodeId)
      if (incoming) incoming.push(edge); else incomingByNode.set(edge.target.nodeId, [edge])
      if (outgoing) outgoing.push(edge); else outgoingByNode.set(edge.source.nodeId, [edge])
    }
    const execution = document.nodes.map((node, index) => {
      const definition = nodeDefinition(node, types), status = stepsById.get(node.id)
      return {
        id: node.id, type: 'workflow' as const, dragHandle: '.workflow-node-drag', selected: node.id === selected,
        position: viewPositions[node.id] ?? document.presentation.positions[node.id] ?? { x: (index + 1) * NODE_COLUMN_SPACING, y: 60 },
        data: {
          label: node.label || text(definition?.label, language) || text(status?.label, language) || node.type, node, definition,
          status, readOnly, disabled, missing: !definition,
          inputs: definition?.inputs.map((port) => ({ id: port.id, label: text(port.label, language), type: portType(port), required: port.required, connected: connectedTargetPorts.has(`${node.id}\0${port.id}`) })) ?? (incomingByNode.get(node.id) ?? []).map((edge) => ({ id: edge.target.portId, label: edge.target.portId, type: 'file' as const, required: false, connected: true })),
          outputs: definition?.outputs.map((port) => ({ id: port.name, label: text(port.label, language) || port.name, type: portType(port) })) ?? [...new Set((outgoingByNode.get(node.id) ?? []).map((edge) => edge.source.portId))].map((id) => ({ id, label: id, type: 'file' as const })),
          change: (next: GraphNode) => onChange?.({ ...document, nodes: document.nodes.map((item) => item.id === next.id ? next : item) }),
          open: () => onOpen(node.id),
        },
      }
    })
    const xs = execution.map((node) => node.position.x), ys = execution.map((node) => node.position.y)
    const centerY = ys.length ? (Math.min(...ys) + Math.max(...ys)) / 2 : 60
    // Boundary cards follow the actual layout, including graphs with parallel branches.
    const inputPosition = { x: xs.length ? Math.min(...xs) - NODE_COLUMN_SPACING : 0, y: centerY }
    const outputPosition = { x: xs.length ? Math.max(...xs) + NODE_COLUMN_SPACING : NODE_COLUMN_SPACING, y: centerY }
    const virtual: FlowNode[] = []
    if (document.inputs.length) virtual.push({ id: INPUTS_ID, selected: selected === INPUTS_ID, type: 'workflow', dragHandle: '.workflow-node-drag', position: viewPositions[INPUTS_ID] ?? document.presentation.positions[INPUTS_ID] ?? inputPosition, data: { label: tx("workflow.canvas.inputs"), inputs: [], outputs: document.inputs.map((input) => ({ id: input.id, label: workflowPortLabel(document, input, tx), type: portType(input) })), readOnly, disabled, missing: false, virtual: 'input', open: () => onOpen(INPUTS_ID) } })
    if (document.outputs.length) virtual.push({ id: OUTPUTS_ID, selected: selected === OUTPUTS_ID, type: 'workflow', dragHandle: '.workflow-node-drag', position: viewPositions[OUTPUTS_ID] ?? document.presentation.positions[OUTPUTS_ID] ?? outputPosition, data: { label: tx("workflow.canvas.outputs"), outputs: [], inputs: document.outputs.map((output) => ({ id: output.id, label: workflowPortLabel(document, output, tx), type: portType(output), required: output.required, connected: true })), readOnly, disabled, missing: false, virtual: 'output', open: () => onOpen(OUTPUTS_ID) } })
    return [...virtual, ...execution].map((node) => ({ ...node, measured: measurements[node.id] }))
  }, [document, types, language, readOnly, disabled, steps, selected, viewPositions, measurements, onChange, onOpen, tx])
  useEffect(() => {
    if (!addNodeRef) return
    addNodeRef.current = !flow || readOnly || disabled ? null : (definition) => {
      const bounds = container.current!.getBoundingClientRect()
      const center = flow.screenToFlowPosition({ x: bounds.left + bounds.width / 2, y: bounds.top + bounds.height / 2 })
      const size = nodes.find((node) => node.measured)?.measured
      const node = createNode(definition)
      const position = { x: center.x - (size?.width ?? 0) / 2, y: center.y - (size?.height ?? 0) / 2 }
      onChange?.({ ...document, nodes: [...document.nodes, node], presentation: { ...document.presentation, positions: { ...document.presentation.positions, [node.id]: position } } })
      onSelect?.(node.id)
    }
    return () => { addNodeRef.current = null }
  }, [addNodeRef, flow, readOnly, disabled, document, nodes, onChange, onSelect])
  const portTypes = useMemo(() => new Map(nodes.flatMap((node) => [
    ...node.data.inputs.map((port) => [`${node.id}\0target\0${port.id}`, port.type] as const),
    ...node.data.outputs.map((port) => [`${node.id}\0source\0${port.id}`, port.type] as const),
  ])), [nodes])
  const typeOf = ({ nodeId, portId, handleType }: PortOrigin) => portTypes.get(`${nodeId}\0${handleType}\0${portId}`) ?? 'file'
  const edges = useMemo(() => {
    // Edges take the color of the data they carry; selection keeps React Flow's selected stroke.
    const style = ({ nodeId, portId }: Endpoint) => ({ '--xy-edge-stroke': portColor(portTypes.get(`${nodeId}\0source\0${portId}`) ?? 'file') }) as CSSProperties
    return [
      ...document.edges.map((edge) => ({ id: edge.id, source: edge.source.nodeId, sourceHandle: edge.source.portId, target: edge.target.nodeId, targetHandle: edge.target.portId, selected: selectedEdge === edge.id, style: style(edge.source) })),
      ...document.outputs.map((port) => ({ id: `output:${port.id}`, source: port.source.nodeId, sourceHandle: port.source.portId, target: OUTPUTS_ID, targetHandle: port.id, selected: selectedEdge === `output:${port.id}`, style: style(port.source) })),
    ]
  }, [document.edges, document.outputs, selectedEdge, portTypes])
  const pickerItems = useMemo((): PickerItem[] => {
    if (!picker) return []
    const providers = new Map<string, Set<string>>()
    for (const type of types) if (!type.provider.legacy) providers.set(type.type, (providers.get(type.type) ?? new Set()).add(type.providerId))
    return recommendNodes(document, types, picker.origin).map((recommendation) => {
      const { definition, portId } = recommendation
      const port = picker.origin.handleType === 'source' ? definition.inputs.find((item) => item.id === portId)! : definition.outputs.find((item) => item.name === portId)!
      const title = text(definition.label, language) || definition.type, type = portType(port)
      const provider = (providers.get(definition.type)?.size ?? 0) > 1 ? text(definition.provider.label, language) || definition.providerId : undefined
      const label = text(port.label, language) || portId
      return { id: `${definition.providerId}\0${definition.type}\0${definition.version}\0${portId}`, title, provider, port: { label, type }, recommendation,
        keywords: [title, provider, label, definition.type, definition.category, tx(portTypeLabels[type])].join(' ').toLowerCase() }
    })
  }, [picker, document, types, language, tx])
  function pick({ recommendation: { definition, portId } }: PickerItem) {
    if (!picker) return
    const { origin, position: drop } = picker
    const node = createNode(definition), size = nodes.find((item) => item.measured)?.measured
    // The matched port faces the drop point: inputs on the left edge, outputs on the right.
    const position = { x: origin.handleType === 'source' ? drop.x : drop.x - (size?.width ?? 0), y: drop.y - (size?.height ?? 0) / 2 }
    const added = { ...document, nodes: [...document.nodes, node], presentation: { ...document.presentation, positions: { ...document.presentation.positions, [node.id]: position } } }
    const dragged = { nodeId: origin.nodeId, portId: origin.portId }, matched = { nodeId: node.id, portId }
    onChange?.(origin.handleType === 'source' ? connect(added, dragged, matched) : connect(added, matched, dragged))
    onSelect?.(node.id)
    setPicker(undefined)
  }
  const connectStart: OnConnectStart = (_, { nodeId, handleId, handleType }) => {
    setPicker(undefined)
    pendingConnection.current = nodeId && handleId && handleType ? { nodeId, portId: handleId, handleType } : null
    setConnecting(pendingConnection.current ? typeOf(pendingConnection.current) : undefined)
  }
  const connectEnd: OnConnectEnd = (event) => {
    const origin = pendingConnection.current
    pendingConnection.current = null
    setConnecting(undefined)
    if (!origin || !flow || !container.current) return
    const point = 'changedTouches' in event ? event.changedTouches[0] : event
    const element = 'changedTouches' in event ? window.document.elementFromPoint(point.clientX, point.clientY) : event.target
    // Only a release on empty canvas offers new nodes.
    if (!(element instanceof Element) || !element.closest('.react-flow__pane') || element.closest('.react-flow__node')) return
    const bounds = container.current.getBoundingClientRect()
    setPicker({ origin, type: typeOf(origin), anchor: { x: point.clientX - bounds.left, y: point.clientY - bounds.top }, bounds: { width: bounds.width, height: bounds.height }, position: flow.screenToFlowPosition({ x: point.clientX, y: point.clientY }) })
  }
  function valid(connection: Connection | { source: string; target: string; sourceHandle?: string | null; targetHandle?: string | null }) {
    return !readOnly && !disabled && !!connection.sourceHandle && !!connection.targetHandle && canConnect(document, types, { nodeId: connection.source, portId: connection.sourceHandle }, { nodeId: connection.target, portId: connection.targetHandle })
  }
  return <div ref={container} className="workflow-canvas relative h-full min-h-80" onDrop={(event) => {
    event.preventDefault()
    if (readOnly || disabled || !flow) return
    const typeId = event.dataTransfer.getData('application/youdub-node')
    const definition = types.find((type) => `${type.providerId}:${type.type}` === typeId)
    if (!definition) return
    const position = flow.screenToFlowPosition({ x: event.clientX, y: event.clientY })
    const node = createNode(definition)
    onChange?.({ ...document, nodes: [...document.nodes, node], presentation: { ...document.presentation, positions: { ...document.presentation.positions, [node.id]: position } } })
    onSelect?.(node.id)
  }} onDragOver={(event) => { if (!readOnly && !disabled) { event.preventDefault(); event.dataTransfer.dropEffect = 'move' } }}>
    <ReactFlow<FlowNode> nodes={nodes} edges={edges} nodeTypes={nodeTypes} onInit={async (instance) => {
      setFlow(instance); onReady?.()
      if (!readOnly && !fitOnLoad) return
      await instance.fitView({ padding: 0.12, minZoom: 0.75, maxZoom: 1 })
      const width = container.current?.clientWidth
      if (!width) return
      // Graphs wider than the readable zoom start near the left edge so the next nodes stay in view.
      const bounds = instance.getNodesBounds(nodes), viewport = instance.getViewport(), padding = Math.min(width * 0.12, 32)
      if (bounds.width * viewport.zoom > width - 2 * padding) await instance.setViewport({ ...viewport, x: padding - bounds.x * viewport.zoom })
    }} minZoom={0.15} maxZoom={2} defaultViewport={document.presentation.viewport} onlyRenderVisibleElements={false}
      nodesDraggable={!disabled} nodesConnectable={!readOnly && !disabled} edgesReconnectable={false} deleteKeyCode={readOnly || disabled ? null : ['Backspace', 'Delete']} panOnScroll panOnDrag zoomOnDoubleClick={false}
      onNodeClick={(_, node) => { onSelect?.(node.id); setSelectedEdge(undefined) }} onPaneClick={() => { onSelect?.(); setSelectedEdge(undefined) }} onNodeDoubleClick={(_, node) => { if (!readOnly || !node.id.startsWith('$')) onOpen(node.id) }}
      onEdgeClick={(_, edge) => { setSelectedEdge(edge.id); onSelect?.() }} isValidConnection={valid}
      onConnectStart={editable ? connectStart : undefined} onConnectEnd={editable ? connectEnd : undefined} connectionLineStyle={connecting ? { stroke: portColor(connecting) } : undefined}
      onMoveStart={() => setPicker(undefined)}
      onConnect={(connection) => { pendingConnection.current = null; if (valid(connection)) onChange?.(connect(document, { nodeId: connection.source, portId: connection.sourceHandle! }, { nodeId: connection.target, portId: connection.targetHandle! })) }}
      onNodeDragStart={() => { if (!readOnly && !disabled) onCheckpoint?.() }}
      onNodesChange={(changes) => {
        const dimensions = changes.flatMap((change) => change.type === 'dimensions' && change.dimensions ? [[change.id, change.dimensions] as const] : [])
        if (dimensions.length) setMeasurements((current) => ({ ...current, ...Object.fromEntries(dimensions) }))
        const positions = changes.flatMap((change) => change.type === 'position' && change.position ? [[change.id, change.position] as const] : [])
        if (positions.length) {
          if (readOnly) setViewPositions((current) => ({ ...current, ...Object.fromEntries(positions) }))
          else if (!disabled) onChange?.({ ...document, presentation: { ...document.presentation, positions: { ...document.presentation.positions, ...Object.fromEntries(positions) } } }, false)
        }
        const removed = changes.flatMap((change) => change.type === 'remove' && !change.id.startsWith('$') ? [change.id] : [])
        if (removed.length && !readOnly && !disabled) onChange?.(removeNodes(document, removed))
      }}
      onEdgesDelete={(removed) => { if (!readOnly && !disabled) onChange?.({ ...document, edges: document.edges.filter((edge) => !removed.some((item) => item.id === edge.id)), outputs: document.outputs.filter((port) => !removed.some((item) => item.id === `output:${port.id}`)) }) }}
      onMoveEnd={(_, viewport) => { if (!readOnly && !disabled) onChange?.({ ...document, presentation: { ...document.presentation, viewport } }, false) }}
      onKeyDown={(event) => { const target = event.target as HTMLElement; const id = target.closest('.react-flow__node')?.getAttribute('data-id'); if (event.key === 'Enter' && id && (!readOnly || !id.startsWith('$')) && !target.closest('input,button,textarea,select')) onOpen(id) }}
      ariaLabelConfig={{ 'controls.zoomIn.ariaLabel': tx("workflow.canvas.zoom.in"), 'controls.zoomOut.ariaLabel': tx("workflow.canvas.zoom.out"), 'controls.fitView.ariaLabel': tx("workflow.canvas.fit.view") }}>
      <Background gap={24} size={1} /><Controls showInteractive={false} fitViewOptions={{ padding: 0.12, maxZoom: 1 }} />
    </ReactFlow>
    {picker && editable && <WorkflowNodePicker type={picker.type} items={pickerItems} anchor={picker.anchor} bounds={picker.bounds} onPick={pick} onClose={() => setPicker(undefined)} />}
    {selectedEdge && !readOnly && !disabled && <Surface as="div" className="absolute top-3 left-1/2 z-10 flex max-w-[90%] -translate-x-1/2 items-center gap-3 px-4 py-2"><span className="truncate text-xs">{edges.find((edge) => edge.id === selectedEdge)?.sourceHandle} → {edges.find((edge) => edge.id === selectedEdge)?.targetHandle}</span><Button variant="ghost" size="icon-xs" type="button" aria-label={tx("workflow.canvas.delete.connection")} onClick={() => { onChange?.({ ...document, edges: document.edges.filter((edge) => edge.id !== selectedEdge), outputs: document.outputs.filter((port) => `output:${port.id}` !== selectedEdge) }); setSelectedEdge(undefined) }}><X className="size-4" /></Button></Surface>}
  </div>
}
export function createNode(definition: NodeTypeDefinition): GraphNode {
  const model = definition.provider.models?.find(item => typeof item === 'string' || item.available !== false)
  return { id: crypto.randomUUID(), type: definition.type, typeVersion: definition.version, provider: { id: definition.providerId, ...(model ? { model: typeof model === 'string' ? model : model.id, device: definition.provider.execution === 'remote' ? 'remote' : 'auto' } : {}) }, config: structuredClone(definition.defaults), autoContinue: true }
}

import { useState } from 'react'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { NodeSettings } from './builtin/workflow-settings'
import { ConfigEditor } from './builtin/schema-form'
import type { Bindings, NodeTypeDefinition, WorkflowDocument } from './sdk'

const definition: NodeTypeDefinition = {
  type: 'test.separate', version: '1', providerId: 'demucs', operation: 'separate', label: '分离人声', category: 'audio',
  inputs: [], outputs: [], configSchema: { type: 'object' }, defaults: {},
  provider: { id: 'demucs', label: 'Demucs', operations: [], execution: 'local', models: [{ id: 'htdemucs', devices: ['cpu'] }, { id: 'other', devices: ['cpu'] }] },
}
const useSlot = (() => []) as Bindings<'useSlot'>['useSlot']
function Settings() {
  const [document, setDocument] = useState<WorkflowDocument>({
    format: 'youdub.workflow', formatVersion: 1, id: 'test', title: 'test', inputs: [], outputs: [], edges: [],
    nodes: [{ id: 'separate', type: definition.type, typeVersion: definition.version, provider: { id: definition.providerId, model: 'htdemucs', device: 'auto' }, config: {}, autoContinue: true }],
    presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  })
  return <NodeSettings readOnly={false} document={document} node={document.nodes[0]} types={[definition]} useSlot={useSlot} onChange={setDocument} />
}
afterEach(() => { cleanup(); window.localStorage.clear() })

it('opens a node settings dropdown only from its button, not from the label row', async () => {
  const user = userEvent.setup()
  render(<LanguageProvider><Settings /></LanguageProvider>)
  const select = screen.getByRole('button', { name: '模型' })
  expect(select).toBe(screen.getByLabelText('模型'))
  expect(select).toHaveClass('w-full', 'min-w-0')

  const caption = screen.getByText('模型')
  expect(caption.closest('label')).toBeNull()
  await user.click(caption)
  await user.click(caption.parentElement!)
  expect(screen.queryByRole('menuitem')).not.toBeInTheDocument()
  expect(select).toHaveAttribute('aria-expanded', 'false')

  await user.click(select)
  expect(await screen.findByRole('menuitem', { name: 'other' })).toBeInTheDocument()
})

it('keeps constrained schema fields labelled without making the label row activate the select', async () => {
  const user = userEvent.setup()
  render(<LanguageProvider><ConfigEditor ownerId="t" useSlot={useSlot} diagnostics={[]} readOnly={false} onChange={() => {}} value={{ mode: 'a', name: 'x' }}
    schema={{ type: 'object', properties: { mode: { type: 'string', title: 'Mode', enum: ['a', 'b'] }, name: { type: 'string', title: 'Name' } } }} /></LanguageProvider>)
  const select = screen.getByRole('button', { name: 'Mode' })
  expect(screen.getByLabelText('Mode')).toBe(select)
  expect(screen.getByLabelText('Name')).toHaveValue('x')
  await user.click(screen.getByText('Mode'))
  expect(screen.queryByRole('menuitem')).not.toBeInTheDocument()
  await user.click(select)
  expect(await screen.findByRole('menuitem', { name: 'b' })).toBeInTheDocument()
})

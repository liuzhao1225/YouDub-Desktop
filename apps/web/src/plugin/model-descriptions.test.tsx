import { useState } from 'react'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { NodeSettings } from './builtin/workflow-settings'
import type { Bindings, NodeTypeDefinition, WorkflowDocument } from './sdk'

const definition: NodeTypeDefinition = {
  type: 'test.recognize', version: '1', providerId: 'whisper', operation: 'transcribe', label: '识别', category: 'text',
  inputs: [], outputs: [], configSchema: { type: 'object' }, defaults: {},
  provider: { id: 'whisper', label: 'Whisper', operations: [], execution: 'local', models: [{ id: 'large-v3-turbo' }, { id: 'large-v3' }, { id: 'unlisted' }] },
}
const useSlot = (() => []) as Bindings<'useSlot'>['useSlot']

function mount(model: string) {
  function View() {
    const [document, setDocument] = useState<WorkflowDocument>({
      format: 'youdub.workflow', formatVersion: 1, id: 'test', title: 'test', inputs: [], outputs: [], edges: [],
      nodes: [{ id: 'recognize', type: definition.type, typeVersion: definition.version, provider: { id: 'whisper', model, device: 'auto' }, config: {}, autoContinue: true }],
      presentation: { positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
    })
    return <NodeSettings readOnly={false} document={document} node={document.nodes[0]} types={[definition]} useSlot={useSlot} onChange={setDocument} />
  }
  render(<LanguageProvider><View /></LanguageProvider>)
}
afterEach(() => { cleanup(); window.localStorage.clear() })

it('shows a helper line and option tooltips for the selected local ASR model and follows model changes', async () => {
  mount('large-v3-turbo')
  const user = userEvent.setup()
  expect(screen.getByText('快且准确（推荐）')).toHaveClass('text-xs', 'text-muted-foreground')
  await user.click(screen.getByLabelText('模型'))
  expect(screen.getByRole('menuitem', { name: 'large-v3' })).toHaveAttribute('title', '准确度最高，体积最大')
  expect(screen.getByRole('menuitem', { name: 'unlisted' })).not.toHaveAttribute('title')
  await user.click(screen.getByRole('menuitem', { name: 'large-v3' }))
  expect(screen.getByText('准确度最高，体积最大')).toBeInTheDocument()
  expect(screen.queryByText('快且准确（推荐）')).not.toBeInTheDocument()
  await user.click(screen.getByLabelText('模型'))
  await user.click(screen.getByRole('menuitem', { name: 'unlisted' }))
  expect(screen.queryByText('准确度最高，体积最大')).not.toBeInTheDocument()
})

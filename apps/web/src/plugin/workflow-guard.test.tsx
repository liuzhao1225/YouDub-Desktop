import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { LanguageProvider } from '@/test/language-provider'
import { useUnsavedChanges } from './builtin/workflow-guard'

afterEach(() => { cleanup(); window.localStorage.clear() })

function Guard({ block }: { block: Parameters<typeof useUnsavedChanges>[0] }) {
  return <>{useUnsavedChanges(block, true, async () => {}).dialog}</>
}

it('insets the unsaved-changes dialog content from the rounded card edge', async () => {
  let navigate!: (path: string) => Promise<boolean>
  const block = vi.fn((handler: (path: string) => Promise<boolean>) => { navigate = handler; return () => {} })
  render(<LanguageProvider><Guard block={block as never} /></LanguageProvider>)
  let result!: Promise<boolean>
  act(() => { result = navigate('/elsewhere') })

  const dialog = await screen.findByRole('dialog')
  const content = screen.getByTestId('workflow-guard-content')
  expect(dialog).toContainElement(content)
  // headless Modal draws no header/body padding, so the content supplies the 24px inset itself;
  // the card already owns the bottom 24px, hence only side + top padding here.
  expect(content).toHaveClass('px-6', 'pt-6')
  expect(content).not.toHaveClass('pb-6')
  expect(screen.getByRole('heading', { level: 2 })).toBeInTheDocument()

  act(() => screen.getAllByRole('button').at(-1)!.click())
  await expect(result).resolves.toBe(false)
})

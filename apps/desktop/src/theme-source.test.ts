import assert from 'node:assert/strict'
import test from 'node:test'
import { parseThemeSource } from './theme-source'

test('parseThemeSource accepts only system, light and dark', () => {
  for (const value of ['system', 'light', 'dark'] as const) assert.equal(parseThemeSource(value), value)
  for (const value of ['', 'Dark', 'auto', null, undefined, 1, {}]) assert.equal(parseThemeSource(value), null)
})

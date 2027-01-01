import { expect, it } from 'vitest'
import { describeModel, LOCAL_ASR_MODEL_DESC_KEYS, modelDescriptionKey } from './model-descriptions'
import en from '@/locales/en.json'
import zh from '@/locales/zh.json'
import ja from '@/locales/ja.json'

const MODEL_IDS = ['large-v3-turbo', 'large-v3', 'medium', 'small', 'tiny', 'Qwen3-ASR-0.6B-hf', 'Qwen3-ASR-1.7B-hf', 'SenseVoiceSmall-int8']

it('maps every local ASR model id to a description key present in all locales', () => {
  expect(Object.keys(LOCAL_ASR_MODEL_DESC_KEYS).sort()).toEqual([...MODEL_IDS].sort())
  for (const id of MODEL_IDS) {
    const key = modelDescriptionKey(id)!
    for (const pack of [en, zh, ja]) expect((pack.messages as Record<string, string>)[key]).toBeTruthy()
  }
})

it('returns undefined for unknown, empty and prototype-chain ids', () => {
  expect(modelDescriptionKey('gpt-4o')).toBeUndefined()
  expect(modelDescriptionKey('')).toBeUndefined()
  expect(modelDescriptionKey(undefined)).toBeUndefined()
  expect(modelDescriptionKey('constructor')).toBeUndefined()
  expect(describeModel('unknown', () => 'x')).toBeUndefined()
})

it('translates a known id through the supplied translator', () => {
  expect(describeModel('large-v3', (key) => (en.messages as Record<string, string>)[key]!)).toBe('Highest accuracy, largest download')
})

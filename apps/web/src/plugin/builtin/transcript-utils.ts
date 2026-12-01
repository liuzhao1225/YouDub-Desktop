export interface EditableTranscriptSegment {
  id: string | number
  start_ms: number
  end_ms: number
  text: string
  words?: unknown
  speaker_id?: string
}

export type SegmentAnomaly = 'overlong' | 'repetitive' | 'short'

const OVERLONG_DURATION_MS = 15_000
const OVERLONG_CHARS = 260
const OVERLONG_WORDS = 45
const SHORT_DURATION_MS = 120

const STRONG_PUNCTUATION = new Set(['。', '！', '？', '!', '?', '.'])
const CLAUSE_PUNCTUATION = new Set(['，', ',', '；', ';', '：', ':', '—'])
const CLOSING_CHARS = new Set(['"', "'", '”', '’', '」', '』', '》', '）', '】', ')', ']'])
const OPENING_PAIRS: Record<string, string> = {
  '《': '》',
  '（': '）',
  '【': '】',
  '「': '」',
  '『': '』',
  '(': ')',
  '[': ']',
}

function hasRepeatedWordPhrase(text: string): boolean {
  const words = text
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s']/gu, ' ')
    .split(/\s+/)
    .filter(Boolean)
  if (words.length < 4) return false
  const maxUnit = Math.min(6, Math.floor(words.length / 4))
  for (let unit = 1; unit <= maxUnit; unit += 1) {
    let i = 0
    while (i + unit * 4 <= words.length) {
      let repeats = 1
      while (i + (repeats + 1) * unit <= words.length) {
        let same = true
        for (let k = 0; k < unit; k += 1) {
          if (words[i + k] !== words[i + repeats * unit + k]) {
            same = false
            break
          }
        }
        if (!same) break
        repeats += 1
      }
      if (repeats >= 4) return true
      i += 1
    }
  }
  return false
}

function hasRepeatedCompactPhrase(text: string): boolean {
  const compact = text.replace(/[\s\p{P}\p{S}]+/gu, '').toLowerCase()
  if (compact.length < 8) return false
  const maxUnit = Math.min(12, Math.floor(compact.length / 4))
  for (let unit = 2; unit <= maxUnit; unit += 1) {
    for (let i = 0; i + unit * 4 <= compact.length; i += 1) {
      const phrase = compact.slice(i, i + unit)
      let repeats = 1
      while (
        i + (repeats + 1) * unit <= compact.length &&
        compact.slice(i + repeats * unit, i + (repeats + 1) * unit) === phrase
      ) {
        repeats += 1
      }
      if (repeats >= 4) return true
    }
  }
  return false
}

/** Detect common ASR segment anomalies that benefit from review before translation/dubbing. */
export function detectSegmentAnomalies(segment: EditableTranscriptSegment): SegmentAnomaly[] {
  const anomalies: SegmentAnomaly[] = []
  const durationMs = segment.end_ms - segment.start_ms
  const trimmed = segment.text.trim()
  const wordCount = trimmed ? trimmed.split(/\s+/).length : 0

  if (durationMs > OVERLONG_DURATION_MS || trimmed.length > OVERLONG_CHARS || wordCount > OVERLONG_WORDS) {
    anomalies.push('overlong')
  }
  if (durationMs >= 0 && durationMs < SHORT_DURATION_MS) {
    anomalies.push('short')
  }
  if (hasRepeatedWordPhrase(trimmed) || hasRepeatedCompactPhrase(trimmed)) {
    anomalies.push('repetitive')
  }
  return anomalies
}

function splitByDelimiterSet(text: string, delimiters: Set<string>): string[] {
  const stack: string[] = []
  const parts: string[] = []
  let start = 0
  for (let index = 0; index < text.length; index += 1) {
    const ch = text[index]
    if (ch in OPENING_PAIRS) {
      stack.push(OPENING_PAIRS[ch])
      continue
    }
    if (stack.length > 0 && ch === stack[stack.length - 1]) {
      stack.pop()
      continue
    }
    if (stack.length > 0 || !delimiters.has(ch)) continue

    // Keep decimals (3.14), dotted domains (example.com), and numeric thousands separators (1,000) intact.
    if (ch === '.' && index + 1 < text.length && /[A-Za-z0-9]/.test(text[index + 1])) {
      continue
    }
    if (
      ch === ',' &&
      index > 0 &&
      index + 1 < text.length &&
      /\d/.test(text[index - 1]) &&
      /\d/.test(text[index + 1])
    ) {
      continue
    }

    let end = index + 1
    while (end < text.length && (CLOSING_CHARS.has(text[end]) || delimiters.has(text[end]))) {
      end += 1
    }
    const piece = text.slice(start, end).trim()
    if (piece) parts.push(piece)
    start = end
    index = end - 1
  }
  const tail = text.slice(start).trim()
  if (tail) parts.push(tail)
  return parts
}

/** Split text into two or more sentences/clauses using strong punctuation first, then clause punctuation. */
export function splitTextByPunctuation(text: string): string[] {
  const trimmed = text.trim()
  if (!trimmed) return []
  const strong = splitByDelimiterSet(trimmed, STRONG_PUNCTUATION)
  if (strong.length >= 2) return strong
  const clause = splitByDelimiterSet(trimmed, CLAUSE_PUNCTUATION)
  return clause.length >= 2 ? clause : [trimmed]
}

/** Check whether a segment can be split cleanly into >= 2 non-empty, positive-duration parts. */
export function canSplitSegment(segment: EditableTranscriptSegment): boolean {
  const parts = splitTextByPunctuation(segment.text)
  return parts.length >= 2 && segment.end_ms - segment.start_ms >= parts.length
}

/** Split one transcript segment in place, proportionally allocating timestamps and guaranteeing unique IDs. */
export function splitTranscriptSegment<T extends EditableTranscriptSegment>(
  segments: T[],
  index: number,
): T[] | null {
  const target = segments[index]
  if (!target) return null
  const parts = splitTextByPunctuation(target.text)
  const duration = target.end_ms - target.start_ms
  if (parts.length < 2 || duration < parts.length) return null

  const weights = parts.map((part) => Math.max(1, part.replace(/\s+/g, '').length))
  const totalWeight = weights.reduce((sum, item) => sum + item, 0)
  const usedIds = new Set(segments.map((item) => String(item.id)))
  const baseId = String(target.id)

  const nextId = (partIndex: number): string => {
    if (partIndex === 0) return baseId
    let suffix = partIndex + 1
    let candidate = `${baseId}-part-${suffix}`
    while (usedIds.has(candidate)) {
      suffix += 1
      candidate = `${baseId}-part-${suffix}`
    }
    usedIds.add(candidate)
    return candidate
  }

  let cursor = target.start_ms
  let elapsedWeight = 0
  const replacement = parts.map((part, partIndex) => {
    elapsedWeight += weights[partIndex]
    const remaining = parts.length - partIndex - 1
    const endMs =
      remaining === 0
        ? target.end_ms
        : Math.min(
            target.end_ms - remaining,
            Math.max(cursor + 1, target.start_ms + Math.round((duration * elapsedWeight) / totalWeight)),
          )
    const item = {
      ...target,
      id: nextId(partIndex),
      start_ms: cursor,
      end_ms: endMs,
      text: part,
      words: null,
    }
    cursor = endMs
    return item
  })

  return [...segments.slice(0, index), ...replacement, ...segments.slice(index + 1)]
}

export interface EditableTranscriptSegment {
  id: string | number
  start_ms: number
  end_ms: number
  text: string
  words?: unknown
  speaker_id?: string
  source_unmatched?: boolean
}

export type SegmentAnomaly = 'overlong' | 'repetitive' | 'short' | 'unmatched'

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
        compact.startsWith(phrase, i + repeats * unit)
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

  if (segment.source_unmatched) {
    anomalies.push('unmatched')
  }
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

/** Check whether a segment can be manually split into 2 non-empty, positive-duration parts. */
export function canSplitSegmentManually(segment: EditableTranscriptSegment): boolean {
  return segment.end_ms - segment.start_ms >= 2 && Array.from(segment.text.trim()).length >= 2
}

/** Split text at a valid interior cursor position, or near the midpoint (preferring word boundaries). */
export function splitTextAtCursorOrMidpoint(text: string, cursorOffset?: number | null): [string, string] | null {
  if (typeof cursorOffset === 'number' && Number.isFinite(cursorOffset)) {
    const pos = Math.round(cursorOffset)
    if (pos > 0 && pos < text.length) {
      const left = text.slice(0, pos).trim()
      const right = text.slice(pos).trim()
      if (left && right) return [left, right]
    }
  }
  const trimmed = text.trim()
  const codePoints = Array.from(trimmed)
  if (codePoints.length < 2) return null

  const targetMid = trimmed.length / 2
  let bestBoundary: { start: number; end: number; distance: number } | null = null
  for (const match of trimmed.matchAll(/\s+/g)) {
    const start = match.index
    const end = start + match[0].length
    if (start <= 0 || end >= trimmed.length) continue
    const center = (start + end) / 2
    const distance = Math.abs(center - targetMid)
    if (!bestBoundary || distance < bestBoundary.distance) {
      bestBoundary = { start, end, distance }
    }
  }
  if (bestBoundary) {
    const left = trimmed.slice(0, bestBoundary.start).trim()
    const right = trimmed.slice(bestBoundary.end).trim()
    if (left && right) return [left, right]
  }
  // Split on Unicode code point boundaries so surrogate pairs (e.g. emoji or CJK Ext B) stay intact.
  const mid = Math.floor(codePoints.length / 2)
  const left = codePoints.slice(0, mid).join('').trim()
  const right = codePoints.slice(mid).join('').trim()
  return left && right ? [left, right] : null
}

function applySplitParts<T extends EditableTranscriptSegment>(
  segments: T[],
  index: number,
  parts: string[],
): T[] | null {
  const target = segments[index]
  if (!target) return null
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

/** Split one transcript segment in place by punctuation, proportionally allocating timestamps and unique IDs. */
export function splitTranscriptSegment<T extends EditableTranscriptSegment>(
  segments: T[],
  index: number,
): T[] | null {
  const target = segments[index]
  if (!target) return null
  return applySplitParts(segments, index, splitTextByPunctuation(target.text))
}

/** Split one transcript segment at a cursor position (or midpoint fallback), preserving valid contiguous timestamps. */
export function splitTranscriptSegmentAt<T extends EditableTranscriptSegment>(
  segments: T[],
  index: number,
  cursorOffset?: number | null,
): T[] | null {
  const target = segments[index]
  if (!target) return null
  const pair = splitTextAtCursorOrMidpoint(target.text, cursorOffset)
  if (!pair) return null
  return applySplitParts(segments, index, pair)
}

/** Format milliseconds as an SRT timestamp (HH:MM:SS,mmm). */
export function formatSrtTime(ms: number): string {
  const clamped = Math.max(0, Math.round(ms))
  const hours = Math.floor(clamped / 3_600_000)
  const remHours = clamped - hours * 3_600_000
  const minutes = Math.floor(remHours / 60_000)
  const remMinutes = remHours - minutes * 60_000
  const seconds = Math.floor(remMinutes / 1000)
  const millis = remMinutes - seconds * 1000
  return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')},${String(millis).padStart(3, '0')}`
}

/** Serialize transcript segments directly to UTF-8 SRT without altering reviewed boundaries or punctuation. */
export function formatTranscriptAsSrt(segments: EditableTranscriptSegment[]): string {
  const blocks: string[] = []
  for (const segment of segments) {
    const trimmed = segment.text.trim()
    if (!trimmed) continue
    const startMs = Math.max(0, Math.round(segment.start_ms))
    const endMs = Math.max(startMs + 1, Math.round(segment.end_ms))
    blocks.push(`${blocks.length + 1}\n${formatSrtTime(startMs)} --> ${formatSrtTime(endMs)}\n${trimmed}\n`)
  }
  return blocks.join('\n')
}

/** Build a clean .srt filename derived from the source media name or task id. */
export function transcriptSrtFilename(sourceName?: string | null, taskId?: string): string {
  const cleaned = (sourceName ?? '').trim().replace(/^video-/, '').replace(/\.[^./\\]+$/, '')
  const stem = cleaned || (taskId ? `transcript-${taskId}` : 'transcript')
  const safe = stem.replace(/[\\/:*?"<>|]+/g, '_').trim() || 'transcript'
  return `${safe}.srt`
}

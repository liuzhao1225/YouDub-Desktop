import { createStore } from '@/lib/store'
import type { Request } from './types'
import type { WorkflowDocumentRecord } from '../contracts'

export type WorkflowDocuments = { items: WorkflowDocumentRecord[] }

export type QuerySnapshot<T> = { data: T | null; error: string }
export type QueryResult<T> = QuerySnapshot<T> & { refresh(): void }
export type QueryLoader<T> = (signal: AbortSignal) => Promise<T>
export function taskNeedsPolling(task: { status: string }) { return !['succeeded', 'failed', 'cancelled'].includes(task.status) }

const FRESH_PREFETCH_MS = 1500

/** One subscribed resource owns its request, polling timer, cancellation, and failure. */
export class QueryResource<T> {
  private readonly state = createStore<QuerySnapshot<T>>(() => ({ data: null, error: '' }))
  private subscribers = 0
  private controller?: AbortController
  private timer?: ReturnType<typeof setTimeout>
  private lastFetchedAt = 0
  private inFlight = false
  constructor(private readonly load: QueryLoader<T>, private readonly pollMs?: number, private readonly shouldPoll?: (value: T) => boolean) {}
  getSnapshot = () => this.state.getState()
  subscribe = (listener: () => void) => {
    const unsubscribe = this.state.subscribe(listener)
    if (++this.subscribers === 1) {
      const current = this.state.getState()
      if (this.inFlight) {
        // Let an in-flight hover/idle prefetch complete and populate this subscriber without duplicating HTTP work.
      } else if (current.data !== null && this.lastFetchedAt > 0 && Date.now() - this.lastFetchedAt < FRESH_PREFETCH_MS) {
        this.schedulePoll(current.data)
      } else {
        this.refresh()
      }
    }
    return () => { unsubscribe(); if (--this.subscribers === 0) this.stop() }
  }
  private schedulePoll(data: T) {
    if (this.timer) { clearTimeout(this.timer); this.timer = undefined }
    if (this.subscribers > 0 && this.pollMs && (!this.shouldPoll || this.shouldPoll(data))) {
      this.timer = setTimeout(() => this.refresh(), this.pollMs)
    }
  }
  private stop() { this.controller?.abort(); this.inFlight = false; if (this.timer) clearTimeout(this.timer); this.timer = undefined }
  seed = (data: T) => {
    if (this.state.getState().data === null) {
      this.state.setState({ data, error: '' }, true)
    }
  }
  prefetch = () => {
    if (this.inFlight || this.state.getState().data !== null) return
    const controller = new AbortController()
    this.controller = controller
    this.inFlight = true
    void (async () => {
      try {
        const data = await this.load(controller.signal)
        if (controller.signal.aborted) return
        this.lastFetchedAt = Date.now()
        this.state.setState({ data, error: '' }, true)
        this.schedulePoll(data)
      } catch {
        // Silent prefetch failure; active subscription will surface real errors on mount.
      } finally {
        if (this.controller === controller) this.inFlight = false
      }
    })()
  }
  refresh = () => {
    this.stop()
    this.lastFetchedAt = 0
    if (!this.subscribers) return
    const controller = new AbortController()
    this.controller = controller
    this.inFlight = true
    const run = async () => {
      try {
        const data = await this.load(controller.signal)
        if (controller.signal.aborted) return
        this.lastFetchedAt = Date.now()
        this.state.setState({ data, error: '' }, true)
        if (this.pollMs && (!this.shouldPoll || this.shouldPoll(data))) this.timer = setTimeout(() => void run(), this.pollMs)
      } catch (failure) {
        if (!controller.signal.aborted) this.state.setState({ error: failure instanceof Error ? failure.message : String(failure) })
      } finally {
        if (this.controller === controller) this.inFlight = false
      }
    }
    void run()
  }
}

/** Transport-bound resource factory; no rendering state or component subscriptions. */
export class QueryClient {
  constructor(private readonly request: Request) {}
  query<T>(path: string, pollMs?: number, shouldPoll?: (value: T) => boolean) { return new QueryResource<T>((signal) => this.request<T>(path, { signal }), pollMs, shouldPoll) }
  workflowDocuments() {
    return new QueryResource<WorkflowDocuments>(async (signal) => {
      const records = new Map<string, WorkflowDocumentRecord>()
      let offset = 0, more = true
      while (more) {
        const page = await this.request<WorkflowDocuments & { hasMore?: boolean; limit?: number }>(`/api/workflow-documents?limit=100&offset=${offset}`, { signal })
        page.items.forEach((record) => records.set(record.id, record))
        more = page.hasMore === true
        offset += page.limit ?? 100
      }
      return { items: [...records.values()] }
    })
  }
}

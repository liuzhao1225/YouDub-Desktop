import { spawnSync, type ChildProcess } from 'node:child_process'

const MAX_RESTARTS = 3
const RESTART_DELAY_MS = 500
const STABLE_MS = 60_000
const STOP_GRACE_MS = 3_000

export interface BackendLifecycleOptions {
  platform?: NodeJS.Platform
  requestGracefulStop?: () => Promise<boolean>
  killWindowsTree?: (pid: number) => void
}

function defaultKillWindowsTree(pid: number): void {
  const result = spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
  if (result.error) throw result.error
}

class BackendAttempt {
  readonly health = new AbortController()
  readonly exited: Promise<Error>
  private stopping?: Promise<void>

  constructor(
    readonly child: ChildProcess,
    private readonly platform: NodeJS.Platform,
    private readonly requestGracefulStop?: () => Promise<boolean>,
    private readonly killWindowsTree: (pid: number) => void = defaultKillWindowsTree,
  ) {
    this.exited = new Promise((resolve) => {
      child.once('exit', (code, signal) => resolve(new Error(`Backend exited (${code ?? signal})`)))
      // A failed spawn may never emit exit. An error delivering a signal is not an exit.
      child.on('error', (error) => {
        if (child.pid === undefined) resolve(error)
        else console.error('Backend process error:', error)
      })
    })
    void this.exited.then((error) => this.health.abort(error))
  }

  stop(): Promise<void> {
    return this.stopping ??= this.terminate().finally(() => { this.stopping = undefined })
  }

  private async terminate(): Promise<void> {
    this.health.abort()
    if (!this.running()) return
    let timer: NodeJS.Timeout | undefined
    let failed!: (error: Error) => void
    const signalFailure = new Promise<never>((_, reject) => {
      failed = reject
      this.child.once('error', failed)
      timer = setTimeout(() => {
        try {
          this.kill()
        } catch (error) {
          reject(error)
        }
      }, STOP_GRACE_MS)
    })
    try {
      if (this.platform === 'win32') {
        let accepted = false
        if (this.requestGracefulStop) {
          try {
            accepted = await this.requestGracefulStop()
          } catch {
            accepted = false
          }
        }
        if (!accepted && this.running()) this.kill()
      } else {
        this.child.kill('SIGTERM')
      }
      await Promise.race([this.exited, signalFailure])
    } finally {
      clearTimeout(timer)
      this.child.off('error', failed)
    }
  }

  private running(): boolean {
    return this.child.pid !== undefined && this.child.exitCode === null && this.child.signalCode === null
  }

  kill(): void {
    if (!this.running()) return
    if (this.platform === 'win32' && this.child.pid !== undefined) {
      try {
        this.killWindowsTree(this.child.pid)
        return
      } catch (error) {
        console.error('taskkill failed, falling back to child.kill:', error)
      }
    }
    this.child.kill('SIGKILL')
  }
}

export class BackendLifecycle {
  private current?: BackendAttempt
  private restartTimer?: NodeJS.Timeout
  private restarts = 0
  private stopped = false
  private readonly platform: NodeJS.Platform
  private readonly requestGracefulStop?: () => Promise<boolean>
  private readonly killWindowsTree: (pid: number) => void

  constructor(
    private readonly spawn: () => ChildProcess,
    private readonly waitForHealth: (signal: AbortSignal) => Promise<void>,
    private readonly onFatal: (error: unknown) => void,
    options: BackendLifecycleOptions = {},
  ) {
    this.platform = options.platform ?? process.platform
    this.requestGracefulStop = options.requestGracefulStop
    this.killWindowsTree = options.killWindowsTree ?? defaultKillWindowsTree
  }

  async start(): Promise<void> {
    if (this.stopped || this.current || this.restartTimer) throw new Error('Cannot start backend in current state')
    const attempt = this.current = new BackendAttempt(
      this.spawn(),
      this.platform,
      this.requestGracefulStop,
      this.killWindowsTree,
    )
    try {
      await this.waitForHealth(attempt.health.signal)
      attempt.health.signal.throwIfAborted()
    } catch (error) {
      await attempt.stop()
      this.current = undefined
      throw error
    }

    const stable = setTimeout(() => { this.restarts = 0 }, STABLE_MS)
    stable.unref()
    void attempt.exited.then((error) => {
      clearTimeout(stable)
      this.current = undefined
      this.restart(error)
    })
  }

  private restart(error: unknown): void {
    if (this.stopped) return
    if (this.restarts >= MAX_RESTARTS || this.current) {
      this.onFatal(error)
      return
    }
    this.restarts++
    console.error(`Restarting backend (${this.restarts}/${MAX_RESTARTS}):`, error)
    this.restartTimer = setTimeout(() => {
      this.restartTimer = undefined
      void this.start().catch((error) => this.restart(error))
    }, RESTART_DELAY_MS)
  }

  async stop(): Promise<void> {
    this.stopped = true
    clearTimeout(this.restartTimer)
    await this.current?.stop()
  }

  killOnExit(): void {
    this.current?.kill()
  }
}

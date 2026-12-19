type WorkStatus = 'idle' | 'active' | 'unknown'

async function workStatus(query: () => Promise<Response>): Promise<WorkStatus> {
  try {
    const response = await query()
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const { activeTasks, preparingResources } = await response.json()
    if (!Number.isSafeInteger(activeTasks) || activeTasks < 0 || typeof preparingResources !== 'boolean') {
      throw new Error('Invalid active-work response')
    }
    return activeTasks > 0 || preparingResources ? 'active' : 'idle'
  } catch (error) {
    console.error('Failed to verify active work:', error)
    return 'unknown'
  }
}

export class QuitCoordinator {
  private phase: 'idle' | 'confirming' | 'stopping' | 'stopped' = 'idle'

  constructor(
    private readonly query: () => Promise<Response>,
    private readonly confirm: (status: 'active' | 'unknown') => Promise<boolean>,
    private readonly shutdown: () => Promise<void>,
    private readonly quit: () => void,
    private readonly confirmUnsaved?: () => Promise<boolean>,
  ) {}

  get quitting(): boolean {
    return this.phase === 'stopping' || this.phase === 'stopped'
  }

  // Both before-quit and window close must be cancelled synchronously until cleanup finishes.
  intercept = (event: { preventDefault(): void }): void => {
    if (this.phase === 'stopped') return
    event.preventDefault()
    void this.prepare().then((proceed) => {
      if (proceed) this.quit()
    }).catch((error) => console.error('Failed to quit:', error))
  }

  prepare = async (): Promise<boolean> => {
    if (this.phase !== 'idle') return false
    this.phase = 'confirming'
    try {
      if (this.confirmUnsaved && !(await this.confirmUnsaved())) return false
      const status = await workStatus(this.query)
      if (status !== 'idle' && !(await this.confirm(status))) return false
      if (this.quitting) return false
      await this.stop()
      return true
    } finally {
      if (this.phase === 'confirming') this.phase = 'idle'
    }
  }

  private async stop(): Promise<void> {
    this.phase = 'stopping'
    try {
      await this.shutdown()
      this.phase = 'stopped'
    } catch (error) {
      this.phase = 'idle'
      throw error
    }
  }

  forceQuit = async (): Promise<void> => {
    if (this.phase === 'stopping') return
    if (this.phase !== 'stopped') {
      try {
        await this.stop()
      } catch (error) {
        console.error('Emergency shutdown failed:', error)
        this.phase = 'stopped'
      }
    }
    this.quit()
  }
}

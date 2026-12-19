import assert from 'node:assert/strict'
import { ChildProcess, spawn } from 'node:child_process'
import test, { type TestContext } from 'node:test'
import { BackendLifecycle } from './backend-lifecycle'

const flush = () => new Promise<void>(resolve => setImmediate(resolve))

function harness(t: TestContext, health: (attempt: number) => Promise<void> = async () => {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  t.mock.method(console, 'error', () => {})
  const children: ChildProcess[] = []
  const signals: string[] = []
  const failures: unknown[] = []
  const backend = new BackendLifecycle(
    () => {
      const child = new ChildProcess()
      Object.defineProperty(child, 'pid', { value: children.length + 1 })
      t.mock.method(child, 'kill', (signal: string) => { signals.push(signal); return true })
      children.push(child)
      return child
    },
    () => health(children.length),
    error => failures.push(error),
  )
  const exit = async () => {
    const child = children.at(-1)!
    Object.defineProperty(child, 'exitCode', { value: 1 })
    child.emit('exit', 1, null)
    await flush()
  }
  const advance = async (ms: number) => { t.mock.timers.tick(ms); await flush() }
  return { backend, children, signals, failures, exit, advance }
}

test('real spawn failure rejects startup without waiting for health timeout or exit', async () => {
  const backend = new BackendLifecycle(
    () => spawn(process.execPath + '.missing-youdub'),
    signal => new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason))),
    () => assert.fail('initial startup errors must reach caller'),
  )
  await assert.rejects(backend.start(), /ENOENT/)
  await backend.stop()
})

test('unhealthy restart is reaped before retry and SIGKILL does not count as exit', async (t) => {
  const h = harness(t, async attempt => {
    if (attempt === 2) throw new Error('health timeout')
  })
  await h.backend.start()
  await h.exit()
  await h.advance(500)
  assert.deepEqual(h.signals, ['SIGTERM'])
  await h.advance(3000)
  assert.deepEqual(h.signals, ['SIGTERM', 'SIGKILL'])
  await h.advance(500)
  assert.equal(h.children.length, 2)
  await h.exit()
  await h.advance(500)
  assert.equal(h.children.length, 3)
  let stopped = false
  const shutdown = h.backend.stop().then(() => { stopped = true })
  await h.advance(3000)
  assert.equal(stopped, false)
  await h.exit()
  await shutdown
  await h.advance(60_000)
  assert.equal(h.children.length, 3)
  assert.deepEqual(h.failures, [])
})

test('restart budget only resets after a full stable interval following health', async (t) => {
  let healthy!: () => void
  const h = harness(t, async attempt => {
    if (attempt === 2) await new Promise<void>(resolve => { healthy = resolve })
  })
  await h.backend.start()
  await h.exit()
  await h.advance(500)
  await h.advance(25_000)
  healthy()
  await flush()
  await h.advance(36_000)
  for (let i = 0; i < 3; i++) {
    await h.exit()
    await h.advance(500)
  }
  assert.equal(h.children.length, 4)
  assert.equal(h.failures.length, 1)
  await h.backend.stop()
})

test('a stable restart restores the budget and shutdown cancels pending backoff', async (t) => {
  const h = harness(t)
  await h.backend.start()
  await h.exit()
  await h.advance(500)
  await h.advance(60_000)
  for (let i = 0; i < 3; i++) {
    await h.exit()
    await h.advance(500)
  }
  assert.equal(h.children.length, 5)
  assert.deepEqual(h.failures, [])
  await h.advance(60_000)
  await h.exit()
  await h.backend.stop()
  await h.advance(500)
  assert.equal(h.children.length, 5)
})

test('a failed signal does not report a successful stop or start another process', async t => {
  const h = harness(t)
  await h.backend.start()
  const stopping = h.backend.stop()
  h.children[0].emit('error', new Error('signal denied'))
  await assert.rejects(stopping, /signal denied/)
  await h.advance(3000)
  assert.deepEqual(h.signals, ['SIGTERM'])
  const retry = h.backend.stop()
  await h.exit()
  await retry
  assert.deepEqual(h.signals, ['SIGTERM', 'SIGTERM'])
  assert.equal(h.children.length, 1)
})

test('win32 stop uses graceful HTTP shutdown first and escalates to taskkill tree kill on timeout or rejection', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const killedTrees: number[] = []
  let gracefulCalls = 0
  const children: ChildProcess[] = []
  const spawnFake = (pid: number) => {
    const child = new ChildProcess()
    Object.defineProperty(child, 'pid', { value: pid })
    children.push(child)
    return child
  }
  const killTree = (pid: number) => {
    killedTrees.push(pid)
    const target = children.find((c) => c.pid === pid)
    if (target && target.exitCode === null) {
      Object.defineProperty(target, 'exitCode', { value: 1 })
      target.emit('exit', 1, null)
    }
  }

  const backend = new BackendLifecycle(
    () => spawnFake(4242),
    async () => {},
    () => {},
    {
      platform: 'win32',
      requestGracefulStop: async () => {
        gracefulCalls += 1
        return true
      },
      killWindowsTree: killTree,
    },
  )

  await backend.start()
  const stopping = backend.stop()
  await flush()
  assert.equal(gracefulCalls, 1)
  assert.deepEqual(killedTrees, [])
  // Simulate timeout without clean exit -> escalates to Windows tree kill.
  t.mock.timers.tick(3000)
  await stopping
  assert.deepEqual(killedTrees, [4242])

  // Verify killOnExit kills the full Windows process tree.
  const backend2 = new BackendLifecycle(
    () => spawnFake(5252),
    async () => {},
    () => {},
    {
      platform: 'win32',
      requestGracefulStop: async () => false,
      killWindowsTree: killTree,
    },
  )
  await backend2.start()
  backend2.killOnExit()
  assert.deepEqual(killedTrees, [4242, 5252])
})

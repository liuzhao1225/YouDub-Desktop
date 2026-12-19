import assert from 'node:assert/strict'
import test from 'node:test'
import { QuitCoordinator } from './quit'

const flush = () => new Promise<void>(resolve => setImmediate(resolve))

test('close is prevented before confirmation and cancellation leaves window and services alive', async () => {
  const events: string[] = []
  let accept = false
  let stopped!: () => void
  const quit = new QuitCoordinator(
    async () => Response.json({ activeTasks: 1, preparingResources: false }),
    async status => { events.push(status); return accept },
    () => new Promise<void>(resolve => { events.push('stopping'); stopped = resolve }),
    () => events.push('quit'),
  )
  const close = () => quit.intercept({ preventDefault: () => events.push('prevent') })
  close()
  assert.deepEqual(events, ['prevent'])
  close()
  assert.equal(await quit.prepare(), false)
  await flush()
  assert.deepEqual(events, ['prevent', 'prevent', 'active'])
  assert.equal(quit.quitting, false)
  accept = true
  close()
  await flush()
  close()
  assert.deepEqual(events.slice(3), ['prevent', 'active', 'stopping', 'prevent'])
  stopped()
  await flush()
  close()
  assert.deepEqual(events.slice(7), ['quit'])
})

test('install and quit only bypass confirmation for verified idle work', async (t) => {
  t.mock.method(console, 'error', () => {})
  const prompts: string[] = []
  let stops = 0
  const queries = [
    async () => { throw new Error('offline') },
    async () => new Response(null, { status: 401 }),
    async () => Response.json({ activeTasks: 0 }),
    async () => Response.json({ activeTasks: 0, preparingResources: true }),
    async () => Response.json({ activeTasks: 0, preparingResources: false }),
  ]
  const quit = new QuitCoordinator(
    () => queries.shift()!(),
    async status => { prompts.push(status); return false },
    async () => { stops++ },
    () => assert.fail('install owns final quit'),
  )
  while (queries.length > 1) assert.equal(await quit.prepare(), false)
  assert.deepEqual(prompts, ['unknown', 'unknown', 'unknown', 'active'])
  assert.equal(stops, 0)
  assert.equal(await quit.prepare(), true)
  assert.equal(stops, 1)
})

test('unsaved renderer changes cancel quit before stopping services', async () => {
  const events: string[] = []
  let allowDiscard = false
  const quit = new QuitCoordinator(
    async () => {
      events.push('query')
      return Response.json({ activeTasks: 0, preparingResources: false })
    },
    async () => assert.fail('idle backend should not prompt for active tasks'),
    async () => { events.push('shutdown') },
    () => { events.push('quit') },
    async () => {
      events.push('unsaved')
      return allowDiscard
    },
  )

  assert.equal(await quit.prepare(), false)
  assert.equal(quit.quitting, false)
  assert.deepEqual(events, ['unsaved'])

  allowDiscard = true
  assert.equal(await quit.prepare(), true)
  assert.equal(quit.quitting, true)
  assert.deepEqual(events, ['unsaved', 'unsaved', 'query', 'shutdown'])
})

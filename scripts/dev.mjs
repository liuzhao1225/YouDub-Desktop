/** Launch local YouDub development stack (FastAPI + Vite + Electron, or --web-only). */
import { spawn, spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { createServer as createNetServer } from 'node:net'
import { delimiter, join, resolve } from 'node:path'

const root = resolve(import.meta.dirname, '..')
const webOnly = process.argv.includes('--web-only')
const win = process.platform === 'win32'

function resolvePythonBin() {
  const override = process.env.YOUDUB_PYTHON_BIN?.trim()
  if (override) return override
  const venvBin = join(root, '.venv', win ? 'Scripts/python.exe' : 'bin/python')
  if (existsSync(venvBin)) return venvBin
  return win ? 'python' : 'python3'
}

function isPortAvailable(port) {
  return new Promise((resolveAvailable) => {
    const server = createNetServer()
    server.once('error', () => resolveAvailable(false))
    server.listen(port, '127.0.0.1', () => {
      server.close(() => resolveAvailable(true))
    })
  })
}

function getFreePort() {
  return new Promise((resolvePort, rejectPort) => {
    const server = createNetServer()
    server.once('error', rejectPort)
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address()
      const port = addr && typeof addr !== 'string' ? addr.port : 0
      server.close((err) => (err ? rejectPort(err) : resolvePort(port)))
    })
  })
}

async function waitForHttp(url, name, timeoutMs = 30_000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    stop.signal.throwIfAborted()
    try {
      const res = await fetch(url, { signal: AbortSignal.any([stop.signal, AbortSignal.timeout(1000)]) })
      if (res.ok) return
    } catch {
      stop.signal.throwIfAborted()
    }
    await new Promise((r) => setTimeout(r, 150))
  }
  throw new Error(`Timed out waiting for ${name} at ${url}`)
}

const pythonBin = resolvePythonBin()
const configuredPort = Number(process.env.YOUDUB_PORT || 0)
const backendPort = configuredPort > 0
  ? configuredPort
  : ((await isPortAvailable(8765)) ? 8765 : await getFreePort())
const backendUrl = `http://127.0.0.1:${backendPort}`
const viteUrl = 'http://127.0.0.1:5173'

if (!webOnly) {
  const npmCmd = win ? 'npm.cmd' : 'npm'
  const build = spawnSync(npmCmd, ['--prefix', 'apps/desktop', 'run', 'build'], {
    cwd: root,
    stdio: 'inherit',
    shell: win,
  })
  if (build.status !== 0) process.exit(build.status ?? 1)
}

const children = new Set()
const stop = new AbortController()
let cleanup

function shutdown(code) {
  if (cleanup) return cleanup
  process.exitCode = code
  stop.abort()
  const signalChildren = signal => {
    for (const child of children) {
      if (child.pid === undefined || child.exitCode !== null || child.signalCode !== null) continue
      try {
        child.kill(signal)
      } catch (error) {
        console.error(`Failed to send ${signal} to ${child.pid}:`, error)
      }
    }
  }
  const closed = [...children].map(child => new Promise(resolveClose => child.once('close', resolveClose)))
  const timer = setTimeout(() => signalChildren('SIGKILL'), 5000)
  cleanup = Promise.all(closed).finally(() => clearTimeout(timer))
  signalChildren('SIGTERM')
  return cleanup
}

function launch(name, bin, args, options) {
  const child = spawn(bin, args, { ...options, stdio: 'inherit' })
  children.add(child)
  child.on('error', error => {
    console.error(`${name} process error:`, error)
    void shutdown(1)
  })
  child.once('close', (code, signal) => {
    children.delete(child)
    if (stop.signal.aborted) return
    if (name === 'Electron') {
      void shutdown(code ?? 1)
    } else {
      console.error(`${name} exited unexpectedly (${code ?? signal})`)
      void shutdown(code || 1)
    }
  })
}

process.on('SIGINT', () => shutdown(130))
process.on('SIGTERM', () => shutdown(143))

async function start() {
  const viteBin = join(root, 'apps/web/node_modules/vite/bin/vite.js')
  launch('Vite dev server', process.execPath, [viteBin, '--host', '127.0.0.1', '--port', '5173', '--strictPort'], {
    cwd: join(root, 'apps/web'),
    env: { ...process.env, YOUDUB_BACKEND_URL: backendUrl },
  })
  if (webOnly) {
    launch('FastAPI backend', pythonBin, ['-m', 'backend.app.server', '--host', '127.0.0.1', '--port', String(backendPort)], {
      cwd: root,
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
        YOUDUB_NODE_PATH: process.env.YOUDUB_NODE_PATH || process.execPath,
        PYTHONPATH: [root, process.env.PYTHONPATH].filter(Boolean).join(delimiter),
      },
    })
  }

  await Promise.all([
    waitForHttp(viteUrl, 'Vite dev server'),
    ...(webOnly ? [waitForHttp(`${backendUrl}/api/health`, 'FastAPI backend')] : []),
  ])
  stop.signal.throwIfAborted()
  if (webOnly) {
    console.log(`YouDub dev servers ready:\n  Web:     ${viteUrl}\n  Backend: ${backendUrl}`)
    return
  }

  const electronCli = join(root, 'apps/desktop/node_modules/electron/cli.js')
  launch('Electron', process.execPath, [electronCli, join(root, 'apps/desktop')], {
    cwd: root,
    env: {
      ...process.env,
      YOUDUB_DEV_URL: viteUrl,
      YOUDUB_PORT: String(backendPort),
      YOUDUB_PYTHON_BIN: pythonBin,
    },
  })
}

try {
  await start()
} catch (error) {
  if (!stop.signal.aborted) console.error(error)
  await shutdown(1)
}

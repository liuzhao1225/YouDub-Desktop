import { spawn, type ChildProcess } from 'node:child_process'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { existsSync } from 'node:fs'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { createServer as createNetServer } from 'node:net'
import { delimiter, join, resolve } from 'node:path'
import {
  app,
  BrowserWindow,
  dialog,
  ipcMain,
  Menu,
  nativeTheme,
  powerMonitor,
  safeStorage,
  shell,
  type MenuItemConstructorOptions,
} from 'electron'
import { autoUpdater } from 'electron-updater'
import { BackendLifecycle } from './backend-lifecycle'
import { resolveDesktopLocale, type DesktopMessages } from './desktop-locale'
import { YouDubInnoUpdater } from './inno-updater'
import { QuitCoordinator } from './quit'
import {
  DesktopUpdateManager,
  RELEASES_PAGE_URL,
  formatErrorMessage,
  hasWindowsSetupUninstaller,
  type DesktopUpdateState,
} from './update-manager'
import { DesktopUpdateDialogCoordinator } from './update-ui'
import { parseThemeSource } from './theme-source'

const WIN_TITLEBAR_HEIGHT = 40

const gotSingleInstanceLock = app.requestSingleInstanceLock()
if (!gotSingleInstanceLock) {
  app.quit()
}

const repoRoot = resolve(__dirname, '../..')
const backendRoot = app.isPackaged ? process.resourcesPath : repoRoot
const authToken =
  process.env.YOUDUB_DISABLE_AUTH === '1'
    ? ''
    : (process.env.YOUDUB_AUTH_TOKEN?.trim() || randomBytes(32).toString('hex'))
const secretsToken = randomBytes(32).toString('hex')

let mainWindow: BrowserWindow | null = null
let secretsServer: Server | null = null
let secretsBridgeUrl = ''
let backendPort = 0
let backendUrl = ''
let backendOrigin = ''
let windowUrl = ''
let windowOrigin = ''
let uiLanguage: string | null = null
let updateManager: DesktopUpdateManager | null = null
let updateDialogs: DesktopUpdateDialogCoordinator | null = null
const recentBackendLogs: string[] = []

function appendLog(chunk: Buffer): void {
  const text = chunk.toString('utf8')
  process.stderr.write(text)
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue
    recentBackendLogs.push(line)
    if (recentBackendLogs.length > 30) recentBackendLogs.shift()
  }
}

function bearerMatches(header: string | undefined, expected: string): boolean {
  if (!header || !header.toLowerCase().startsWith('bearer ')) return false
  const actual = Buffer.from(header.slice(7).trim(), 'utf8')
  const target = Buffer.from(expected, 'utf8')
  return actual.length === target.length && timingSafeEqual(actual, target)
}

function sendJson(res: ServerResponse, status: number, body: unknown): void {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' })
  res.end(JSON.stringify(body))
}

function readJsonBody(req: IncomingMessage, maxBytes = 1024 * 1024): Promise<Record<string, unknown>> {
  return new Promise((resolveBody, rejectBody) => {
    const chunks: Buffer[] = []
    let size = 0
    req.on('data', (chunk: Buffer) => {
      size += chunk.length
      if (size > maxBytes) {
        req.destroy()
        rejectBody(new Error('Request body too large'))
        return
      }
      chunks.push(chunk)
    })
    req.on('end', () => {
      try {
        const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          rejectBody(new Error('Expected JSON object'))
          return
        }
        resolveBody(parsed as Record<string, unknown>)
      } catch (err) {
        rejectBody(err)
      }
    })
    req.on('error', rejectBody)
  })
}

async function startSecretsBridge(): Promise<{ server: Server; url: string }> {
  const server = createServer(async (req, res) => {
    if (!bearerMatches(req.headers.authorization, secretsToken)) {
      sendJson(res, 401, { error: 'Unauthorized' })
      return
    }
    if (req.method !== 'POST' || (req.url !== '/encrypt' && req.url !== '/decrypt')) {
      sendJson(res, 404, { error: 'Not found' })
      return
    }
    let body: Record<string, unknown>
    try {
      body = await readJsonBody(req)
    } catch {
      sendJson(res, 400, { error: 'Invalid JSON payload' })
      return
    }
    if (!safeStorage.isEncryptionAvailable()) {
      sendJson(res, 503, { error: 'safeStorage encryption is unavailable' })
      return
    }
    if (req.url === '/encrypt') {
      if (typeof body.plaintext !== 'string') {
        sendJson(res, 400, { error: 'plaintext must be a string' })
        return
      }
      sendJson(res, 200, { ciphertext: safeStorage.encryptString(body.plaintext).toString('base64') })
      return
    }
    if (typeof body.ciphertext !== 'string') {
      sendJson(res, 400, { error: 'ciphertext must be a string' })
      return
    }
    try {
      const plaintext = safeStorage.decryptString(Buffer.from(body.ciphertext, 'base64'))
      sendJson(res, 200, { plaintext })
    } catch {
      sendJson(res, 400, { error: 'Failed to decrypt payload' })
    }
  })

  await new Promise<void>((resolveListen, rejectListen) => {
    server.once('error', rejectListen)
    server.listen(0, '127.0.0.1', () => {
      server.off('error', rejectListen)
      resolveListen()
    })
  })
  const addr = server.address()
  if (!addr || typeof addr === 'string') throw new Error('Secrets bridge failed to bind')
  return { server, url: `http://127.0.0.1:${addr.port}` }
}

function getFreePort(): Promise<number> {
  return new Promise((resolvePort, rejectPort) => {
    const srv = createNetServer()
    srv.once('error', rejectPort)
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address()
      const port = addr && typeof addr !== 'string' ? addr.port : 0
      srv.close((err) => (err ? rejectPort(err) : resolvePort(port)))
    })
  })
}

function resolvePythonBin(): string {
  const override = process.env.YOUDUB_PYTHON_BIN?.trim()
  if (override) return override
  const win = process.platform === 'win32'
  const venvRel = win ? 'Scripts/python.exe' : 'bin/python'
  const candidates = app.isPackaged
    ? [
        join(process.resourcesPath, 'python', win ? 'python.exe' : 'bin/python3'),
        join(process.resourcesPath, 'python', win ? 'python.exe' : 'bin/python'),
        join(process.resourcesPath, 'venv', venvRel),
        join(app.getPath('userData'), 'runtime', 'venv', venvRel),
      ]
    : [
        join(repoRoot, '.venv', venvRel),
        join(repoRoot, '.venv', win ? 'Scripts/python.exe' : 'bin/python3'),
      ]
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate
  }
  return win ? 'python' : 'python3'
}

async function waitForHealth(url: string, signal = new AbortController().signal): Promise<void> {
  const deadline = Date.now() + 30_000
  let delayMs = 25
  let lastError: unknown
  while (Date.now() < deadline) {
    signal.throwIfAborted()
    try {
      const res = await fetch(`${url}/api/health`, { signal: AbortSignal.any([signal, AbortSignal.timeout(1500)]) })
      if (res.ok) return
      lastError = new Error(`HTTP ${res.status}`)
    } catch (error) {
      signal.throwIfAborted()
      lastError = error
    }
    await new Promise((r) => setTimeout(r, delayMs))
    delayMs = Math.min(delayMs * 2, 100)
  }
  throw new Error(`Timed out waiting for backend health check at ${url}/api/health: ${formatErrorMessage(lastError)}`)
}

function spawnBackend(): ChildProcess {
  const pythonBin = resolvePythonBin()
  const devUrl = process.env.YOUDUB_DEV_URL?.trim()
  const webDist = app.isPackaged
    ? join(process.resourcesPath, 'web-dist')
    : (devUrl ? '' : (process.env.YOUDUB_WEB_DIST?.trim() || join(repoRoot, 'apps/web/dist')))

  const env: NodeJS.ProcessEnv = {
    ...process.env,
    PYTHONUTF8: '1',
    PYTHONIOENCODING: 'utf-8',
    PYTHONPATH: [backendRoot, process.env.PYTHONPATH].filter(Boolean).join(delimiter),
    YOUDUB_AUTH_TOKEN: authToken,
    YOUDUB_SECRETS_BRIDGE_URL: secretsBridgeUrl,
    YOUDUB_SECRETS_TOKEN: secretsToken,
  }
  if (app.isPackaged) {
    env.YOUDUB_PACKAGED = '1'
    env.YOUDUB_MANAGED_RUNTIME = '1'
    if (!env.YOUDUB_UV_BIN) {
      const bundledUv = join(process.resourcesPath, 'uv', process.platform === 'win32' ? 'uv.exe' : 'uv')
      if (existsSync(bundledUv)) env.YOUDUB_UV_BIN = bundledUv
    }
  }
  if (webDist) env.YOUDUB_WEB_DIST = webDist

  const proc = spawn(pythonBin, ['-m', 'backend.app.server', '--host', '127.0.0.1', '--port', String(backendPort)], {
    cwd: backendRoot,
    env,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  proc.stdout?.on('data', appendLog)
  proc.stderr?.on('data', appendLog)
  return proc
}

async function requestBackendGracefulStop(): Promise<boolean> {
  if (!backendUrl || !authToken) return false
  try {
    const response = await fetch(`${backendUrl}/api/system/shutdown`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${authToken}` },
      signal: AbortSignal.timeout(1500),
    })
    return response.ok
  } catch {
    return false
  }
}

const backend = new BackendLifecycle(
  spawnBackend,
  (signal) => waitForHealth(backendUrl, signal),
  (error) => {
    const detail = recentBackendLogs.slice(-10).join('\n')
    dialog.showErrorBox('YouDub Backend Error', `${formatErrorMessage(error)}\n\n${detail}`)
    void quit.forceQuit()
  },
  { requestGracefulStop: requestBackendGracefulStop },
)

async function shutdownServices(): Promise<void> {
  await backend.stop()
  if (secretsServer) {
    const srv = secretsServer
    secretsServer = null
    await new Promise<void>((resolveClose, reject) => srv.close((error) => error ? reject(error) : resolveClose()))
  }
}

function titleBarOverlayOptions(): Electron.TitleBarOverlayOptions {
  return {
    color: '#00000000',
    symbolColor: nativeTheme.shouldUseDarkColors ? '#f8fafc' : '#0f172a',
    height: WIN_TITLEBAR_HEIGHT,
  }
}

function isAllowedNavigation(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl)
    return parsed.origin === windowOrigin || parsed.origin === backendOrigin
  } catch {
    return false
  }
}

function openExternalIfHttp(rawUrl: string): void {
  try {
    const parsed = new URL(rawUrl)
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
      void shell.openExternal(rawUrl).catch((error) => console.error('Failed to open external URL:', error))
    }
  } catch {
    console.warn('Cannot open malformed external URL')
  }
}

function getLiveWindow(): BrowserWindow | null {
  return mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
}

function focusMainWindow(): BrowserWindow | null {
  const win = getLiveWindow()
  if (!win) return null
  if (win.isMinimized()) win.restore()
  win.show()
  win.focus()
  return win
}

function getDesktopLocale() {
  const systemLocale = app.getPreferredSystemLanguages()[0] || app.getLocale()
  return resolveDesktopLocale(uiLanguage, systemLocale)
}

function showDesktopDialog(options: Electron.MessageBoxOptions): Promise<Electron.MessageBoxReturnValue> {
  const win = getLiveWindow()
  return win ? dialog.showMessageBox(win, options) : dialog.showMessageBox(options)
}

function openSettingsInWindow(): void {
  const win = focusMainWindow()
  if (win) {
    win.webContents.send('youdub:open-settings')
  } else if (windowUrl && !quit.quitting) {
    mainWindow = createWindow(windowUrl)
    mainWindow.webContents.once('did-finish-load', () => {
      getLiveWindow()?.webContents.send('youdub:open-settings')
    })
  }
}

function buildAppSubmenu(messages: DesktopMessages, isMac: boolean): MenuItemConstructorOptions[] {
  return [
    ...(isMac ? [{ role: 'about' as const }] : []),
    {
      label: messages.checkUpdatesMenu,
      click: () => {
        void updateDialogs?.openFromMenu().catch((err) => {
          console.error('[updater] Failed to open update dialog from menu:', err)
        })
      },
    },
    { type: 'separator' },
    { label: messages.settingsMenu, accelerator: 'CmdOrCtrl+,', click: openSettingsInWindow },
    ...(isMac
      ? [
          { type: 'separator' as const },
          { role: 'services' as const },
          { type: 'separator' as const },
          { role: 'hide' as const },
          { role: 'hideOthers' as const },
          { role: 'unhide' as const },
          { type: 'separator' as const },
        ]
      : []),
    { role: 'quit' },
  ]
}

function refreshApplicationMenu(): void {
  const { messages } = getDesktopLocale()
  const isMac = process.platform === 'darwin'
  const viewSubmenu: MenuItemConstructorOptions[] = [
    { role: 'reload' },
    { role: 'forceReload' },
    ...(!app.isPackaged ? [{ role: 'toggleDevTools' as const }] : []),
    { type: 'separator' },
    { role: 'resetZoom' },
    { role: 'zoomIn' },
    { role: 'zoomOut' },
    { type: 'separator' },
    { role: 'togglefullscreen' },
  ]
  const template: MenuItemConstructorOptions[] = [
    { label: 'YouDub', submenu: buildAppSubmenu(messages, isMac) },
    ...(isMac ? [{ role: 'fileMenu' as const }] : []),
    { role: 'editMenu' },
    { label: messages.viewMenu, submenu: viewSubmenu },
    { role: 'windowMenu' },
  ]
  Menu.setApplicationMenu(Menu.buildFromTemplate(template))
}

let unsavedUnloadConfirmedUntil = 0

function confirmUnsavedDialogOptions(): Electron.MessageBoxOptions {
  const { messages } = getDesktopLocale()
  return {
    type: 'warning',
    buttons: [messages.discardChangesButton, messages.cancelButton],
    defaultId: 1,
    cancelId: 1,
    noLink: true,
    title: 'YouDub',
    message: messages.quitUnsavedMessage,
    detail: messages.quitUnsavedDetail,
  }
}

async function confirmUnsavedRendererChanges(): Promise<boolean> {
  if (unsavedUnloadConfirmedUntil > Date.now()) {
    unsavedUnloadConfirmedUntil = 0
    return true
  }
  unsavedUnloadConfirmedUntil = 0
  const win = getLiveWindow()
  if (!win || win.webContents.isDestroyed()) return true
  let hasUnsaved = false
  try {
    hasUnsaved = Boolean(
      await win.webContents.executeJavaScript(
        '!window.dispatchEvent(new Event("beforeunload", { cancelable: true }))',
      ),
    )
  } catch {
    return true
  }
  if (!hasUnsaved) return true
  const result = await showDesktopDialog(confirmUnsavedDialogOptions())
  return result.response === 0
}

const quit = new QuitCoordinator(
  () => fetch(`${backendUrl}/api/system/active-work`, {
    headers: authToken ? { Authorization: `Bearer ${authToken}` } : {},
    signal: AbortSignal.timeout(2000),
  }),
  async (status) => {
    const { messages } = getDesktopLocale()
    const result = await showDesktopDialog({
      type: 'warning',
      buttons: [messages.quitButton, messages.cancelButton],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
      title: 'YouDub',
      message: status === 'active' ? messages.quitActiveTasksMessage : messages.quitUnknownTasksMessage,
      detail: messages.quitActiveTasksDetail,
    })
    return result.response === 0
  },
  shutdownServices,
  () => app.quit(),
  confirmUnsavedRendererChanges,
)

function setupUpdater(): DesktopUpdateManager {
  const isWindowsSetup = app.isPackaged && process.platform === 'win32' && hasWindowsSetupUninstaller(app.getPath('exe'))
  const updaterInstance = app.isPackaged
    ? (process.platform === 'win32' ? (isWindowsSetup ? new YouDubInnoUpdater() : null) : autoUpdater)
    : null
  if (updaterInstance) {
    updaterInstance.autoDownload = false
    updaterInstance.autoInstallOnAppQuit = false
    updaterInstance.disableDifferentialDownload = true
    updaterInstance.disableWebInstaller = true
    updaterInstance.allowDowngrade = false
  }

  const manager = new DesktopUpdateManager({
    isPackaged: app.isPackaged,
    currentVersion: app.getVersion(),
    platform: process.platform,
    arch: process.arch,
    isWindowsSetup: () => isWindowsSetup,
    updater: updaterInstance,
    emitState: (state: DesktopUpdateState) => {
      getLiveWindow()?.webContents.send('youdub:update-state', state)
    },
    beforeInstall: quit.prepare,
    onReady: (version) => {
      void updateDialogs?.promptReady(version)
    },
    onPostStopInstallError: (message) => {
      void updateDialogs?.handlePostStopInstallError(message)
    },
  })

  updateDialogs = new DesktopUpdateDialogCoordinator({
    manager,
    getMessages: () => getDesktopLocale().messages,
    showDialog: showDesktopDialog,
    isWindowVisible: () => Boolean(getLiveWindow()?.isVisible() && !quit.quitting),
    openDownloadsPage: () => openExternalIfHttp(RELEASES_PAGE_URL),
    onPostStopDialogClosed: quit.forceQuit,
  })
  updateManager = manager
  return manager
}

function createWindow(loadUrl: string): BrowserWindow {
  const iconCandidates = [
    join(process.resourcesPath, 'youdub-icon.png'),
    join(repoRoot, '.cache/package/youdub-icon.png'),
  ]
  const icon = iconCandidates.find((p) => existsSync(p))
  const win = new BrowserWindow({
    width: 1360,
    height: 860,
    minWidth: 960,
    minHeight: 640,
    title: 'YouDub',
    show: false,
    ...(icon && process.platform !== 'darwin' ? { icon } : {}),
    ...(process.platform === 'darwin'
      ? {
          titleBarStyle: 'hiddenInset' as const,
          trafficLightPosition: { x: 16, y: 18 },
          vibrancy: 'sidebar' as const,
          visualEffectState: 'active' as const,
        }
      : {}),
    ...(process.platform === 'win32'
      ? {
          titleBarStyle: 'hidden' as const,
          titleBarOverlay: titleBarOverlayOptions(),
        }
      : {}),
    webPreferences: {
      preload: join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })

  win.once('ready-to-show', () => win.show())
  win.on('focus', () => {
    void updateManager?.checkIfDue()
  })
  win.on('show', () => {
    void updateDialogs?.promptReady()
  })
  win.on('enter-full-screen', () => win.webContents.send('youdub:fullscreen', true))
  win.on('leave-full-screen', () => win.webContents.send('youdub:fullscreen', false))
  win.webContents.on('did-start-navigation', () => {
    unsavedUnloadConfirmedUntil = 0
  })
  win.webContents.on('will-prevent-unload', (event) => {
    // Once shutdown has already started or completed (after unsaved-changes confirmation),
    // never strand a window against a dead backend.
    if (quit.quitting) {
      event.preventDefault()
      return
    }
    const response = dialog.showMessageBoxSync(win, confirmUnsavedDialogOptions())
    if (response === 0) {
      unsavedUnloadConfirmedUntil = Date.now() + 2000
      event.preventDefault()
    }
  })
  if (process.platform !== 'darwin') win.on('close', quit.intercept)
  win.on('closed', () => {
    if (mainWindow === win) mainWindow = null
  })
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (!isAllowedNavigation(url)) openExternalIfHttp(url)
    return { action: 'deny' }
  })
  win.webContents.on('will-navigate', (event, url) => {
    if (!isAllowedNavigation(url)) {
      event.preventDefault()
      openExternalIfHttp(url)
    }
  })

  void win.loadURL(loadUrl)
  return win
}

function registerCoreIpcHandlers(): void {
  ipcMain.on('youdub:bootstrap', (event) => {
    event.returnValue = {
      platform: process.platform,
      version: app.getVersion(),
      backendUrl,
      authToken,
      isFullScreen: getLiveWindow()?.isFullScreen() ?? false,
    }
  })

  ipcMain.handle('youdub:pick-directory', async () => {
    const options: Electron.OpenDialogOptions = { properties: ['openDirectory', 'createDirectory'] }
    const win = getLiveWindow()
    const result = win ? await dialog.showOpenDialog(win, options) : await dialog.showOpenDialog(options)
    return result.canceled ? null : (result.filePaths[0] ?? null)
  })

  ipcMain.handle('youdub:open-path', async (_event, targetPath: string) => {
    if (typeof targetPath !== 'string' || !targetPath.trim()) {
      throw new Error('Target path must be a non-empty string')
    }
    const err = await shell.openPath(targetPath)
    if (err) throw new Error(err)
  })

  ipcMain.on('youdub:set-theme', (_event, theme: unknown) => {
    const nextTheme = parseThemeSource(theme)
    if (!nextTheme) return
    nativeTheme.themeSource = nextTheme
    if (process.platform === 'win32') getLiveWindow()?.setTitleBarOverlay(titleBarOverlayOptions())
  })

  ipcMain.on('youdub:set-language', (_event, nextLanguage: unknown) => {
    if (typeof nextLanguage !== 'string' || !nextLanguage.trim()) return
    const previousId = getDesktopLocale().id
    uiLanguage = nextLanguage.trim()
    if (getDesktopLocale().id !== previousId) {
      refreshApplicationMenu()
    }
  })
}

function registerUpdateIpcHandlers(manager: DesktopUpdateManager): void {
  ipcMain.handle('youdub:get-update-state', () => manager.getState())
  ipcMain.handle('youdub:check-updates', () => manager.check(true))
  ipcMain.handle('youdub:quit-and-install', async () => {
    await manager.install()
  })
}

if (gotSingleInstanceLock) {
  const onSystemResume = (): void => {
    void updateManager?.checkIfDue()
  }

  app.on('second-instance', () => {
    focusMainWindow()
  })

  nativeTheme.on('updated', () => {
    if (process.platform === 'win32') {
      getLiveWindow()?.setTitleBarOverlay(titleBarOverlayOptions())
    }
  })

  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') app.quit()
  })

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0 && windowUrl && !quit.quitting) {
      mainWindow = createWindow(windowUrl)
    }
  })

  process.on('exit', () => backend.killOnExit())

  app.on('will-quit', () => {
    powerMonitor.off('resume', onSystemResume)
    updateDialogs?.dispose()
    updateManager?.dispose()
  })

  app.on('before-quit', quit.intercept)

  void app.whenReady().then(async () => {
    app.setAboutPanelOptions({ applicationName: 'YouDub', applicationVersion: app.getVersion(), version: '' })
    const manager = setupUpdater()
    refreshApplicationMenu()
    registerCoreIpcHandlers()
    registerUpdateIpcHandlers(manager)
    powerMonitor.on('resume', onSystemResume)

    const bridge = await startSecretsBridge()
    secretsServer = bridge.server
    secretsBridgeUrl = bridge.url

    const externalUrl = process.env.YOUDUB_EXTERNAL_BACKEND_URL?.trim()
    if (externalUrl) {
      backendUrl = externalUrl.replace(/\/+$/, '')
      await waitForHealth(backendUrl)
    } else {
      const configuredPort = Number(process.env.YOUDUB_PORT || 0)
      backendPort = Number.isInteger(configuredPort) && configuredPort > 0 ? configuredPort : await getFreePort()
      backendUrl = `http://127.0.0.1:${backendPort}`
      await backend.start()
    }

    if (quit.quitting) return
    const loadUrl = process.env.YOUDUB_DEV_URL?.trim() || backendUrl
    backendOrigin = new URL(backendUrl).origin
    windowUrl = loadUrl
    windowOrigin = new URL(loadUrl).origin
    mainWindow = createWindow(loadUrl)
    console.log(`YouDub Desktop ready: ${backendUrl}`)

    manager.startPolling()
  }).catch((error) => {
    if (quit.quitting) return
    const detail = recentBackendLogs.slice(-10).join('\n')
    const message = formatErrorMessage(error)
    dialog.showErrorBox('YouDub Startup Error', detail ? `${message}\n\n${detail}` : message)
    void quit.forceQuit()
  })
}

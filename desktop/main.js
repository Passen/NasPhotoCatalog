const { app, BrowserWindow, Menu, Tray, session, screen, ipcMain, dialog, shell } = require('electron')
const { spawn } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const { randomBytes } = require('node:crypto')
const { createInterface } = require('node:readline')
const { setTimeout: delay } = require('node:timers/promises')

const smoke = process.argv.includes('--smoke-test')
const token = randomBytes(32).toString('hex')
const icon = path.join(__dirname, 'assets/app.ico')
const home = smoke ? fs.mkdtempSync(path.join(app.getPath('temp'), 'nas-smoke-'))
  : path.join(process.env.LOCALAPPDATA || app.getPath('appData'), 'NasPhotoCatalog')
fs.mkdirSync(home, { recursive: true })
if (smoke) app.setPath('userData', home)
const stateFile = path.join(home, 'window-state.json')
const logFile = path.join(home, 'desktop.log')
const logBackupFile = logFile + '.1'
const MAX_LOG_BYTES = 2 * 1024 * 1024
const WAIT_TIMEOUT = Symbol('wait-timeout')
let logBytes = -1
let logPending = []
let logPendingBytes = 0
let logFlushing = false
let win, splash, tray, host, exited, origin, started = false, shutdownRequested = false, closing = false, quitting = false

function formatLog(message) {
  const text = Buffer.isBuffer(message)
    ? message.toString('utf8')
    : (message instanceof Error ? (message.stack || message.message) : String(message))
  return text.endsWith('\n') ? text : text + '\n'
}

async function rotateLogIfNeeded(extraBytes) {
  if (logBytes < 0) {
    try { logBytes = (await fs.promises.stat(logFile)).size } catch { logBytes = 0 }
  }
  if (logBytes + extraBytes <= MAX_LOG_BYTES) return
  try { await fs.promises.rm(logBackupFile, { force: true }) } catch {}
  try {
    await fs.promises.rename(logFile, logBackupFile)
    logBytes = 0
  } catch {
    try { await fs.promises.truncate(logFile, 0); logBytes = 0 } catch {}
  }
}

async function flushLog() {
  if (logFlushing) return
  logFlushing = true
  try {
    while (logPending.length > 0) {
      const chunk = logPending.join('')
      logPending = []
      logPendingBytes = 0
      const bytes = Buffer.byteLength(chunk, 'utf8')
      await rotateLogIfNeeded(bytes)
      await fs.promises.appendFile(logFile, chunk, 'utf8')
      logBytes += bytes
    }
  } catch {
    // Ignore logging errors so the main process never crashes on disk/lock issues.
  } finally {
    logFlushing = false
    if (logPending.length > 0) void flushLog()
  }
}

function flushLogSync() {
  if (logPending.length === 0) return
  try {
    const chunk = logPending.join('')
    logPending = []
    logPendingBytes = 0
    const bytes = Buffer.byteLength(chunk, 'utf8')
    let size = 0
    try { size = fs.statSync(logFile).size } catch {}
    if (size + bytes > MAX_LOG_BYTES) {
      try { fs.rmSync(logBackupFile, { force: true }) } catch {}
      try { fs.renameSync(logFile, logBackupFile) } catch {}
    }
    fs.appendFileSync(logFile, chunk, 'utf8')
  } catch {}
}

function log(message) {
  const line = formatLog(message)
  const bytes = Buffer.byteLength(line, 'utf8')
  if (logPendingBytes + bytes > MAX_LOG_BYTES) {
    logPending = []
    logPendingBytes = 0
  }
  logPending.push(line)
  logPendingBytes += bytes
  void flushLog()
}

function cleanupSmokeDir() {
  if (!smoke) return
  try {
    fs.rmSync(home, { recursive: true, force: true })
    return
  } catch {}
  try {
    for (const entry of fs.readdirSync(home)) {
      try { fs.rmSync(path.join(home, entry), { recursive: true, force: true }) } catch {}
    }
    fs.rmSync(home, { recursive: true, force: true })
  } catch {}
}

async function fail(error) {
  if (quitting) return
  quitting = true
  log(error)
  flushLogSync()
  if (!smoke) dialog.showErrorBox('本地引擎启动或运行失败', (error?.message || String(error)) + '\n日志文件 ' + logFile)
  else console.error(error, logFile)
  try { host?.stdin.end() } catch {}
  if (smoke) {
    if (exited) await waitExited(2000)
    killBackend()
    try { if (win && !win.isDestroyed()) win.destroy() } catch {}
    try { if (splash && !splash.isDestroyed()) splash.destroy() } catch {}
    cleanupSmokeDir()
  }
  try { tray?.destroy() } catch {}
  app.exit(1)
}

function isExistingFile(filePath) {
  if (!filePath) return false
  try { return fs.statSync(filePath).isFile() } catch { return false }
}

function launch() {
  const exeDir = path.dirname(process.execPath)
  const roots = app.isPackaged ? [exeDir] : [path.resolve(__dirname, '..')]
  if (app.isPackaged && path.basename(path.dirname(exeDir)) === 'release' &&
      path.basename(path.resolve(exeDir, '../..')) === 'desktop') {
    roots.push(path.resolve(exeDir, '../../..'))
  }
  const root = roots.find(dir =>
    fs.existsSync(path.join(dir, 'backend/app')) && fs.existsSync(path.join(dir, 'scripts/desktop_backend.py')))
  if (!root) throw Error('请将应用放在包含 backend 和 scripts 的图库目录中')
  const pythonCandidates = [
    (process.env.NAS_CATALOG_PYTHON || '').trim(),
    path.join(root, 'python/python.exe'),
    path.join(root, 'backend/.venv/Scripts/python.exe'),
  ]
  if (!app.isPackaged) {
    pythonCandidates.push((process.env.PYTHON_BIN || '').trim())
  }
  const python = pythonCandidates.find(isExistingFile)
  if (!python) throw Error('找不到 Python 运行环境')
  const supervisor = app.isPackaged ? path.join(process.resourcesPath, 'BackendHost.exe')
    : path.join(__dirname, 'supervisor/BackendHost.exe')
  const portable = !smoke && ['config.json', 'library_data', 'portable.flag'].some(p => fs.existsSync(path.join(root, p)))
  const envConfig = (process.env.NAS_CATALOG_CONFIG || '').trim()
  const config = envConfig || path.join(portable ? root : home, 'config.json')
  started = false
  shutdownRequested = false
  host = spawn(supervisor, ['--parent-pid', String(process.pid), '--cwd', root, '--', python,
    '-B', '-X', 'utf8', 'scripts/desktop_backend.py', '--desktop-token-stdin'], {
    cwd: root, windowsHide: true,
    env: { ...process.env, NAS_CATALOG_CONFIG: config, NAS_CATALOG_PORT: '0' }
  })
  host.stderr.on('data', log)
  host.stdin.on('error', log)
  exited = new Promise(resolve => {
    host.once('error', () => resolve(-1))
    host.once('exit', (code, signal) => {
      resolve(code)
      if (shutdownRequested && code === 0 && !quitting && !closing) {
        finishCleanExit()
        return
      }
      if (started && !quitting && !closing) {
        void fail(Error('本地引擎已退出 (' + (code ?? signal ?? 'unknown') + ')'))
      }
    })
  })
  return new Promise((resolve, reject) => {
    let settled = false
    const rl = createInterface({ input: host.stdout })
    const finish = (fn, value) => {
      if (settled) return
      settled = true
      clearTimeout(timeout)
      rl.close()
      host.stdout?.resume()
      fn(value)
    }
    const timeout = setTimeout(() => finish(reject, Error('本地引擎启动超时')), 45000)
    host.once('error', err => finish(reject, err))
    host.once('close', code => finish(reject, Error('本地引擎提前退出 (' + code + ')')))
    rl.on('line', line => {
      let event
      try { event = JSON.parse(line) } catch { return }
      if (event.ready && Number.isInteger(event.port) && event.port > 0 && event.port <= 65535) {
        finish(resolve, 'http://127.0.0.1:' + event.port)
      } else if (event.ready === false) {
        finish(reject, Error(event.error || '本地引擎初始化失败'))
      }
    })
    host.stdin.write(token + '\n')
  })
}

function restoreBounds() {
  let saved = {}
  try { saved = JSON.parse(fs.readFileSync(stateFile, 'utf8')) || {} } catch {}
  const valid = ['x', 'y', 'width', 'height'].every(k => Number.isSafeInteger(saved[k]))
    && saved.width > 0 && saved.height > 0
  const area = (valid ? screen.getDisplayMatching(saved) : screen.getPrimaryDisplay()).workArea
  const minWidth = Math.min(area.width, 1100), minHeight = Math.min(area.height, 700)
  const clamp = (v, min, max) => Math.max(min, Math.min(v, max))
  const width = clamp(valid ? saved.width : 1440, minWidth, area.width)
  const height = clamp(valid ? saved.height : 900, minHeight, area.height)
  const x = clamp(valid ? saved.x : area.x + Math.floor((area.width - width) / 2), area.x, area.x + area.width - width)
  const y = clamp(valid ? saved.y : area.y + Math.floor((area.height - height) / 2), area.y, area.y + area.height - height)
  return { bounds: { width, height, minWidth, minHeight, x, y }, maximized: saved.maximized === true }
}

function show() {
  const target = win || splash
  if (!target || target.isDestroyed()) return
  if (target.isMinimized()) target.restore()
  target.show()
  target.focus()
}

async function request(endpoint, method = 'GET', timeoutMs = 8000) {
  const response = await fetch(origin + '/api/system/' + endpoint, {
    method, headers: { 'X-Desktop-Token': token }, redirect: 'error', signal: AbortSignal.timeout(timeoutMs)
  })
  if (!response.ok) {
    let detail = ''
    try {
      const body = await response.json()
      if (body && body.detail) detail = String(body.detail)
    } catch {}
    const err = new Error(detail || ('本地引擎请求失败 ' + response.status))
    err.status = response.status
    throw err
  }
  return response.json()
}

function saveWindowState() {
  if (smoke || !win || win.isDestroyed()) return
  try {
    fs.writeFileSync(stateFile, JSON.stringify({ ...win.getNormalBounds(), maximized: win.isMaximized() }))
  } catch (e) {
    log(e)
  }
}

async function showCloseDialog(options) {
  const parent = win && !win.isDestroyed() ? win : null
  return parent ? dialog.showMessageBox(parent, options) : dialog.showMessageBox(options)
}

function killBackend() {
  try { host?.stdin.end() } catch {}
  try { if (host && host.exitCode === null && host.signalCode === null) host.kill() } catch {}
}

function finishCleanExit() {
  if (quitting) return
  quitting = true
  if (smoke) {
    try { if (win && !win.isDestroyed()) win.destroy() } catch {}
    try { if (splash && !splash.isDestroyed()) splash.destroy() } catch {}
  }
  try { tray?.destroy() } catch {}
  flushLogSync()
  cleanupSmokeDir()
  app.exit(0)
}

function forceExitNow() {
  saveWindowState()
  if (quitting) return
  quitting = true
  killBackend()
  if (smoke) {
    try { if (win && !win.isDestroyed()) win.destroy() } catch {}
    try { if (splash && !splash.isDestroyed()) splash.destroy() } catch {}
  }
  try { tray?.destroy() } catch {}
  flushLogSync()
  cleanupSmokeDir()
  app.exit(0)
}

function isHostExited() {
  return !host || host.exitCode !== null || host.signalCode !== null
}

async function handleHostAlreadyExited(fallbackError) {
  if (!isHostExited()) return false
  if (host && host.exitCode === 0 && (!smoke || shutdownRequested)) {
    finishCleanExit()
    return true
  }
  if (shutdownRequested && !smoke) {
    log('本地引擎在关停期间退出 (' + (host?.exitCode ?? host?.signalCode ?? 'unknown') + ')')
    finishCleanExit()
    return true
  }
  await fail(fallbackError || Error('本地引擎已退出 (' + (host?.exitCode ?? host?.signalCode ?? 'unknown') + ')'))
  return true
}

async function waitExited(timeoutMs) {
  if (!exited) return -1
  const ac = new AbortController()
  try {
    return await Promise.race([
      exited,
      delay(timeoutMs, WAIT_TIMEOUT, { signal: ac.signal }).catch(() => WAIT_TIMEOUT),
    ])
  } finally {
    ac.abort()
  }
}

async function waitForShutdownOrPrompt() {
  while (true) {
    if (await handleHostAlreadyExited()) return
    const code = await waitExited(10000)
    if (code !== WAIT_TIMEOUT) {
      if (code !== 0 && smoke) {
        await fail(Error('引擎退出失败 ' + code))
        return
      }
      if (code !== 0) log('本地引擎在关停期间退出 (' + code + ')')
      finishCleanExit()
      return
    }
    if (await handleHostAlreadyExited()) return
    if (smoke) {
      await fail(Error('本地引擎停止超时'))
      return
    }
    log('本地引擎停止超时，等待用户决定继续等待或强制停止')
    show()
    const { response } = await showCloseDialog({
      type: 'warning',
      message: '本地引擎正在安全停止，尚未完全退出',
      detail: '后台可能正在完成数据库写入或清理任务。停止指令已发出，无法取消退出；您可以继续等待 10 秒，或选择强制停止并退出。',
      buttons: ['继续等待安全停止', '强制停止并退出'],
      defaultId: 0,
      cancelId: 0,
    })
    if (await handleHostAlreadyExited()) return
    if (response === 1) {
      forceExitNow()
      return
    }
  }
}

async function abortStartup() {
  if (quitting || closing) return
  quitting = true
  closing = true
  try { host?.stdin.end() } catch {}
  if (exited) await waitExited(5000)
  killBackend()
  try { if (splash && !splash.isDestroyed()) splash.destroy() } catch {}
  try { tray?.destroy() } catch {}
  flushLogSync()
  cleanupSmokeDir()
  app.exit(0)
}

async function forceQuit() {
  saveWindowState()
  quitting = true
  try { host?.stdin.end() } catch {}
  if (exited) await waitExited(3000)
  killBackend()
  if (smoke) {
    try { if (win && !win.isDestroyed()) win.destroy() } catch {}
    try { if (splash && !splash.isDestroyed()) splash.destroy() } catch {}
  }
  try { tray?.destroy() } catch {}
  flushLogSync()
  cleanupSmokeDir()
  app.exit(0)
}

async function close() {
  if (closing || quitting) return
  closing = true
  try {
    if (shutdownRequested) {
      await waitForShutdownOrPrompt()
      return
    }
    if (await handleHostAlreadyExited()) return
    let status
    try {
      status = await request('status', 'GET', 8000)
    } catch (error) {
      if (await handleHostAlreadyExited(error)) return
      if (smoke) return await fail(error)
      log(error)
      show()
      const { response } = await showCloseDialog({
        type: 'warning',
        message: '本地引擎暂时响应较慢',
        detail: '后台可能正在执行扫描、同步或数据库写入。建议最小化到托盘等待完成，或选择强制停止并退出。',
        buttons: ['最小化到托盘', '强制停止并退出', '取消'],
        defaultId: 0,
        cancelId: 2,
      })
      if (isHostExited()) {
        if (response === 1 && !smoke) {
          forceExitNow()
          return
        }
        await handleHostAlreadyExited()
        return
      }
      if (response === 0 && win && !win.isDestroyed()) win.hide()
      if (response === 1) await forceQuit()
      return
    }
    if (await handleHostAlreadyExited()) return
    if (!smoke && (status.busy || status.transfer?.active || status.learning?.running || status.learning?.queued)) {
      show()
      const { response } = await showCloseDialog({
        type: 'question',
        message: '当前有后台任务正在运行',
        buttons: ['最小化到托盘', '安全停止并退出', '取消'],
        defaultId: 0,
        cancelId: 2,
      })
      if (await handleHostAlreadyExited()) return
      if (response === 0 && win && !win.isDestroyed()) win.hide()
      if (response !== 1) return
    }
    saveWindowState()
    if (await handleHostAlreadyExited()) return
    try {
      await request('shutdown', 'POST', 8000)
    } catch (error) {
      if (await handleHostAlreadyExited(error)) return
      if (smoke) return await fail(error)
      if (error?.status === 409 || (typeof error?.status === 'number' && error.status >= 400 && error.status < 500)) {
        throw error
      }
      log(error)
    }
    shutdownRequested = true
    try { host?.stdin.end() } catch {}
    await waitForShutdownOrPrompt()
  } catch (error) {
    if (await handleHostAlreadyExited(error)) return
    if (smoke) return await fail(error)
    log(error)
    if (shutdownRequested) {
      forceExitNow()
      return
    }
    show()
    const { response } = await showCloseDialog({
      type: 'warning',
      message: '本地引擎暂未完成安全停止',
      detail: (error?.message ? error.message + '\n' : '') + '建议最小化到托盘等待完成，或选择强制停止并退出。',
      buttons: ['最小化到托盘', '强制停止并退出', '取消'],
      defaultId: 0,
      cancelId: 2,
    })
    if (isHostExited()) {
      if (response === 1 && !smoke) {
        forceExitNow()
        return
      }
      await handleHostAlreadyExited()
      return
    }
    if (response === 0 && win && !win.isDestroyed()) win.hide()
    if (response === 1) await forceQuit()
  } finally {
    closing = false
  }
}

async function start() {
  Menu.setApplicationMenu(null)
  splash = new BrowserWindow({ width: 420, height: 260, frame: false, resizable: false, icon })
  splash.on('close', e => {
    if (!win && !quitting) {
      e.preventDefault()
      void abortStartup()
    }
  })
  await splash.loadFile(path.join(__dirname, 'splash.html'))
  if (quitting) return
  origin = await launch()
  started = true
  if (quitting) return
  if (isHostExited() && !closing) {
    throw Error('本地引擎已退出 (' + (host?.exitCode ?? host?.signalCode ?? 'unknown') + ')')
  }
  session.defaultSession.webRequest.onBeforeSendHeaders({ urls: [origin + '/*'] }, (details, done) => {
    try {
      if (new URL(details.url).origin === origin) details.requestHeaders['X-Desktop-Token'] = token
    } catch {}
    done({ requestHeaders: details.requestHeaders })
  })
  const { bounds, maximized } = restoreBounds()
  win = new BrowserWindow({ ...bounds, show: false, icon, webPreferences: {
    preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true
  } })
  const contents = win.webContents
  for (const event of ['will-navigate', 'will-redirect', 'will-frame-navigate']) {
    contents.on(event, (e, url) => {
      const target = typeof url === 'string' ? url : e.url
      try {
        if (new URL(target).origin !== origin) e.preventDefault()
      } catch {
        e.preventDefault()
      }
    })
  }
  contents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://docs.github.com/')) shell.openExternal(url).catch(log)
    return { action: 'deny' }
  })
  contents.on('context-menu', (_e, params) => {
    const flags = params.editFlags || {}
    const template = []
    if (params.isEditable) {
      template.push(
        { label: '剪切', enabled: Boolean(flags.canCut), click: () => contents.cut() },
        { label: '复制', enabled: Boolean(flags.canCopy), click: () => contents.copy() },
        { label: '粘贴', enabled: Boolean(flags.canPaste), click: () => contents.paste() },
        { type: 'separator' },
        { label: '全选', enabled: Boolean(flags.canSelectAll), click: () => contents.selectAll() },
      )
    } else if (params.selectionText) {
      template.push(
        { label: '复制', enabled: Boolean(flags.canCopy), click: () => contents.copy() },
      )
    }
    if (template.length > 0 && win && !win.isDestroyed()) {
      Menu.buildFromTemplate(template).popup({ window: win })
    }
  })
  contents.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown' || input.isAutoRepeat) return
    if (input.key === 'F12') {
      contents.toggleDevTools()
      e.preventDefault()
      return
    }
    if (!input.control || input.alt || input.meta) return
    const key = input.key.toLowerCase()
    if (key === 'r') {
      contents.reload()
      e.preventDefault()
    } else if (key === '=' || key === '+' || input.code === 'Equal' || input.code === 'NumpadAdd') {
      contents.setZoomLevel(Math.min(4, contents.getZoomLevel() + 0.5))
      e.preventDefault()
    } else if (key === '-' || key === '_' || input.code === 'Minus' || input.code === 'NumpadSubtract') {
      contents.setZoomLevel(Math.max(-4, contents.getZoomLevel() - 0.5))
      e.preventDefault()
    } else if (key === '0' || input.code === 'Digit0' || input.code === 'Numpad0') {
      contents.setZoomLevel(0)
      e.preventDefault()
    }
  })
  contents.on('render-process-gone', async (_e, details) => {
    if (quitting || closing) return
    const reason = details?.reason || 'unknown'
    log('Renderer process gone: ' + reason)
    if (smoke) {
      await fail(Error('页面渲染进程异常退出: ' + reason))
      return
    }
    const { response } = await showCloseDialog({
      type: 'error',
      message: '页面渲染进程意外中断',
      detail: '原因：' + reason + '\n您可以尝试重新加载页面，或安全退出应用。',
      buttons: ['重新加载', '退出应用'],
      defaultId: 0,
      cancelId: 1,
    })
    if (quitting || closing) return
    if (await handleHostAlreadyExited()) return
    if (response === 0 && win && !win.isDestroyed()) {
      win.loadURL(origin).catch(fail)
    } else {
      void close()
    }
  })
  ipcMain.on('minimize-to-tray', e => { if (e.sender === contents && win && !win.isDestroyed()) win.hide() })
  tray = new Tray(icon)
  tray.setToolTip('人物分类图库')
  tray.setContextMenu(Menu.buildFromTemplate([{ label: '显示窗口', click: show }, { label: '退出应用', click: close }]))
  tray.on('click', show)
  win.on('minimize', () => {})
  win.on('close', e => { if (!quitting) { e.preventDefault(); void close() } })
  let loadFailed = null
  if (smoke) {
    contents.on('did-fail-load', (_e, errorCode, errorDescription, validatedURL, isMainFrame) => {
      if (isMainFrame) {
        loadFailed = Error(`页面加载失败 (${errorCode}): ${errorDescription} ${validatedURL || ''}`.trim())
      }
    })
  }
  await win.loadURL(origin)
  if (quitting) return
  if (maximized) win.maximize()
  win.show()
  if (splash && !splash.isDestroyed()) splash.destroy()
  if (smoke) {
    if (loadFailed) throw loadFailed
    const ok = await contents.executeJavaScript(`(async () => {
      if (document.title !== '人物分类图库') return { ok: false, reason: 'title:' + document.title }
      const deadline = Date.now() + 5000
      while (Date.now() < deadline) {
        const root = document.querySelector('#root')
        if (root && root.childElementCount > 0) break
        await new Promise(r => setTimeout(r, 50))
      }
      const root = document.querySelector('#root')
      if (!root || root.childElementCount <= 0) return { ok: false, reason: 'empty-root' }
      const resp = await fetch('/api/system/info')
      if (!resp.ok) return { ok: false, reason: 'info-http-' + resp.status }
      const info = await resp.json()
      return { ok: Boolean(info && info.desktop_mode), reason: info && info.desktop_mode ? 'ok' : 'not-desktop-mode' }
    })()`)
    if (loadFailed) throw loadFailed
    if (!ok || !ok.ok) throw Error('页面验证失败: ' + (ok?.reason || 'unknown'))
    await close()
  }
}

app.setAppUserModelId('com.passen.nasphotocatalog')
if (!app.requestSingleInstanceLock()) {
  cleanupSmokeDir()
  app.exit(smoke ? 1 : 0)
} else {
  app.on('second-instance', show)
  app.on('window-all-closed', () => {
    if (!quitting) void (win ? close() : abortStartup())
  })
  app.on('before-quit', e => {
    if (!quitting) {
      e.preventDefault()
      void (win ? close() : abortStartup())
    }
  })
  app.whenReady().then(start).catch(fail)
}

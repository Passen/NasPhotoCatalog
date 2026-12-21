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
let win, splash, tray, host, exited, origin, closing = false, quitting = false

function log(message) {
  fs.appendFileSync(logFile, String(message) + '\n')
}

function fail(error) {
  if (quitting) return
  quitting = true
  log(error.stack || error)
  if (!smoke) dialog.showErrorBox('本地引擎启动或运行失败', error.message + '\n日志文件 ' + logFile)
  else console.error(error, logFile)
  host?.stdin.end()
  app.exit(1)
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
  const python = [path.join(root, 'python/python.exe'), path.join(root, 'backend/.venv/Scripts/python.exe'),
    'D:/Agy-Work/AutoSelectZP/backend/.venv/Scripts/python.exe'].find(p => fs.existsSync(p))
  if (!python) throw Error('找不到 Python 运行环境')
  const supervisor = app.isPackaged ? path.join(process.resourcesPath, 'BackendHost.exe')
    : path.join(__dirname, 'supervisor/BackendHost.exe')
  const portable = !smoke && ['config.json', 'library_data', 'portable.flag'].some(p => fs.existsSync(path.join(root, p)))
  const config = path.join(portable ? root : home, 'config.json')
  host = spawn(supervisor, ['--parent-pid', String(process.pid), '--cwd', root, '--', python,
    '-B', '-X', 'utf8', 'scripts/desktop_backend.py', '--desktop-token-stdin'], {
    cwd: root, windowsHide: true,
    env: { ...process.env, NAS_CATALOG_CONFIG: config, NAS_CATALOG_PORT: '0' }
  })
  host.stderr.on('data', log)
  host.stdin.on('error', log)
  exited = new Promise(resolve => host.once('exit', code => {
    resolve(code)
    if (!quitting && !closing) fail(Error('本地引擎已退出 (' + code + ')'))
  }))
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(Error('本地引擎启动超时')), 45000)
    host.once('error', reject)
    createInterface({ input: host.stdout }).on('line', line => {
      let event
      try { event = JSON.parse(line) } catch { return }
      if (event.ready && Number.isInteger(event.port) && event.port > 0 && event.port <= 65535) {
        clearTimeout(timeout)
        resolve('http://127.0.0.1:' + event.port)
      } else if (event.ready === false) reject(Error(event.error))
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

async function request(endpoint, method = 'GET') {
  const response = await fetch(origin + '/api/system/' + endpoint, {
    method, headers: { 'X-Desktop-Token': token }, redirect: 'error', signal: AbortSignal.timeout(4000)
  })
  if (!response.ok) throw Error('本地引擎请求失败 ' + response.status)
  return response.json()
}

async function close() {
  if (closing || quitting) return
  closing = true
  try {
    const status = await request('status')
    if (!smoke && (status.busy || status.transfer.active || status.learning.running || status.learning.queued)) {
      show()
      const { response } = await dialog.showMessageBox(win, {
        type: 'question', message: '当前有后台任务正在运行',
        buttons: ['最小化到托盘', '安全停止并退出', '取消'], defaultId: 0, cancelId: 2
      })
      if (response === 0) win.hide()
      if (response !== 1) return
    }
    if (!smoke) fs.writeFileSync(stateFile, JSON.stringify({ ...win.getNormalBounds(), maximized: win.isMaximized() }))
    await request('shutdown', 'POST')
    host.stdin.end()
    const code = await Promise.race([exited, delay(5000, -1)])
    if (code !== 0 && smoke) throw Error('引擎退出失败 ' + code)
    quitting = true
    tray?.destroy()
    app.exit(0)
  } catch (error) {
    if (smoke || host.exitCode !== null) return fail(error)
    log(error)
    dialog.showErrorBox('暂时无法退出', '请等待当前操作完成后重试。')
  } finally {
    closing = false
  }
}

async function start() {
  Menu.setApplicationMenu(null)
  splash = new BrowserWindow({ width: 420, height: 260, frame: false, resizable: false, icon })
  await splash.loadFile(path.join(__dirname, 'splash.html'))
  origin = await launch()
  session.defaultSession.webRequest.onBeforeSendHeaders({ urls: [origin + '/*'] }, (details, done) => {
    if (new URL(details.url).origin === origin) details.requestHeaders['X-Desktop-Token'] = token
    done({ requestHeaders: details.requestHeaders })
  })
  const { bounds, maximized } = restoreBounds()
  win = new BrowserWindow({ ...bounds, show: false, icon, webPreferences: {
    preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true
  } })
  const contents = win.webContents
  for (const event of ['will-navigate', 'will-redirect', 'will-frame-navigate']) {
    contents.on(event, (e, url) => {
      if (new URL(typeof url === 'string' ? url : e.url).origin !== origin) e.preventDefault()
    })
  }
  contents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://docs.github.com/')) shell.openExternal(url).catch(log)
    return { action: 'deny' }
  })
  contents.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown' || input.isAutoRepeat) return
    if (input.key === 'F12') contents.toggleDevTools()
    if (input.control && input.key.toLowerCase() === 'r') contents.reload()
  })
  ipcMain.on('minimize-to-tray', e => { if (e.sender === contents) win.hide() })
  tray = new Tray(icon)
  tray.setToolTip('人物分类图库')
  tray.setContextMenu(Menu.buildFromTemplate([{ label: '显示窗口', click: show }, { label: '退出应用', click: close }]))
  tray.on('click', show)
  win.on('close', e => { if (!quitting) { e.preventDefault(); void close() } })
  await win.loadURL(origin)
  if (maximized) win.maximize()
  win.show()
  splash.destroy()
  if (smoke) {
    const ok = await contents.executeJavaScript("document.title === '人物分类图库' && fetch('/api/system/info').then(r => r.ok && r.json()).then(info => info.desktop_mode)")
    if (!ok) throw Error('页面验证失败')
    await close()
  }
}

app.setAppUserModelId('com.passen.nasphotocatalog')
if (!app.requestSingleInstanceLock()) app.exit(smoke ? 1 : 0)
else {
  app.on('second-instance', show)
  app.on('before-quit', e => { if (win && !quitting) { e.preventDefault(); void close() } })
  app.whenReady().then(start).catch(fail)
}

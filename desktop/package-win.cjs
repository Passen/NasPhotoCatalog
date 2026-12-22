const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { packager } = require('@electron/packager')

const supervisorSrc = path.join(__dirname, 'supervisor', 'BackendHost.cs')
const supervisorExe = path.join(__dirname, 'supervisor', 'BackendHost.exe')

function ensureSupervisor() {
  if (!fs.existsSync(supervisorSrc)) {
    throw new Error('找不到看门狗源码: ' + supervisorSrc)
  }
  const srcMtime = fs.statSync(supervisorSrc).mtimeMs
  const exeExists = fs.existsSync(supervisorExe)
  const needsBuild = !exeExists || fs.statSync(supervisorExe).mtimeMs < srcMtime
  if (!needsBuild) return

  const windir = process.env.WINDIR || 'C:\\Windows'
  const cscCandidates = [
    path.join(windir, 'Microsoft.NET', 'Framework64', 'v4.0.30319', 'csc.exe'),
    path.join(windir, 'Microsoft.NET', 'Framework', 'v4.0.30319', 'csc.exe'),
  ]
  const csc = cscCandidates.find(p => fs.existsSync(p))
  if (!csc) {
    throw new Error(
      (exeExists ? 'BackendHost.exe 已过期且' : 'BackendHost.exe 缺失且') +
      '未找到 .NET 4.0 编译器 csc.exe: ' + cscCandidates.join(', ')
    )
  }
  console.log('Compiling BackendHost.exe with', csc)
  execFileSync(csc, [
    '/nologo',
    '/optimize+',
    '/target:winexe',
    '/out:' + supervisorExe,
    supervisorSrc,
  ], { stdio: 'inherit' })
  if (!fs.existsSync(supervisorExe)) {
    throw new Error('BackendHost.exe 编译后仍不存在: ' + supervisorExe)
  }
}

ensureSupervisor()

const cacheBase = process.env.LOCALAPPDATA || os.tmpdir()
const cache = path.join(cacheBase, 'electron', 'Cache')
const archive = 'electron-v' + require('electron/package.json').version + '-win32-x64.zip'
const electronZipDir = fs.existsSync(cache) && fs.readdirSync(cache)
  .map(name => path.join(cache, name)).find(dir => fs.existsSync(path.join(dir, archive)))

packager({
  electronZipDir: electronZipDir || undefined,
  dir: __dirname, out: path.join(__dirname, 'release'), platform: 'win32', arch: 'x64',
  name: 'NasPhotoCatalog', executableName: 'NasPhotoCatalog', asar: true,
  icon: path.join(__dirname, 'assets/app.ico'),
  extraResource: [supervisorExe],
  ignore: [/^\/(release|supervisor|dist|node_modules|package-win\.cjs|package-lock\.json)(\/|$)/],
  overwrite: true,
}).then(console.log).catch(error => { console.error(error); process.exitCode = 1 })

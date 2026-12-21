const path = require('node:path')
const { packager } = require('@electron/packager')
const fs = require('node:fs')
const cache = path.join(process.env.LOCALAPPDATA, 'electron/Cache')
const archive = 'electron-v' + require('electron/package.json').version + '-win32-x64.zip'
const electronZipDir = fs.existsSync(cache) && fs.readdirSync(cache)
  .map(name => path.join(cache, name)).find(dir => fs.existsSync(path.join(dir, archive)))

packager({
  electronZipDir: electronZipDir || undefined,
  dir: __dirname, out: path.join(__dirname, 'release'), platform: 'win32', arch: 'x64',
  name: 'NasPhotoCatalog', executableName: 'NasPhotoCatalog', asar: true,
  icon: path.join(__dirname, 'assets/app.ico'),
  extraResource: [path.join(__dirname, 'supervisor/BackendHost.exe')],
  ignore: [/^\/(release|supervisor|dist|node_modules)(\/|$)/],
  overwrite: true
}).then(console.log).catch(error => { console.error(error); process.exitCode = 1 })

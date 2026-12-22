const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const readline = require('node:readline')
const { chromium } = require('playwright')

const ROOT = path.resolve(__dirname, '../..')
const PY = process.env.PYTHON_BIN || path.join(ROOT, 'backend', '.venv', 'Scripts', 'python.exe')
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'

const SERVER = `
import json, os, sys, tempfile, threading
from pathlib import Path
import cv2, numpy as np, uvicorn

with tempfile.TemporaryDirectory(prefix='npc-ui-') as d:
    tmp = Path(d)
    cfg = tmp / 'config.json'
    root = tmp / 'shared'
    (root / 'day').mkdir(parents=True)
    cfg.write_text(json.dumps({
        'library_dir': str(tmp / 'lib'),
        'models_dir': str(tmp / 'empty-weights'),
        'catalog_role': 'workspace',
        'photo_root': str(tmp / 'other'),
        'index_share': str(tmp / 'other' / '_NasPhotoCatalog'),
    }), encoding='utf-8')
    os.environ['NAS_CATALOG_CONFIG'] = str(cfg)
    sys.path.insert(0, str(Path(${JSON.stringify(ROOT)}) / 'backend'))

    from app.runtime import runtime
    from app.services import library
    from app.services.face_engine import FaceEngine
    from app.main import app

    def stub_detect(self, img, pid, lib, settings):
        crop = f'cache/faces/{pid[:16]}.webp'
        library.save_webp(img[:160, :160], lib / crop)
        vec = np.zeros(512, dtype=np.float32)
        vec[int(pid[:4], 16) % 512] = 1.0
        return [{
            'id': f'face_{pid[:12]}', 'x': 0.25, 'y': 0.2, 'w': 0.2, 'h': 0.25,
            'det_score': 0.96, 'sharpness': 120.0, 'salience_score': 0.9,
            'yaw': 2.0, 'pitch': 1.0, 'is_background': False, 'crop_rel_path': crop,
            'embedding': vec,
        }]

    FaceEngine.detect_and_analyze = stub_detect
    for i in range(2):
        img = np.full((600, 900, 3), (60 + i * 25, 110, 165), dtype=np.uint8)
        cv2.rectangle(img, (220, 140), (680, 440), (225, 225, 225), -1)
        cv2.circle(img, (450, 290), 75, (140, 170, 200), -1)
        (tmp / f'photo{i}.jpg').write_bytes(cv2.imencode('.jpg', img)[1].tobytes())
    (root / 'day' / 'test.jpg').write_bytes((tmp / 'photo0.jpg').read_bytes())

    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, access_log=False))
    def stop():
        sys.stdin.read()
        server.should_exit = True
    threading.Thread(target=stop, daemon=True).start()
    print(json.dumps({'tmp': str(tmp)}), flush=True)
    try:
        server.run()
    finally:
        runtime.db.close()
`

async function run() {
  const server = spawn(PY, ['-B', '-X', 'utf8', '-c', SERVER], { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true })
  const tmpPromise = new Promise((resolve, reject) => {
    const rl = readline.createInterface({ input: server.stdout })
    rl.once('line', (line) => { rl.close(); resolve(JSON.parse(line).tmp) })
    server.once('exit', (code) => reject(new Error(`Server exited ${code}`)))
  })
  const urlPromise = new Promise((resolve, reject) => {
    server.stderr.on('data', (data) => {
      const m = data.toString().match(/http:\/\/127\.0\.0\.1:\d+/)
      if (m) resolve(m[0])
      else if (!data.toString().startsWith('INFO')) process.stderr.write(data)
    })
    server.once('exit', (code) => reject(new Error(`Server exited ${code}`)))
    setTimeout(() => reject(new Error('Server startup timeout')), 20000).unref()
  })
  const [temp, url] = await Promise.all([tmpPromise, urlPromise])
  const root = path.join(temp, 'shared')
  const share = path.join(root, '_NasPhotoCatalog')
  const previous = path.join(temp, 'other')
  const originalBytes = [0, 1].map((i) => fs.readFileSync(path.join(temp, `photo${i}.jpg`)))

  let browser
  try {
    browser = await chromium.launch({ executablePath: CHROME, headless: true })
    const page = await browser.newPage({ viewport: { width: 1360, height: 860 } })
    const errors = []
    page.on('pageerror', (e) => errors.push(e.message))
    page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()) })

    const btn = (name) => page.getByRole('button', { name, exact: true })
    const untilCount = (count) => page.waitForFunction((n) => document.querySelectorAll('.photo-open').length === n, count)
    const idle = () => page.waitForFunction(() => document.querySelector('.rail-sources h2 button')?.disabled === false)
    const chooseDir = (p) => btn('查看目录 ' + p).click()

    await page.goto(url, { waitUntil: 'networkidle' })
    const source = page.getByLabel('NAS 原片路径')
    const target = page.getByLabel('NAS 共享索引路径')
    await source.fill(root)
    assert.equal(await page.title(), '人物分类图库')
    assert.equal(await target.inputValue(), share)
    await target.fill(path.join(temp, 'custom'))
    await source.fill(previous)
    assert.equal(await target.inputValue(), path.join(temp, 'custom'))
    await source.fill(root)
    await target.fill(share)
    await btn('直接从 NAS 同步现有图库（免重扫）').waitFor()
    await btn('首次建库：保存路径并扫描原片与人脸').click()
    await page.locator('.nas-setup').waitFor({ state: 'detached', timeout: 30000 })
    assert.equal(await page.getByRole('button', { name: /精选|重新评估|已筛除|连拍组/ }).count(), 0)

    await page.locator('.photo-open').first().click()
    const viewer = page.getByRole('dialog', { name: '原片预览' })
    await viewer.waitFor()
    await viewer.getByRole('button', { name: '定位原图' }).waitFor()
    assert.equal(await viewer.getByText('曝光').count(), 0)
    await page.keyboard.press('Escape')
    await viewer.waitFor({ state: 'hidden' })

    await idle()
    await btn('设置').click()
    await btn('资料库健康 · 问题原片').click()
    await btn('排查未入库/损坏原片').waitFor()
    const audited = page.waitForResponse(r=>r.url().endsWith('/issues/audit'))
    await btn('排查未入库/损坏原片').click()
    assert.ok((await audited).ok())
    await page.getByRole('dialog').getByText(/已核对 1 组原片/).waitFor()
    await btn('关闭').click()
    const frequent = page.waitForResponse(r=>r.url().includes('/clusters?tier=frequent'))
    await page.locator('.sidebar nav button').filter({hasText:'人物'}).click()
    assert.deepEqual(await (await frequent).json(), [])
    await page.locator('.review-tabs [aria-pressed=true]').filter({hasText:'高频未知人物'}).waitFor()
    await btn('疑似同人合并').click()
    await page.getByText('暂无疑似同人分组').waitFor()
    await page.locator('.review-tabs button').filter({hasText:'单脸收件箱'}).click()
    await page.getByLabel('全选当前页').check()
    await btn('批量标为路人 (1)').waitFor()
    await btn('NAS 图库').click()

    const preview = async () => {
      await btn('设置').click()
      await btn('高级兼容 · 发布 v2 索引').click()
      const dialog = page.getByRole('dialog', { name: '确认保存到 NAS' })
      await dialog.waitFor()
      return dialog.innerText()
    }
    assert.match(await preview(), /预计 NAS 总占用空间[\s\S]*MB[\s\S]*本次增量写入/)
    assert.ok(!fs.existsSync(share))
    await btn('取消').click()
    assert.ok(!fs.existsSync(share))
    const sync = async () => {
      const response = page.waitForResponse(r => r.url().endsWith('/sync/run'))
      await page.getByRole('button', {name:/^双向同步 NAS/}).click()
      const result = await response
      assert.ok(result.ok(),await result.text())
      return result.json()
    }
    assert.ok((await sync()).bootstrapped_remote)
    assert.ok((await sync()).unchanged)
    console.log('NAS setup, issue list, layered review, bootstrap and unchanged sync OK')

    // Whole-root discovered folder remove, persist, skip, restore and retain original bytes
    await idle()
    assert.equal(await page.locator('.album-row').count(), 0)
    const originalDay = path.join(root, 'day', 'test.jpg')
    const dayBytes = fs.readFileSync(originalDay)
    await btn('查看目录 day').hover()
    await btn('移出图库 day').click()
    assert.match(await page.locator('dialog').innerText(), /跳过此目录/)
    await btn('确认移出').click()
    await untilCount(0)
    await page.locator('.ignored-folders summary').waitFor()
    await page.reload()
    await btn('全部扫描').click()
    await idle()
    await untilCount(0)
    assert.equal(await btn('查看目录 day').count(), 0)
    await page.locator('.ignored-folders summary').click()
    await btn('重新添加 day').click()
    await untilCount(1)
    await idle()
    await btn('刷新扫描 day').waitFor()
    assert.deepEqual(fs.readFileSync(originalDay), dayBytes)
    console.log('Automatic root folders remove, persist, skip, restore and retain original bytes OK')

    // Multi-folder publisher + reader sync + pagination + People Wall
    const multi = path.join(temp, 'multi')
    for (const [i, name] of ['东/教研/第一场/分会场', '西', '备用', '不选'].entries()) {
      fs.mkdirSync(path.join(multi, name), { recursive: true })
      fs.writeFileSync(path.join(multi, name, `${i}.jpg`), Buffer.concat([originalBytes[i % 2], Buffer.from([i])]))
    }
    const selectRoot = async (role) => {
      const r = await page.request.patch(url + '/api/system/settings', {
        data: { library_dir: path.join(temp, role), catalog_role: 'workspace', photo_root: multi, index_share: path.join(multi, '_NasPhotoCatalog') },
      })
      assert.ok(r.ok(), await r.text())
      await page.reload()
    }

    await selectRoot('publisher')
    for (const name of ['东/教研', '西']) {
      await btn('＋ 添加子文件夹').click()
      await page.getByLabel('子文件夹路径').fill(name)
      await btn('加入列表').click()
    }
    await btn('首次建库：保存路径并扫描原片与人脸').click()
    await untilCount(2)
    await idle()
    assert.equal(await page.getByText('活动相簿', { exact: true }).count(), 0)
    const filter = page.getByLabel('筛选文件夹')
    const top = '东/教研'
    const child = top + '/第一场'
    const leaf = child + '/分会场'
    const folder = p => btn('查看目录 ' + p)
    assert.equal(await folder(child).count(), 0)
    await btn('展开文件夹 ' + top).click()
    await folder(child).waitFor()
    assert.equal(await folder(leaf).count(), 0)
    assert.equal(await folder(child).locator('span').innerText(), '第一场')
    await untilCount(2)
    // Verify pinned 「全部文件夹」 sits outside scrollable .rail-list + sidebar collapse/expand & resizer
    assert.equal(await page.locator('.all-folders-pin button', { hasText: '全部文件夹' }).count(), 1)
    assert.equal(await page.locator('.rail-sources .rail-list button', { hasText: '全部文件夹' }).count(), 0)
    assert.equal(await page.locator('.sidebar-resizer[role="separator"]').count(), 1)
    await btn('收起左侧栏').click()
    await page.locator('.sidebar.collapsed').waitFor({ state: 'attached' })
    await btn('展开左侧栏').click()
    await page.locator('.sidebar.collapsed').waitFor({ state: 'detached' })

    // Explorer mode on parent folder with subfolders: shows cover card + list toggle + direct-only notice + 1-click expand
    await chooseDir(child)
    await untilCount(0)
    await page.locator('.explorer-direct-empty').waitFor()
    await btn('打开文件夹 ' + leaf).waitFor()
    assert.equal(await page.locator('.explorer-card').count(), 1)
    await btn('紧凑列表').click()
    await page.locator('.explorer-row').waitFor()
    await btn('封面卡片').click()
    await page.locator('.explorer-card').waitFor()
    await btn('打开文件夹 ' + leaf).click()
    await untilCount(1)
    await btn('返回上一级').click()
    await untilCount(0)
    await page.getByRole('button', { name: /显示全部子目录照片/ }).click()
    await untilCount(1)

    await btn('收起文件夹 ' + top).click()
    await untilCount(1)
    await filter.fill('分会场')
    await folder(leaf).waitFor()
    assert.equal(await folder('西').count(), 0)
    await filter.fill('')
    await folder(child).waitFor({ state: 'detached' })
    await folder(top).dblclick()
    await folder(child).waitFor()
    await chooseDir(child)
    await untilCount(0)
    await page.getByRole('button', { name: /显示全部子目录照片/ }).click()
    await untilCount(1)
    assert.equal(await folder(child).getAttribute('aria-pressed'), 'true')
    console.log('Collapsed filesystem tree, pinned all-folders, sidebar resize/collapse, Explorer cards/list, direct-only and manual restore OK')

    await btn('以图搜图').click()
    const reference = page.getByLabel('选择参考图片')
    await reference.setInputFiles(path.join(temp, 'photo0.jpg'))
    const badge = page.locator('.match-badge').first()
    await badge.waitFor()
    assert.match(await badge.innerText(), /\d+% 疑似原图/)
    assert.equal(await page.locator('.photo-open img').first().getAttribute('alt'), '0.jpg')
    await btn('仅当前文件夹').click()
    await page.locator('.visual-scopes [aria-pressed=true]').filter({hasText:'仅当前文件夹'}).waitFor()
    await untilCount(1)
    await page.locator('.photo-open').click()
    await viewer.getByRole('button', { name: '定位原图' }).waitFor()
    assert.equal(await viewer.locator('.nas-viewer-stage img').getAttribute('alt'), '0.jpg')
    await page.keyboard.press('Escape')
    await viewer.waitFor({ state: 'hidden' })
    await btn('导出原片').click()
    assert.match(await page.locator('dialog').innerText(), /搜图结果.*1 张/)
    const exportDir = path.join(temp, 'matched')
    await page.getByLabel('输出目录', { exact: true }).fill(exportDir)
    const exporting = page.waitForResponse(r => r.url().endsWith('/api/photos/export'))
    await btn('开始导出').click()
    const submitted = await exporting
    assert.equal(submitted.request().postDataJSON().photo_ids.length, 1)
    await page.getByText('已导出 1 个原片文件', { exact: true }).waitFor()
    const dest = path.join(exportDir, fs.readdirSync(exportDir)[0])
    assert.deepEqual(fs.readdirSync(dest), ['0.jpg'])
    assert.deepEqual(fs.readFileSync(path.join(dest, '0.jpg')), fs.readFileSync(path.join(multi, child, '分会场', '0.jpg')))
    await btn('退出以图搜图').click()
    await badge.waitFor({state:'detached'})
    await untilCount(1)
    assert.equal(await folder(child).getAttribute('aria-pressed'), 'true')
    console.log('Reference upload, ranked badge, folder scope, result export and exit OK')
    await page.locator('.photo-open').click()
    await viewer.locator('input').fill('周老师')
    await viewer.getByRole('button', { name: '保存', exact: true }).click()
    await page.locator('.rail-people').getByText('周老师').waitFor()
    const other = await browser.newPage({ viewport: { width: 1360, height: 860 } })
    other.on('pageerror', e => errors.push(e.message))
    await other.goto(url)
    await other.locator('.photo-open img[alt="0.jpg"]').click()
    const otherViewer = other.getByRole('dialog', { name: '原片预览' })
    await otherViewer.getByText('已确认', { exact: true }).waitFor()
    const marking = page.waitForResponse(r => r.url().endsWith('/toggle-background'))
    await viewer.getByRole('button', { name: '标为路人', exact: true }).click()
    const marked = await marking
    assert.equal(marked.request().postDataJSON().expected_source, 'manual')
    assert.equal(marked.request().postDataJSON().expected_background, false)
    const { undo_token, face_id } = await marked.json()
    assert.ok(undo_token)
    await viewer.getByText(/未检测到前景人物/).waitFor()
    const staleResponse = other.waitForResponse(r => r.url().endsWith('/faces/' + face_id + '/reject'))
    await otherViewer.getByRole('button', { name: '剔除误判' }).click()
    assert.equal((await staleResponse).status(), 409)
    await other.getByText(/已刷新，请核对后再操作/).waitFor()
    await otherViewer.getByText(/未检测到前景人物/).waitFor()
    await other.close()
    console.log('Concurrent review conflict and automatic refresh OK')
    const restoring = page.waitForResponse(r => r.url().endsWith('/faces/' + face_id + '/undo'))
    await btn('撤销').click()
    const restored = await restoring
    assert.ok(restored.ok())
    assert.equal(restored.request().postDataJSON().undo_token, undo_token)
    await viewer.getByText('已确认', { exact: true }).waitFor()
    await viewer.getByText('周老师', { exact: true }).waitFor()
    console.log('Viewer optimistic review and token-based undo OK')
    await page.keyboard.press('Escape')
    await viewer.waitFor({ state: 'hidden' })

    const pickBox = await btn('查看分类照片 未分类').boundingBox()
    assert.ok(pickBox && pickBox.width <= 36 && pickBox.height <= 36)
    const roleFilterReq = page.waitForResponse((r) => r.url().includes('/api/photos?') && r.url().includes('role_tag=__uncategorized__'))
    await btn('查看分类照片 未分类').click()
    const roleFilterRes = await roleFilterReq
    assert.ok(!roleFilterRes.url().includes('person_ids='))
    assert.equal((await roleFilterRes.json()).total, 1)
    await page.locator('.c-tools').getByText('分类：未分类').waitFor()
    await btn('清除分类筛选').first().click()
    await page.locator('.c-tools').getByText('分类：未分类').waitFor({ state: 'detached' })
    console.log('Person category CSS layout and role_tag filter OK')

    await btn('＋ 添加文件夹').click()
    await page.getByLabel('子文件夹路径').fill(path.join(multi, '备用'))
    await btn('添加并扫描').click()
    await untilCount(3)
    await idle()
    await btn('查看目录 西').hover()
    await btn('刷新扫描 西').click()
    await idle()
    await btn('全部扫描').click()
    await idle()
    await untilCount(3)

    await page.locator('.photo-open').first().click()
    await viewer.waitFor()
    await page.keyboard.press('ArrowRight')
    const imageName = await viewer.locator('.nas-viewer-stage img').getAttribute('alt')
    await btn('导出本张').click()
    await page.keyboard.press('ArrowRight')
    assert.ok((await page.locator('dialog').innerText()).includes(imageName))
    await page.keyboard.press('Escape')
    assert.equal(await viewer.locator('.nas-viewer-stage img').getAttribute('alt'), imageName)
    await page.keyboard.press('Escape')
    await viewer.waitFor({ state: 'hidden' })

    await btn('查看目录 备用').hover()
    await btn('移出图库 备用').click()
    assert.match(await page.locator('dialog').innerText(), /绝不删除 NAS 原片/)
    await btn('确认移出').click()
    await untilCount(2)
    assert.ok(fs.existsSync(path.join(multi, '备用', '2.jpg')))

    assert.ok((await sync()).bootstrapped_remote)

    await page.route(/\/api\/photos\?/, async (route) => {
      const u = new URL(route.request().url())
      if (!u.searchParams.get('offset')) u.searchParams.set('limit', '1')
      await route.continue({ url: u.toString() })
    })
    await selectRoot('reader')
    assert.ok((await sync()).bootstrapped_local)
    // SWP-P0-2 regression: visiting 人物 and returning to NAS 图库 MUST NOT break 继续加载 pagination
    await page.locator('.sidebar nav button').filter({ hasText: '人物' }).click()
    await page.locator('.sidebar nav button').filter({ hasText: 'NAS 图库' }).click()
    await page.locator('button.more').click()
    await untilCount(2)
    await page.locator('.photo-open').last().click()
    await viewer.waitFor()
    await btn('查看目录 西').evaluate((b) => b.click())
    await viewer.waitFor({ state: 'hidden' })
    await untilCount(1)
    assert.equal(await page.locator('.photo-open img').getAttribute('alt'), '1.jpg')
    assert.ok(await page.locator('.scope-actions,.source-add').count() > 0)

    await page.locator('.sidebar nav button').filter({ hasText: '人物' }).click()
    const wallResult = page.waitForResponse((r) => r.url().includes('/api/photos?') && r.url().includes('person_ids='))
    await page.locator('.person-wall-open').filter({ hasText: '周老师' }).click()
    assert.equal((await (await wallResult).json()).total, 1)
    await page.locator('.photo-open img[alt="0.jpg"]').waitFor()
    await untilCount(1)
    await chooseDir('西')
    await page.getByText('没有符合条件的照片', { exact: true }).waitFor()
    await untilCount(0)
    // SWP-P1-2: peer workspace inherits source_scope=['东/教研','西'] from v3 snapshot so '东/教研' is a root node
    assert.equal(await btn('展开文件夹 东').count(), 0)
    await btn('展开文件夹 东/教研').click()
    await chooseDir('东/教研')
    await untilCount(1)
    await page.evaluate(async () => {
      const blob = await (await fetch(document.querySelector('.photo-open img').src)).blob()
      const data = new DataTransfer()
      data.items.add(new File([blob], 'pasted.webp', {type:'image/webp'}))
      document.body.dispatchEvent(new ClipboardEvent('paste', {clipboardData:data, bubbles:true}))
    })
    await badge.waitFor()
    assert.match(await badge.innerText(), /% 疑似原图/)
    await page.getByLabel('搜索图库').fill('周老师')
    await page.getByLabel('搜索图库').press('Enter')
    await badge.waitFor({state:'detached'})
    await page.locator('.photo-open').click()
    await viewer.waitFor()
    assert.ok(await page.locator('.nas-face-pane').count() > 0)
    await page.keyboard.press('Escape')
    await page.locator('.sidebar nav button').filter({ hasText: '人物' }).click()
    await page.locator('.person-wall-open').waitFor()
    assert.ok(await page.locator('.person-wall-audit,.people-head button').count() > 0)
    assert.deepEqual(errors, [])
    console.log('NAS multiple sources, tag, refresh, fixed export selection, remove, editable wall and directory filters OK')

    const sample = (await (await page.request.get(url + '/api/photos?limit=1')).json()).items[0]
    const items = Array.from({ length: 10000 }, (_, i) => ({
      ...sample, id: 'grid-' + i, file_name: i + '.jpg', faces: [],
    }))
    await page.route(/\/api\/photos\?/, route => route.fulfill({ json: { total: items.length, items } }))
    await page.locator('.person-wall-open').filter({ hasText: '周老师' }).click()
    await page.locator('.photo-open img[alt="0.jpg"]').waitFor()
    const picks = page.locator('.tile-check')
    await picks.first().click()
    await picks.nth(3).click({ modifiers: ['Shift'] })
    await page.getByText('已选 4 张', { exact: true }).waitFor()
    // SWP-P1-10 regression: Tailwind pb-24 utility MUST win over @layer components custom styles
    const scrollPb = await page.locator('.album-scroll').evaluate((el) => parseFloat(getComputedStyle(el).paddingBottom))
    assert.ok(scrollPb >= 88, `Expected .album-scroll pb-24 >= 88px while selection-bar visible, got ${scrollPb}`)
    assert.equal(await viewer.count(), 0)
    await btn('全选已加载').click()
    await page.getByText('已选 10000 张', { exact: true }).waitFor()
    await page.keyboard.press('Escape')
    await page.locator('.selection-bar').waitFor({ state: 'detached' })
    await page.locator('.album-scroll').evaluate(el => { el.scrollTop = el.scrollHeight })
    await page.locator('.photo-open img[alt="9999.jpg"]').waitFor()
    assert.ok(await page.locator('.photo-tile').count() < 150)
    assert.deepEqual(errors, [])
    console.log('10k virtual grid, shift selection, select loaded and Escape OK')
  } finally {
    if (browser) await browser.close()
    server.stdin.end()
    const done = new Promise((resolve) => server.once('exit', resolve))
    const timer = setTimeout(() => server.kill(), 5000)
    if (server.exitCode === null) await done
    clearTimeout(timer)
  }
}

run().catch((e) => { console.error(e); process.exitCode = 1 })

import React, { useEffect, useRef, useState } from 'react'
import { Check, Cpu, Loader2, Sliders, X } from 'lucide-react'
import { api } from '../api'
import type { JobState, PersonOut, PhotoSummary, SystemInfo } from '../types'

export function Sheet({ onClose, children }: { onClose: () => void; children: React.ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const node = ref.current!
    node.showModal()
    return () => node.close()
  }, [])
  return (
    <dialog
      ref={ref}
      className="sheet"
      aria-labelledby="sheet-title"
      onCancel={(e) => { e.preventDefault(); onClose() }}
    >
      {children}
    </dialog>
  )
}

function useFolderPicker(
  title: string,
  onSelect: (path: string) => void,
  onError: (message: string) => void,
  initial = '',
) {
  const [picking, setPicking] = useState(false)
  const browse = async () => {
    if (picking) return
    setPicking(true)
    onError('')
    try {
      const { path } = await api.pickFolder(title, initial)
      if (path) onSelect(path)
    } catch (error) {
      onError(error instanceof Error ? error.message : '请选择文件夹或直接粘贴路径。')
    } finally {
      setPicking(false)
    }
  }
  return { picking, browse }
}

function BrowseButton({ picking, browse, label = '浏览…' }: {
  picking: boolean; browse: () => void; label?: string
}) {
  return (
    <button
      type="button"
      onClick={browse}
      disabled={picking}
      aria-busy={picking}
      className="browse-button"
      aria-live="polite"
    >
      {picking ? <><Loader2 size={15} className="motion-safe:animate-spin" />选择中</> : label}
    </button>
  )
}

interface ExportModalProps {
  photoIds?: string[]
  dateFrom?: string
  dateTo?: string
  onlyRaw?: boolean
  personMode?: 'any'|'all'
  single?: PhotoSummary | null
  resultIds?: string[]
  folder?: string
  query?: string
  selectedPersonIds: string[]
  persons: PersonOut[]
  onClose: () => void
  onJobStarted: (job: JobState) => void
}

export const ExportModal: React.FC<ExportModalProps> = ({
  single, photoIds,dateFrom,dateTo,onlyRaw,personMode,
  resultIds: visualIds,
  folder = '',
  query = '',
  selectedPersonIds,
  persons,
  onClose,
  onJobStarted,
}) => {
  const resultIds = photoIds ?? visualIds
  const explicit = single || resultIds
  const [format,setFormat] = useState<'both'|'jpg'|'raw'>('both')
  const [structure,setStructure] = useState(false)
  const [outputDir, setOutputDir] = useState(()=>{
    try { return localStorage.getItem('npc_last_export_dir') || '' }
    catch { return '' }
  })
  const [groupByPerson, setGroupByPerson] = useState(false)
  const [err, setErr] = useState('')
  const picker = useFolderPicker('选择原片导出目录', setOutputDir, setErr)
  const scope = [
    dateFrom && dateFrom+' 起', dateTo && '至 '+dateTo, onlyRaw && '仅 RAW',
    folder && `目录「${folder}」`,
    selectedPersonIds.length > 0 && `人物：${persons.filter((p) => selectedPersonIds.includes(p.id)).map((p) => p.name).join(personMode==='any'?' 或 ':' + ')}`,
    query && `搜索「${query}」`,
  ].filter(Boolean).join(' · ')

  const submit = async () => {
    setErr('')
    if (!single && resultIds?.length === 0) return setErr('没有匹配的照片可以导出')
    if (!outputDir.trim()) return setErr('请输入导出目录路径')
    try {
      const job = await api.startExport({
        output_dir: outputDir.trim(),
        folder: explicit ? '' : folder,
        q: explicit ? '' : query,
        photo_ids: single ? [single.id] : resultIds ?? [],
        person_ids: explicit ? [] : selectedPersonIds,
        group_by_person: groupByPerson, preserve_structure:structure,file_format:format,
        ...(!explicit && {date_from:dateFrom,date_to:dateTo,person_mode:personMode,only_raw:onlyRaw}),
      })
      try { localStorage.setItem('npc_last_export_dir',outputDir.trim()) } catch {}
      onJobStarted(job)
      onClose()
    } catch (e: any) {
      setErr(e.message)
    }
  }

  return (
    <Sheet onClose={onClose}>
      <div className="bg-white border border-gray-200 rounded-xl w-full max-w-lg shadow-2xl overflow-hidden">
        <div className="flex items-center justify-between px-5 py-3.5 border-b border-gray-200">
          <h3 id="sheet-title" className="font-semibold text-base">
            {single ? '导出当前原片' : '批量导出 NAS 原片'}
          </h3>
          <button onClick={onClose} aria-label="关闭" className="icon-control"><X size={18} /></button>
        </div>
        <div className="p-5 space-y-4 text-sm">
          <div className="bg-gray-100 rounded-lg px-3 py-2 text-xs text-gray-700">
            {single
              ? `当前照片：${single.file_name}（导出原始 JPG / RAW 文件，不重新压缩）`
              : resultIds ? `${photoIds?'指定照片':'本次搜图结果'} · ${resultIds.length} 张原片（需连接 NAS）`
              : `范围：${scope || '全部照片'}（按原字节复制 JPG 与同名 RAW，需连接 NAS）`}
          </div>

          <div className="space-y-1.5">
            <label className="text-xs text-gray-500">输出目录（将自动创建带时间戳的子文件夹）</label>
            <div className="flex gap-2">
              <input
                value={outputDir}
                readOnly={picker.picking}
                aria-label="输出目录"
                onChange={(e) => setOutputDir(e.target.value)}
                placeholder="例如 D:\Exports"
                className="flex-1 bg-white border border-gray-200 rounded-lg px-3 py-2 text-gray-900"
              />
              <BrowseButton {...picker} />
            </div>
          </div>

          <div className="c-tools">
            <select aria-label="导出格式" value={format} onChange={e=>setFormat(e.target.value as typeof format)}>
              <option value="both">JPG + RAW 原片</option><option value="jpg">仅 JPG</option><option value="raw">仅 RAW</option>
            </select>
            <label><input type="checkbox" checked={structure} onChange={e=>setStructure(e.target.checked)}/> 保留 NAS 原文件夹结构</label>
          </div>
          <div className="space-y-2 text-xs text-gray-700 pt-1">
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={groupByPerson} onChange={(e) => setGroupByPerson(e.target.checked)} />
              按人物姓名自动分文件夹保存
            </label>
          </div>

          {err && <div role="alert" className="text-xs text-red-700 bg-red-50 px-3 py-2 rounded-lg">{err}</div>}
        </div>
        <div className="flex justify-end gap-2 px-5 py-3.5 bg-gray-100 border-t border-gray-200">
          <button onClick={onClose} className="px-4 py-1.5 text-sm text-gray-700">取消</button>
          <button
            disabled={picker.picking}
            onClick={submit}
            className="px-5 py-1.5 text-sm font-medium bg-blue-600 hover:bg-blue-700 text-white rounded-lg"
          >
            开始导出
          </button>
        </div>
      </div>
    </Sheet>
  )
}

interface SettingsModalProps {
  sysInfo: SystemInfo
  onClose: () => void
  onSaved: () => void | Promise<void>
}

export const SettingsModal: React.FC<SettingsModalProps> = ({ sysInfo, onClose, onSaved }) => {
  const s = sysInfo.settings
  const [role, setRole] = useState(s.catalog_role)
  const [photoRoot, setPhotoRoot] = useState(s.photo_root)
  const [indexShare, setIndexShare] = useState(s.index_share)
  const [libraryDir, setLibraryDir] = useState(s.library_dir)
  const [minRelSize, setMinRelSize] = useState(s.passerby_min_rel_size)
  const [autoThresh, setAutoThresh] = useState(s.face_auto_threshold)
  const [clusterEps, setClusterEps] = useState(s.face_cluster_eps)
  const [msg, setMsg] = useState('')
  const [saving, setSaving] = useState(false)
  const [pickerError, setPickerError] = useState('')
  const picker = useFolderPicker('选择本机索引与缓存目录', setLibraryDir, setPickerError)
  const [engines, setEngines] = useState(sysInfo)
  const [engineError, setEngineError] = useState(false)
  const deferred = engines.face_engine.deferred

  useEffect(() => {
    if (!deferred) return
    let closed = false
    api.getSystemInfo(true).then((info) => {
      if (!closed) setEngines(info)
    }).catch(() => {
      if (!closed) setEngineError(true)
    })
    return () => { closed = true }
  }, [deferred])

  const save = async () => {
    setSaving(true)
    setMsg('')
    try {
      await api.updateSettings({
        catalog_role: role,
        photo_root: photoRoot.trim(),
        index_share: indexShare.trim(),
        library_dir: libraryDir,
        passerby_min_rel_size: minRelSize,
        face_auto_threshold: autoThresh,
        face_cluster_eps: clusterEps,
      })
      if (role !== s.catalog_role || libraryDir !== s.library_dir || photoRoot.trim() !== s.photo_root || indexShare.trim() !== s.index_share) {
        window.location.reload()
        return
      }
      await onSaved()
      onClose()
    } catch (e: any) {
      setMsg(e.message)
    } finally {
      setSaving(false)
    }
  }

  return (
    <Sheet onClose={onClose}>
      <div className="bg-white border border-gray-200 rounded-xl w-full max-w-2xl max-h-[88vh] flex flex-col shadow-2xl overflow-hidden">
        <div className="flex items-center justify-between px-5 py-3.5 border-b border-gray-200">
          <h3 id="sheet-title" className="font-semibold text-base flex items-center gap-2">
            <Sliders size={16} className="text-blue-700" /> 图库设置
          </h3>
          <button onClick={onClose} aria-label="关闭" className="icon-control"><X size={18} /></button>
        </div>
        <div className="p-5 overflow-y-auto space-y-5 text-sm">
          <div className="engine-note">
            <Cpu size={19} />
            <div>
              <strong>{role === 'reader' ? 'NAS 人物索引（只读）' : '本机人脸识别引擎'}</strong>
              <p>
                {role === 'reader'
                  ? '同步后可离线浏览人物墙与缩略图，在线可预览与导出原片。'
                  : engineError
                    ? '暂时无法读取引擎状态'
                    : deferred
                      ? '正在检查本机引擎…'
                      : (
                        <>
                          {engines.face_engine.ready
                            ? `${engines.face_engine.backend.replace('insightface_buffalo_l', 'InsightFace')} · ${engines.face_engine.provider.replace('DmlExecutionProvider', 'DirectML').replace('ExecutionProvider', '')} · ${engines.face_engine.embedding_dim} 维`
                            : '未检测到人脸模型，请先运行 scripts/download_models.py'}
                        </>
                      )}
              </p>
            </div>
          </div>

          <div className="settings-section space-y-3 text-xs">
            <div className="flex items-center justify-between gap-2">
              <strong className="text-sm">NAS 双机角色与共享路径</strong>
              <select
                disabled={sysInfo.reader_only}
                value={role}
                onChange={(e) => setRole(e.target.value as 'publisher' | 'reader')}
                className="bg-white border border-gray-200 rounded px-3 py-2"
              >
                <option value="publisher">NAS · 维护端</option>
                <option value="reader">NAS · 查阅端</option>
              </select>
            </div>
            <label className="block space-y-1">
              <span className="text-gray-500">NAS 原片根目录（只读，不复制原片）</span>
              <input
                value={photoRoot}
                onChange={(e) => setPhotoRoot(e.target.value)}
                placeholder="例如 \\NAS\Photos"
                className="w-full bg-white border border-gray-200 rounded-lg px-3 py-2 text-gray-900"
              />
            </label>
            <label className="block space-y-1">
              <span className="text-gray-500">NAS 共享索引目录（两台电脑填写同一目录）</span>
              <input
                value={indexShare}
                onChange={(e) => setIndexShare(e.target.value)}
                placeholder="例如 \\NAS\Photos\_NasPhotoCatalog"
                className="w-full bg-white border border-gray-200 rounded-lg px-3 py-2 text-gray-900"
              />
            </label>
            <p className="text-gray-500">
              {role === 'publisher'
                ? '维护端负责扫描目录、人脸识别与人物命名，点击「保存到 NAS」后另一台电脑即可同步。'
                : '查阅端仅同步共享索引并缓存到本地，不修改 NAS 索引；断开 NAS 也可按姓名查图。'}
            </p>
          </div>

          <div className="space-y-1.5">
            <label className="text-xs text-gray-500">本机索引与缩略图缓存目录（必须在本机硬盘，不要放入 NAS）</label>
            <div className="flex gap-2">
              <input
                value={libraryDir}
                readOnly={picker.picking}
                aria-label="本机索引与缓存目录"
                onChange={(e) => setLibraryDir(e.target.value)}
                className="flex-1 bg-white border border-gray-200 rounded-lg px-3 py-2 text-gray-900"
              />
              <BrowseButton {...picker} />
            </div>
            {pickerError && <p role="alert" className="text-xs text-red-700">{pickerError}</p>}
          </div>

          {role === 'publisher' && (
            <div className="grid grid-cols-3 gap-4 border-t border-gray-200 pt-4 text-xs">
              <div>
                <div className="flex justify-between text-gray-700 mb-1"><span>路人最小脸占比</span><span>{(minRelSize * 100).toFixed(1)}%</span></div>
                <input type="range" min={0.01} max={0.06} step={0.002} value={minRelSize} onChange={(e) => setMinRelSize(Number(e.target.value))} className="w-full" />
              </div>
              <div>
                <div className="flex justify-between text-gray-700 mb-1"><span>自动打标置信阈值</span><span>{autoThresh.toFixed(2)}</span></div>
                <input type="range" min={0.48} max={0.82} step={0.02} value={autoThresh} onChange={(e) => setAutoThresh(Number(e.target.value))} className="w-full" />
              </div>
              <div>
                <div className="flex justify-between text-gray-700 mb-1"><span>聚类宽松度</span><span>{clusterEps.toFixed(2)}</span></div>
                <input type="range" min={0.28} max={0.58} step={0.02} value={clusterEps} onChange={(e) => setClusterEps(Number(e.target.value))} className="w-full" />
              </div>
            </div>
          )}

          {msg && <div role="alert" className="text-xs text-red-700 bg-red-50 px-3 py-2 rounded-lg">{msg}</div>}
        </div>
        <div className="flex justify-end gap-2 px-5 py-3.5 bg-gray-100 border-t border-gray-200">
          <button onClick={onClose} className="px-4 py-1.5 text-sm text-gray-700">取消</button>
          <button
            disabled={saving || picker.picking}
            onClick={save}
            className="px-5 py-1.5 text-sm font-medium bg-blue-600 hover:bg-blue-700 text-white rounded-lg flex items-center gap-1"
          >
            <Check size={15} /> 保存设置
          </button>
        </div>
      </div>
    </Sheet>
  )
}

type ConfirmProps = { busy: boolean; onClose: () => void; onConfirm: () => void }

function Confirmation({ title, button, busy, onClose, onConfirm, children }: ConfirmProps & {
  title: string; button: string; children: React.ReactNode
}) {
  return (
    <Sheet onClose={() => { if (!busy) onClose() }}>
      <div className="confirmation">
        <h3 id="sheet-title">{title}</h3>
        <div>{children}</div>
        <footer className="flex justify-end gap-2">
          <button disabled={busy} onClick={onClose}>取消</button>
          <button disabled={busy} onClick={onConfirm}>{busy ? '处理中…' : button}</button>
        </footer>
      </div>
    </Sheet>
  )
}

export function ConfirmPublish({ data, progress, ...props }: ConfirmProps & { progress: React.ReactNode; data: Awaited<ReturnType<typeof api.previewCatalog>> }) {
  const mb = (bytes: number) => (bytes > 0 && bytes < 10486 ? '< 0.01 MB' : (bytes / 1048576).toFixed(2) + ' MB')
  return (
    <Confirmation {...props} title="确认保存到 NAS" button="确认保存">
      <strong>{data.index_share}</strong>
      {data.photos === 0 && (
        <p className="text-red-700">这是空索引。保存后，查阅端下次同步也将清空照片和缩略图。NAS 原片不受影响。</p>
      )}
      <p>{data.photos} 张照片　{data.persons} 位人物　{data.faces} 张人脸</p>
      <div className="transfer-sizes">
        <div>预计 NAS 总占用空间<b>{mb(data.estimated_total_bytes)}</b></div>
        <div>本次增量写入<b>{mb(data.delta_upload_bytes)}</b></div>
      </div>
      <p>缩略图　新增或更新 {data.new_media_count}　复用 {data.reused_media_count}　清理 {data.removed_media_count}</p>
      <p>原地增量更新，不堆积新文件。原片保留在原位置。</p>
      {data.has_existing_index && !data.existing_revision && <p>保存后将替换旧版索引，请同步更新查阅端。</p>}
      {props.busy && progress}
    </Confirmation>
  )
}

export function AddSourceFolder({ root, onSubmit, onClose, setup = false }: {
  root: string; onSubmit: (path: string) => Promise<void>; onClose: () => void; setup?: boolean
}) {
  const [value, setValue] = useState('')
  const [error, setError] = useState('')
  const [sending, setSending] = useState(false)
  const picker = useFolderPicker('选择要索引的子文件夹', setValue, setError, root)
  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!value.trim() || sending || picker.picking) return
    setSending(true)
    try {
      await onSubmit(value.trim())
      onClose()
    } catch (e: any) {
      setError(e.message)
    } finally {
      setSending(false)
    }
  }
  return (
    <Sheet onClose={() => { if (!sending && !picker.picking) onClose() }}>
      <form className="confirmation folder-dialog" onSubmit={submit}>
        <h3 id="sheet-title">添加子文件夹</h3>
        <p>从以下原片根目录内选择，也可以粘贴相对路径。</p>
        <strong>{root}</strong>
        <div className="folder-field">
          <input
            autoFocus
            aria-label="子文件夹路径"
            value={value}
            placeholder="例如 2026/活动A"
            disabled={sending || picker.picking}
            onChange={(e) => setValue(e.target.value)}
          />
          <BrowseButton {...picker} />
        </div>
        {!setup && <p>添加后只扫描这个文件夹，保留图库中的其他照片。</p>}
        {error && <p role="alert" className="text-red-700">{error}</p>}
        <footer className="flex justify-end gap-2">
          <button type="button" disabled={sending || picker.picking} onClick={onClose}>取消</button>
          <button className="control primary" disabled={sending || picker.picking || !value.trim()}>
            {sending ? '正在检查…' : setup ? '加入列表' : '添加并扫描'}
          </button>
        </footer>
      </form>
    </Sheet>
  )
}

export function RemoveSourceFolder({ folder, ...props }: ConfirmProps & { folder: string }) {
  return (
    <Confirmation {...props} title="移出图库" button="确认移出">
      <strong>{folder}</strong>
      <p>仅移除该目录及其子目录的本机索引、人脸关联与缩略图，绝不删除 NAS 原片。之后的扫描会跳过此目录，重新添加时会重新识别人脸。</p>
      <p>下次保存到 NAS 后，查阅端同步时才会移除这些照片。</p>
    </Confirmation>
  )
}

function suggestedIndex(root: string) {
  return root.trim() ? root.trim().replace(/[\\/]+$/, '') + '\\_NasPhotoCatalog' : ''
}

export function NasSetup({ settings, busy, onSaved, onJobStarted }: {
  settings: SystemInfo['settings']; busy: boolean; onSaved: () => Promise<void>; onJobStarted: (job: JobState) => void
}) {
  const [root, setRoot] = useState(settings.photo_root)
  const [folders, setFolders] = useState<string[]>([])
  const [adding, setAdding] = useState(false)
  const [share, setShare] = useState(settings.index_share || suggestedIndex(settings.photo_root))
  const [err, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const changeRoot = (value: string) => {
    if (!share.trim() || share === suggestedIndex(root)) setShare(suggestedIndex(value))
    setFolders([])
    setRoot(value)
  }
  const source = useFolderPicker('选择 NAS 原片路径', changeRoot, setError)
  const target = useFolderPicker('选择 NAS 索引保存路径', setShare, setError)
  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (busy || saving) return
    setSaving(true)
    setError('')
    try {
      await api.updateSettings({ photo_root: root.trim(), index_share: share.trim(), nas_source_folders: folders })
      onJobStarted(await api.scanFolder())
      await onSaved()
    } catch (e: any) {
      setError(e.message)
    } finally {
      setSaving(false)
    }
  }
  return (
    <main className="nas-setup">
      <form onSubmit={submit}>
        <h1>连接你的 NAS 图库</h1>
        <p>扫描原片并按人脸归组，原片留在 NAS。两台电脑通过共享索引查找照片。</p>
        <fieldset disabled={busy || saving || source.picking || target.picking}>
          <label htmlFor="nas-source">NAS 原片路径</label>
          <div>
            <input
              id="nas-source"
              value={root}
              placeholder="\\NAS\Photos"
              onChange={(e) => changeRoot(e.target.value)}
            />
            <BrowseButton {...source} />
          </div>
          <label htmlFor="nas-share">NAS 索引保存路径</label>
          <div>
            <input
              id="nas-share"
              value={share}
              placeholder="\\NAS\Photos\_NasPhotoCatalog"
              onChange={(e) => setShare(e.target.value)}
            />
            <BrowseButton {...target} />
          </div>
          <p>请选择专用索引目录。扫描完成后，到「人物」打标签，再点「保存到 NAS」。</p>
          <section className="setup-folders">
            <div className="flex justify-between items-center">
              <b>{folders.length ? '只扫描以下 ' + folders.length + ' 个目录' : '扫描整个根目录'}</b>
              <button type="button" disabled={!root.trim() || !share.trim()} onClick={() => setAdding(true)}>
                ＋ 添加子文件夹
              </button>
            </div>
            {folders.map((folder) => (
              <div key={folder} className="setup-folder">
                <span title={folder}>{folder}</span>
                <button
                  type="button"
                  onClick={() => setFolders(folders.filter((f) => f !== folder))}
                  aria-label={'移除 ' + folder}
                >
                  <X size={15} />
                </button>
              </div>
            ))}
            {!!folders.length && (
              <button type="button" onClick={() => setFolders([])}>改为扫描整个根目录</button>
            )}
          </section>
          {err && <p role="alert">{err}</p>}
          <button className="control primary" disabled={!root.trim() || !share.trim()}>
            {busy ? '正在建立索引…' : saving ? '正在连接…' : '保存路径并开始建立索引与人脸分类'}
          </button>
        </fieldset>
      </form>
      {adding && (
        <AddSourceFolder
          root={root.trim()}
          setup
          onClose={() => setAdding(false)}
          onSubmit={async (path) => {
            if (folders.some((f) => f.toLowerCase() === path.toLowerCase())) throw new Error('该目录已在列表中')
            setFolders([...folders, path])
            setError('')
          }}
        />
      )}
    </main>
  )
}

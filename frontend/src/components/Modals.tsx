import React, { useEffect, useRef, useState } from 'react'
import { Check, Cpu, Loader2, Sliders, X } from 'lucide-react'
import { api } from '../api'
import { AvatarImg } from './AvatarImg'
import { copyText, joinWinPath } from '../utils/clipboard'
import type { ExportEstimate, IssuePage, IssueStatus, SyncProbeStatus, SyncRevision, SyncConflict, JobState, PersonOut, PhotoSummary, SystemInfo } from '../types'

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
  initialDirectOnly?: boolean
  folderHasSubfolders?: boolean
  query?: string
  roleTag?: string
  selectedPersonIds: string[]
  persons: PersonOut[]
  libraryTotal?: number
  onClose: () => void
  onJobStarted: (job: JobState) => void
}

export const ExportModal: React.FC<ExportModalProps> = ({
  single, photoIds,dateFrom,dateTo,onlyRaw,personMode,
  resultIds: visualIds,
  folder = '',
  initialDirectOnly = false,
  folderHasSubfolders = false,
  query = '',
  roleTag = '',
  selectedPersonIds,
  persons,
  libraryTotal,
  onClose,
  onJobStarted,
}) => {
  const [useCheckedOnly, setUseCheckedOnly] = useState(Boolean(photoIds?.length))
  const activePhotoIds = useCheckedOnly && photoIds?.length ? photoIds : undefined
  const resultIds = activePhotoIds ?? visualIds
  const explicit = Boolean(single || resultIds)
  const [exportDirectOnly, setExportDirectOnly] = useState(Boolean(initialDirectOnly && folder && folderHasSubfolders))
  const canToggleDirectOnly = !explicit && Boolean(folder && folderHasSubfolders)
  const effectiveDirectOnly = canToggleDirectOnly && exportDirectOnly
  const [format,setFormat] = useState<'both'|'jpg'|'raw'>('both')
  const [structure,setStructure] = useState(false)
  const [outputDir, setOutputDir] = useState(()=>{
    try { return localStorage.getItem('npc_last_export_dir') || '' }
    catch { return '' }
  })
  const [debouncedOutputDir, setDebouncedOutputDir] = useState(outputDir)
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedOutputDir(outputDir), 500)
    return () => window.clearTimeout(timer)
  }, [outputDir])
  const [groupByPerson, setGroupByPerson] = useState(false)
  const [groupByAllPersons, setGroupByAllPersons] = useState(false)
  const [useHardlinks, setUseHardlinks] = useState(false)
  const hasPersonFilter = !explicit && (selectedPersonIds.length > 0 || Boolean(roleTag))
  const [est, setEst] = useState<ExportEstimate | null>(null)
  const [err, setErr] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const picker = useFolderPicker('选择原片导出目录', setOutputDir, setErr)
  const roleLabel = roleTag === '__uncategorized__' ? '未分类' : roleTag
  const folderScopeLabel = folder
    ? (folderHasSubfolders
      ? `目录「${folder}」（${effectiveDirectOnly ? '仅当前层直属' : '含全部子目录'}）`
      : `目录「${folder}」`)
    : ''
  const scope = [
    dateFrom && dateFrom+' 起', dateTo && '至 '+dateTo, onlyRaw && '仅 RAW',
    folderScopeLabel,
    roleTag && `分类「${roleLabel}」`,
    selectedPersonIds.length > 0 && `人物：${persons.filter((p) => selectedPersonIds.includes(p.id)).map((p) => p.name).join(personMode==='any'?' 或 ':' + ')}`,
    query && `搜索「${query}」`,
  ].filter(Boolean).join(' · ')
  const isFullLibrary = !explicit && !scope

  const singleId = single?.id ?? ''
  const hasResultIds = resultIds !== undefined
  const resultIdsKey = resultIds ? resultIds.join(',') : ''
  const personIdsKey = selectedPersonIds.join(',')
  const effectiveHardlinks = groupByPerson && useHardlinks

  useEffect(() => {
    const ctrl = new AbortController()
    const timer = window.setTimeout(() => {
      const isExplicit = Boolean(singleId || hasResultIds)
      const photoIdList = singleId ? [singleId] : (hasResultIds ? (resultIdsKey ? resultIdsKey.split(',') : []) : [])
      const personIdList = !isExplicit && personIdsKey ? personIdsKey.split(',') : []
      api.estimateExport({
        output_dir: debouncedOutputDir.trim(),
        folder: isExplicit ? '' : folder,
        direct_only: isExplicit ? false : effectiveDirectOnly,
        q: isExplicit ? '' : query,
        photo_ids: photoIdList,
        person_ids: personIdList,
        role_tag: isExplicit ? undefined : (roleTag || undefined),
        group_by_person: groupByPerson,
        group_by_all_persons: groupByPerson && hasPersonFilter ? groupByAllPersons : false,
        preserve_structure: structure,
        file_format: format,
        use_hardlinks: effectiveHardlinks,
        ...(!isExplicit && { date_from: dateFrom, date_to: dateTo, person_mode: personMode, only_raw: onlyRaw }),
      }, ctrl.signal)
        .then((res) => { if (!ctrl.signal.aborted) setEst(res) })
        .catch(() => { if (!ctrl.signal.aborted) setEst(null) })
    }, 150)
    return () => { window.clearTimeout(timer); ctrl.abort() }
  }, [
    debouncedOutputDir, singleId, hasResultIds, resultIdsKey, folder, effectiveDirectOnly, query,
    personIdsKey, roleTag, groupByPerson, groupByAllPersons, hasPersonFilter, structure, format, effectiveHardlinks,
    dateFrom, dateTo, personMode, onlyRaw,
  ])

  const fmtSize = (b: number) => b >= 1073741824 ? (b / 1073741824).toFixed(2) + ' GB' : (b / 1048576).toFixed(1) + ' MB'

  const submit = async () => {
    if (submitting || picker.picking) return
    setErr('')
    if (!single && resultIds?.length === 0) return setErr('没有匹配的照片可以导出')
    if (!outputDir.trim()) return setErr('请输入导出目录路径')
    setSubmitting(true)
    try {
      const job = await api.startExport({
        output_dir: outputDir.trim(),
        folder: explicit ? '' : folder,
        direct_only: explicit ? false : effectiveDirectOnly,
        q: explicit ? '' : query,
        photo_ids: single ? [single.id] : resultIds ?? [],
        person_ids: explicit ? [] : selectedPersonIds,
        role_tag: explicit ? undefined : (roleTag || undefined),
        group_by_person: groupByPerson,
        group_by_all_persons: groupByPerson && hasPersonFilter ? groupByAllPersons : false,
        preserve_structure:structure,file_format:format,
        use_hardlinks: groupByPerson && useHardlinks,
        ...(!explicit && {date_from:dateFrom,date_to:dateTo,person_mode:personMode,only_raw:onlyRaw}),
      })
      try { localStorage.setItem('npc_last_export_dir',outputDir.trim()) } catch {}
      onJobStarted(job)
      onClose()
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Sheet onClose={() => { if (!submitting && !picker.picking) onClose() }}>
      <div className="bg-white border border-gray-200 rounded-xl w-full max-w-lg shadow-2xl overflow-hidden">
        <div className="sheet-head flex items-center justify-between border-b border-gray-200">
          <h3 id="sheet-title" className="font-semibold text-base">
            {single ? '导出当前原片' : '批量导出 NAS 原片'}
          </h3>

          <button disabled={submitting || picker.picking} onClick={onClose} aria-label="关闭" className="icon-control"><X size={18} /></button>
        </div>
        <div className="sheet-body space-y-4 text-sm">
          {isFullLibrary && (() => {
            const fullCount = est?.eligible_photos ?? libraryTotal
            return (
              <div className="rounded-lg bg-amber-50 border border-amber-200 px-3 py-2 text-xs text-amber-900 font-medium">
                注意：当前未选择任何目录或人物筛选，将导出{fullCount != null ? (fullCount === 0 ? ' 0 张照片' : `全部 ${fullCount.toLocaleString()} 张照片`) : '图库全部照片'}
              </div>
            )
          })()}
          <div className="bg-gray-100 rounded-lg px-3 py-2 text-xs text-gray-700 space-y-1.5">
            <div>
              {single
                ? `当前照片：${single.file_name}（导出原始 JPG / RAW 文件，不重新压缩）`
                : resultIds ? `${activePhotoIds?'已勾选照片':'本次搜图结果'} · ${resultIds.length} 张原片（需连接 NAS）`
                : `范围：${scope || '全部照片'}（按原字节复制 JPG 与同名 RAW，需连接 NAS）`}
            </div>
            {!single && !!photoIds?.length && !visualIds && (
              <label className="flex items-center gap-2 text-blue-800 font-medium">
                <input type="checkbox" checked={useCheckedOnly} onChange={(e) => setUseCheckedOnly(e.target.checked)} />
                仅导出已勾选的 {photoIds.length} 张照片（取消勾选则导出当前筛选全部）
              </label>
            )}
            {canToggleDirectOnly && (
              <label className="flex items-center gap-2 text-blue-800 font-medium">
                <input
                  type="checkbox"
                  checked={exportDirectOnly}
                  onChange={(e) => setExportDirectOnly(e.target.checked)}
                />
                仅导出当前层直属照片（不含子文件夹）
              </label>
            )}
            {est && (
              <div className={est.fits ? 'text-gray-600' : 'text-amber-800 font-medium'}>
                预计：{est.eligible_photos} 张照片 · {est.file_count} 个文件 · 约 {fmtSize(est.estimated_bytes)}
                {est.free_bytes != null && `（目标盘可用 ${fmtSize(est.free_bytes)}${est.fits ? '' : ' · 空间可能不足！'}）`}
              </div>
            )}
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
            {groupByPerson && hasPersonFilter && (
              <label className="flex items-center gap-2 pl-5 text-gray-500">
                <input type="checkbox" checked={groupByAllPersons} onChange={(e) => setGroupByAllPersons(e.target.checked)} />
                同时分发给合影中其他已命名人物（默认关闭：仅按本次筛选的目标人物建文件夹）
              </label>
            )}
            {groupByPerson && (
              <label className="flex items-center gap-2 pl-5 text-gray-500">
                <input type="checkbox" checked={useHardlinks} onChange={(e) => setUseHardlinks(e.target.checked)} />
                多人合照使用硬链接节省磁盘空间（默认关闭：各人物文件夹保存互不影响的独立副本）
              </label>
            )}
          </div>

          {err && <div role="alert" className="text-xs text-red-700 bg-red-50 px-3 py-2 rounded-lg">{err}</div>}
        </div>
        <div className="sheet-foot flex justify-end gap-2">
          <button disabled={submitting || picker.picking} onClick={onClose} className="control secondary">取消</button>
          <button
            disabled={picker.picking || submitting}
            onClick={submit}
            className="control primary"
          >
            {submitting ? '启动中…' : '开始导出'}
          </button>
        </div>
      </div>
    </Sheet>
  )
}

export function ExportErrorsModal({ errors, onClose }: { errors: string[]; onClose: () => void }) {
  const [copied, setCopied] = useState(false)
  return (
    <Sheet onClose={onClose}>
      <div className="bg-white rounded-xl w-full max-w-2xl max-h-[82vh] flex flex-col overflow-hidden">
        <div className="sheet-head flex items-center justify-between border-b border-gray-200">
          <h3 id="sheet-title" className="font-semibold text-base">导出失败详情 ({errors.length} 项)</h3>
          <button type="button" onClick={onClose} aria-label="关闭" className="icon-control"><X size={18} /></button>
        </div>
        <div className="sheet-body space-y-2 text-xs">
          <p className="text-gray-500">以下原片未能成功导出，请检查 NAS 网络连接、文件权限或原片是否存在：</p>
          <ul className="divide-y divide-gray-100 border border-gray-200 rounded-lg bg-gray-50/70">
            {errors.map((line, i) => (
              <li key={i} className="px-3 py-2 text-red-800 break-all font-mono">{line}</li>
            ))}
          </ul>
        </div>
        <div className="sheet-foot flex justify-end gap-2">
          <button
            type="button"
            className="control secondary"
            onClick={async () => {
              try {
                await copyText(errors.join('\n'))
                setCopied(true)
                window.setTimeout(() => setCopied(false), 2000)
              } catch { /* ignore */ }
            }}
          >
            {copied ? '已复制' : '复制全部'}
          </button>
          <button type="button" onClick={onClose} className="control primary">
            关闭
          </button>
        </div>
      </div>
    </Sheet>
  )
}

interface SettingsModalProps {
  onIssues:()=>void
  canPublish: boolean
  busy?: boolean
  onPublish: () => void
  sysInfo: SystemInfo
  onClose: () => void
  onSaved: (opts?: { clusterEpsChanged?: boolean }) => void | Promise<void>
}

export const SettingsModal: React.FC<SettingsModalProps> = ({ sysInfo, onClose, onSaved, onPublish, canPublish, busy = false, onIssues }) => {
  const [history, setHistory] = useState<SyncRevision[]>([])
  const loadHistory = async () => {
    try { setHistory((await api.syncRevisions()).revisions) }
    catch (e: any) { setStatusMsg(''); setErrorMsg(e.message) }
  }
  const rollback = async (revision: number) => {
    if (busy || saving) return
    if (!window.confirm('将 NAS 切回 R' + revision + '？后续版本将退出当前历史。本机数据不变，已同步较新版本的工作站需要使用新索引目录重新接入。')) return
    setSaving(true)
    setErrorMsg('')
    setStatusMsg('')
    try {
      await api.rollbackRevision(revision)
      await loadHistory()
      setStatusMsg('NAS 已切回 R' + revision)
    } catch (e: any) { setErrorMsg(e.message) }
    finally { setSaving(false) }
  }
  const s = sysInfo.settings
  const [deviceName, setDeviceName] = useState(s.device_name)
  const [updates, setUpdates] = useState(s.check_updates_on_start)
  const [embeddings, setEmbeddings] = useState(s.sync_embeddings)
  const [photoRoot, setPhotoRoot] = useState(s.photo_root)
  const [indexShare, setIndexShare] = useState(s.index_share)
  const [libraryDir, setLibraryDir] = useState(s.library_dir)
  const [minRelSize, setMinRelSize] = useState(s.passerby_min_rel_size)
  const [autoThresh, setAutoThresh] = useState(s.face_auto_threshold)
  const [clusterEps, setClusterEps] = useState(s.face_cluster_eps)
  const [statusMsg, setStatusMsg] = useState('')
  const [errorMsg, setErrorMsg] = useState('')
  const [saving, setSaving] = useState(false)
  const [pickerError, setPickerError] = useState('')
  const photoRootPicker = useFolderPicker('选择 NAS 原片根目录', setPhotoRoot, setPickerError, sysInfo.reader_only ? '' : photoRoot)
  const indexSharePicker = useFolderPicker('选择 NAS 共享索引目录', setIndexShare, setPickerError, sysInfo.reader_only ? '' : indexShare)
  const picker = useFolderPicker('选择本机索引与缓存目录', setLibraryDir, setPickerError, sysInfo.reader_only ? '' : libraryDir)
  const anyPicking = picker.picking || photoRootPicker.picking || indexSharePicker.picking
  const [engines, setEngines] = useState(sysInfo)
  const [engineError, setEngineError] = useState(false)
  const deferred = engines.face_engine.deferred

  useEffect(() => {
    if (!deferred || sysInfo.reader_only) return
    let closed = false
    api.getSystemInfo(true).then((info) => {
      if (!closed) setEngines(info)
    }).catch(() => {
      if (!closed) setEngineError(true)
    })
    return () => { closed = true }
  }, [deferred, sysInfo.reader_only])

  const save = async () => {
    if (busy || saving || anyPicking) return
    setSaving(true)
    setErrorMsg('')
    setStatusMsg('')
    const trimmedLibraryDir = libraryDir.trim()
    const trimmedPhotoRoot = photoRoot.trim()
    const trimmedIndexShare = indexShare.trim()
    try {
      await api.updateSettings({
        device_name: deviceName.trim() || s.device_name,
        photo_root: trimmedPhotoRoot,
        index_share: trimmedIndexShare,
        library_dir: trimmedLibraryDir,
        ...(sysInfo.reader_only ? {} : {
          check_updates_on_start: updates,
          sync_embeddings: embeddings,
          passerby_min_rel_size: minRelSize,
          face_auto_threshold: autoThresh,
          face_cluster_eps: clusterEps,
        }),
      })
      if (trimmedLibraryDir !== s.library_dir || trimmedPhotoRoot !== s.photo_root || trimmedIndexShare !== s.index_share) {
        window.location.reload()
        return
      }
      const clusterEpsChanged = !sysInfo.reader_only && Math.abs(clusterEps - s.face_cluster_eps) > 1e-4
      await onSaved({ clusterEpsChanged })
      onClose()
    } catch (e: any) {
      setErrorMsg(e.message)
    } finally {
      setSaving(false)
    }
  }

  return (
    <Sheet onClose={() => { if (!saving && !anyPicking) onClose() }}>
      <div className="bg-white border border-gray-200 rounded-xl w-full max-w-2xl max-h-[88vh] flex flex-col shadow-2xl overflow-hidden">
        <div className="sheet-head flex items-center justify-between border-b border-gray-200">
          <h3 id="sheet-title" className="font-semibold text-base flex items-center gap-2">
            <Sliders size={16} className="text-blue-700" /> 图库设置
          </h3>
          <div className="flex items-center gap-2">
            <button className="control secondary" disabled={saving || anyPicking} onClick={onIssues}>资料库健康 · 问题原片</button>
            <button disabled={saving || anyPicking} onClick={onClose} aria-label="关闭" className="icon-control"><X size={18} /></button>
          </div>
        </div>
        <div className="sheet-body space-y-5 text-sm">
          <div className="engine-note">
            <Cpu size={19} />
            <div>
              <strong>{sysInfo.reader_only ? '运行模式' : '本机人脸识别引擎'}</strong>
              <p>{sysInfo.reader_only
                ? '只读查阅模式：支持同步索引、检索、以图搜图与原片导出'
                : engineError ? '暂时无法读取引擎状态' : deferred ? '正在检查本机引擎…'
                : engines.ai_available ? 'InsightFace 就绪' : '无模型模式：可查图、改名与导入，AI 识别将由装有模型的电脑接力'}</p>
            </div>
          </div>
          <div className="settings-section space-y-3 text-xs">
            <strong>NAS 工作站{sysInfo.reader_only && '（只读）'}</strong>
            <label className="block">本机名称
              <input className="ml-3 border rounded px-3 py-2" value={deviceName} onChange={e => setDeviceName(e.target.value)} />
            </label>
            {!sysInfo.reader_only && <>
              <label className="block"><input type="checkbox" checked={updates} onChange={e => setUpdates(e.target.checked)} /> 启动时检查 NAS 更新</label>
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <label className="flex items-center gap-1.5">
                  <input type="checkbox" checked={embeddings} onChange={e => setEmbeddings(e.target.checked)} />
                  同步人脸特征向量用于跨机 AI 分类（默认关闭，仅受信任局域网建议开启）
                </label>
                <button
                  type="button"
                  className="control secondary"
                  disabled={busy || saving || indexShare !== s.index_share}
                  onClick={async () => {
                    if (!window.confirm('确认删除 NAS 共享目录中已上传的历史人脸向量包？本机已识别的人脸向量不受影响。')) return
                    setSaving(true)
                    setErrorMsg('')
                    setStatusMsg('')
                    try {
                      const res = await api.purgeSyncEmbeddings()
                      setStatusMsg(`已清理 ${res.removed_shards} 个历史向量分片（释放 ${(res.freed_bytes / 1048576).toFixed(2)} MB）`)
                    } catch (e: any) { setErrorMsg(e.message) }
                    finally { setSaving(false) }
                  }}
                >
                  清理 NAS 历史向量包
                </button>
              </div>
              <details onToggle={e => { if (e.currentTarget.open) void loadHistory() }}>
                <summary className="cursor-pointer">历史版本与回退</summary>
                {!history.length && <p>暂无版本记录</p>}
                {history.map((r, i) => <div key={r.commit_id} className="flex items-center gap-2 py-1">
                  <span>R{r.revision} · {r.device_name} · {r.published_at.replace('T', ' ')}</span>
                  {i === 0 ? '当前版本' : <button type="button" className="control secondary"
                    disabled={busy || saving || indexShare !== s.index_share} onClick={() => void rollback(r.revision)}>回退</button>}
                </div>)}
              </details>
              <button type="button" className="control secondary" disabled={busy || !canPublish || saving || indexShare !== s.index_share}
                onClick={onPublish}>高级兼容 · 发布 v2 索引</button>
            </>}
            <div className="space-y-1">
              <label className="text-gray-500 block">NAS 原片根目录（只读，不复制原片）</label>
              <div className="flex gap-2">
                <input
                  value={photoRoot}
                  readOnly={photoRootPicker.picking}
                  aria-label="NAS 原片根目录"
                  onChange={(e) => setPhotoRoot(e.target.value)}
                  placeholder="例如 \\NAS\Photos"
                  className="flex-1 bg-white border border-gray-200 rounded-lg px-3 py-2 text-gray-900"
                />
                <BrowseButton {...photoRootPicker} />
              </div>
            </div>
            <div className="space-y-1">
              <label className="text-gray-500 block">NAS 共享索引目录（各工作站填写同一目录）</label>
              <div className="flex gap-2">
                <input
                  value={indexShare}
                  readOnly={indexSharePicker.picking}
                  aria-label="NAS 共享索引目录"
                  onChange={(e) => setIndexShare(e.target.value)}
                  placeholder="例如 \\NAS\Photos\_NasPhotoCatalog"
                  className="flex-1 bg-white border border-gray-200 rounded-lg px-3 py-2 text-gray-900"
                />
                <BrowseButton {...indexSharePicker} />
              </div>
            </div>
            <p className="text-gray-500">
              多台电脑使用同一个共享索引目录。双向同步会合并修改。只读端使用 v2 索引。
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

          {!sysInfo.reader_only && (
            <div className="border-t border-gray-200 pt-4 space-y-3 text-xs">
              <div className="flex items-center justify-between">
                <strong className="text-gray-800">人脸识别与聚类阈值</strong>
                <button
                  type="button"
                  className="text-blue-700 hover:underline"
                  onClick={() => {
                    setMinRelSize(0.022)
                    setAutoThresh(0.60)
                    setClusterEps(0.42)
                    setErrorMsg('')
                    setStatusMsg('已恢复默认阈值，点击「保存设置」后生效')
                  }}
                >
                  恢复默认值
                </button>
              </div>
              <div className="grid grid-cols-3 gap-4">
                <div>
                  <div className="flex justify-between text-gray-700 mb-1"><span>路人最小脸占比</span><span>{(minRelSize * 100).toFixed(1)}%</span></div>
                  <input type="range" min={0.01} max={0.06} step={0.002} value={minRelSize} onChange={(e) => setMinRelSize(Number(e.target.value))} className="w-full" />
                  <p className="text-[11px] text-gray-500 mt-1 leading-snug">仅对后续新扫描的照片生效；调大过滤更多小脸</p>
                </div>
                <div>
                  <div className="flex justify-between text-gray-700 mb-1"><span>自动打标置信阈值</span><span>{autoThresh.toFixed(2)}</span></div>
                  <input type="range" min={0.48} max={0.82} step={0.02} value={autoThresh} onChange={(e) => setAutoThresh(Number(e.target.value))} className="w-full" />
                  <p className="text-[11px] text-gray-500 mt-1 leading-snug">调高更严格、减少误判</p>
                </div>
                <div>
                  <div className="flex justify-between text-gray-700 mb-1"><span>聚类宽松度</span><span>{clusterEps.toFixed(2)}</span></div>
                  <input type="range" min={0.28} max={0.58} step={0.02} value={clusterEps} onChange={(e) => setClusterEps(Number(e.target.value))} className="w-full" />
                  <p className="text-[11px] text-gray-500 mt-1 leading-snug">调大更容易把同人不同角度聚在一起</p>
                </div>
              </div>
            </div>
          )}

          {statusMsg && <div role="status" className="text-xs text-emerald-800 bg-emerald-50 border border-emerald-200 px-3 py-2 rounded-lg">{statusMsg}</div>}
          {errorMsg && <div role="alert" className="text-xs text-red-700 bg-red-50 px-3 py-2 rounded-lg">{errorMsg}</div>}
        </div>
        <div className="sheet-foot flex justify-end gap-2">
          <button disabled={saving || anyPicking} onClick={onClose} className="control secondary">取消</button>
          <button
            disabled={busy || saving || anyPicking}
            title={busy ? '后台任务运行中，完成后可保存设置' : undefined}
            onClick={save}
            className="control primary"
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
        <h3 id="sheet-title" className="sheet-head">{title}</h3>
        <div className="sheet-body">{children}</div>
        <footer className="sheet-foot flex justify-end gap-2">
          <button className="control secondary" disabled={busy} onClick={onClose}>取消</button>
          <button className="control primary" disabled={busy} onClick={onConfirm}>{busy ? '处理中…' : button}</button>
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
        <p className="text-red-700">这是空索引。保存后，其他工作站下次同步也将清空照片和缩略图。NAS 原片不受影响。</p>
      )}
      <p>{data.photos} 张照片　{data.persons} 位人物　{data.faces} 张人脸</p>
      <div className="transfer-sizes">
        <div>预计 NAS 总占用空间<b>{mb(data.estimated_total_bytes)}</b></div>
        <div>本次增量写入<b>{mb(data.delta_upload_bytes)}</b></div>
      </div>
      <p>缩略图　新增或更新 {data.new_media_count}　复用 {data.reused_media_count}　清理 {data.removed_media_count}</p>
      <p>原地增量更新，不堆积新文件。原片保留在原位置。</p>
      {data.has_existing_index && !data.existing_revision && <p>保存后将替换旧版索引，请同步更新其他工作站。</p>}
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
          <button type="button" className="control secondary" disabled={sending || picker.picking} onClick={onClose}>取消</button>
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
      <p>下次「双向同步 NAS」后，其他工作站同步时才会移除这些照片。</p>
    </Confirmation>
  )
}

function suggestedIndex(root: string) {
  return root.trim() ? root.trim().replace(/[\\/]+$/, '') + '\\_NasPhotoCatalog' : ''
}

function isProbeablePath(value: string) {
  return /^(?:[A-Za-z]:[\\/]|\\\\)/.test(value.trim())
}

export function NasSetup({ settings, busy, onSaved, onJobStarted, onSyncExisting }: {
  settings: SystemInfo['settings']; busy: boolean; onSaved: () => Promise<void>; onJobStarted: (job: JobState) => void; onSyncExisting?: (protocol?: number) => Promise<void>
}) {
  const [root, setRoot] = useState(settings.photo_root)
  const [folders, setFolders] = useState<string[]>([])
  const [adding, setAdding] = useState(false)
  const [share, setShare] = useState(settings.index_share || suggestedIndex(settings.photo_root))
  const [err, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [resolving, setResolving] = useState(false)
  const resolvingRef = useRef(false)
  const [probe, setProbe] = useState<SyncProbeStatus | null>(null)
  const [probing, setProbing] = useState(() => isProbeablePath(settings.index_share || suggestedIndex(settings.photo_root)))
  const probedShareRef = useRef('')

  const updateShare = (next: string) => {
    setShare(next)
    probedShareRef.current = ''
    setProbe(null)
    setProbing(isProbeablePath(next))
  }

  useEffect(() => {
    const trimmed = share.trim()
    probedShareRef.current = ''
    setProbe(null)
    if (!isProbeablePath(trimmed)) {
      setProbing(false)
      return
    }
    setProbing(true)
    const ctrl = new AbortController()
    const timer = window.setTimeout(() => {
      api.syncProbe(trimmed, ctrl.signal)
        .then((res) => {
          if (!ctrl.signal.aborted) {
            probedShareRef.current = trimmed
            setProbe(res)
          }
        })
        .catch(() => {
          if (!ctrl.signal.aborted) {
            probedShareRef.current = ''
            setProbe(null)
          }
        })
        .finally(() => { if (!ctrl.signal.aborted) setProbing(false) })
    }, 350)
    return () => { window.clearTimeout(timer); ctrl.abort() }
  }, [share])

  const resolveProbe = async (): Promise<SyncProbeStatus | null> => {
    const trimmed = share.trim()
    if (!isProbeablePath(trimmed)) return null
    if (!probing && probe !== null && probedShareRef.current === trimmed) {
      return probe
    }
    setProbing(true)
    try {
      const res = await api.syncProbe(trimmed)
      probedShareRef.current = trimmed
      setProbe(res)
      return res
    } catch {
      probedShareRef.current = ''
      setProbe(null)
      return null
    } finally {
      setProbing(false)
    }
  }

  const changeRoot = (value: string) => {
    if (!share.trim() || share === suggestedIndex(root)) updateShare(suggestedIndex(value))
    setFolders([])
    setRoot(value)
  }
  const source = useFolderPicker('选择 NAS 原片路径', changeRoot, setError)
  const target = useFolderPicker('选择 NAS 索引保存路径', updateShare, setError)
  const syncFromNas = async (resolvedProbe?: SyncProbeStatus | null) => {
    if (busy || saving || syncing || resolvingRef.current) return
    setSyncing(true)
    setError('')
    try {
      const latestProbe = resolvedProbe !== undefined ? resolvedProbe : await resolveProbe()
      await api.updateSettings({ photo_root: root.trim(), index_share: share.trim(), nas_source_folders: [] })
      if (latestProbe?.protocol === 2) {
        if (onSyncExisting) {
          await onSyncExisting(2)
        } else {
          await api.transferCatalog('sync')
          await onSaved()
        }
      } else if (onSyncExisting) {
        await onSyncExisting(3)
      } else {
        await api.syncRun()
        await onSaved()
      }
    } catch (e: any) {
      setError(e.message)
    } finally {
      setSyncing(false)
    }
  }
  const startFirstScan = async (resolvedProbe?: SyncProbeStatus | null) => {
    if (busy || saving || syncing || resolvingRef.current) return
    let latestProbe = resolvedProbe
    if (latestProbe === undefined) {
      resolvingRef.current = true
      setResolving(true)
      try {
        latestProbe = await resolveProbe()
      } finally {
        resolvingRef.current = false
        setResolving(false)
      }
    }
    if (latestProbe?.exists && !window.confirm('检测到该共享目录已存在团队图库索引，建议直接「同步现有图库」免重扫。确定仍要重新扫描原片建库吗？')) {
      return
    }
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
  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (busy || saving || syncing || resolvingRef.current) return
    resolvingRef.current = true
    setResolving(true)
    let latestProbe: SyncProbeStatus | null = null
    try {
      latestProbe = await resolveProbe()
    } finally {
      resolvingRef.current = false
      setResolving(false)
    }
    if (latestProbe?.exists) {
      await syncFromNas(latestProbe)
      return
    }
    await startFirstScan(latestProbe)
  }
  return (
    <main className="nas-setup">
      <form onSubmit={submit}>
        <h1>连接你的 NAS 图库</h1>
        <p>所有工作站共享同一份 NAS 索引与原片。若 NAS 已有其他电脑建立的共享索引，请直接同步免重扫。</p>
        <fieldset disabled={busy || saving || syncing || resolving || source.picking || target.picking}>
          <label htmlFor="nas-source">NAS 原片路径</label>
          <div className="nas-field-row">
            <input
              id="nas-source"
              value={root}
              placeholder="\\NAS\Photos"
              onChange={(e) => changeRoot(e.target.value)}
            />
            <BrowseButton {...source} />
          </div>
          <label htmlFor="nas-share">NAS 共享索引路径</label>
          <div className="nas-field-row">
            <input
              id="nas-share"
              value={share}
              placeholder="\\NAS\Photos\_NasPhotoCatalog"
              onChange={(e) => updateShare(e.target.value)}
            />
            <BrowseButton {...target} />
          </div>
          <div className={`rounded-lg border p-4 mt-5 space-y-2 text-xs ${probe?.exists ? 'bg-blue-50 border-blue-400 text-blue-950 ring-2 ring-blue-100' : 'bg-blue-50 border-blue-200 text-blue-900'}`}>
            <div className="flex items-center justify-between gap-2">
              <strong>
                {probe?.exists
                  ? (probe.protocol === 2 ? '已检测到旧版 v2 共享图库（可直接拉取免重扫）' : '已检测到 NAS 现有共享图库（强烈推荐直接同步）')
                  : '新电脑接入已有图库（推荐）'}
              </strong>
              {probing && <span className="text-blue-600 inline-flex items-center gap-1"><Loader2 size={12} className="animate-spin" /> 探测中…</span>}
            </div>
            {probe?.exists ? (
              <p className="!my-1 text-blue-900 font-medium">
                {probe.protocol === 3 ? (
                  <>
                    发现 v3 双向同步共享库 (R{probe.revision ?? 0})
                    {probe.photos ? ` · ${probe.photos.toLocaleString()} 张照片` : ''}
                    {probe.persons ? ` · ${probe.persons.toLocaleString()} 位人物` : ''}
                    {probe.device_name ? ` · 最近维护：${probe.device_name}` : ''}
                    。直接双向同步即可复用全部索引与人脸标签，无需重新扫描原片。
                  </>
                ) : (
                  <>
                    发现旧版 v2 共享库
                    {probe.photos ? ` · ${probe.photos.toLocaleString()} 张照片` : ''}
                    {probe.persons ? ` · ${probe.persons.toLocaleString()} 位人物` : ''}
                    。将通过 v2 协议拉取现有索引与人物标签（免重扫），拉取后可随时执行「双向同步 NAS」升级为 v3。
                  </>
                )}
              </p>
            ) : probe?.error ? (
              <p className="!my-1 text-amber-900">
                探测共享索引目录失败：{probe.error}。请检查路径或网络权限。
              </p>
            ) : (
              <p className="!my-1">如果团队其他电脑已经扫描并同步过该共享目录，直接点击下方按钮拉取现有索引与人物标签，避免重复扫描原片。</p>
            )}
            <button
              type={probe?.exists ? 'submit' : 'button'}
              className="control primary !mt-2"
              disabled={!root.trim() || !share.trim() || syncing}
              onClick={probe?.exists ? undefined : () => void syncFromNas()}
            >
              {syncing
                ? (probe?.protocol === 2 ? '正在从 NAS 拉取 v2 图库…' : '正在从 NAS 同步现有图库…')
                : (probe?.exists && probe.protocol === 2
                  ? '从 NAS 拉取现有 v2 图库（免重扫）'
                  : '直接从 NAS 同步现有图库（免重扫）')}
            </button>
          </div>
          <section className="setup-folders">
            <div className="flex justify-between items-center">
              <b>{folders.length ? '只扫描以下 ' + folders.length + ' 个目录' : '首次建库：扫描整个根目录'}</b>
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
          <button
            type="button"
            className="control secondary"
            disabled={!root.trim() || !share.trim()}
            onClick={() => void startFirstScan()}
          >
            {busy ? '正在建立索引…' : saving ? '正在连接…' : '首次建库：保存路径并扫描原片与人脸'}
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


export function SyncConflictsModal({ onClose, onContinue }: { onClose: () => void; onContinue: () => void }) {
  const [items, setItems] = useState<SyncConflict[]>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    api.syncConflicts().then(r => setItems(r.conflicts)).catch(e => setError(e.message))
  }, [])
  const resolve = async (id: string, choice: 'keep_local' | 'keep_remote') => {
    setBusy(true)
    setError('')
    try {
      await api.resolveConflict(id, choice)
      setItems(rows => rows?.filter(row => row.id !== id))
    } catch (e: any) { setError(e.message) }
    finally { setBusy(false) }
  }
  const resolveAll = async (choice: 'keep_local' | 'keep_remote') => {
    const count = items?.length ?? 0
    if (!count) return
    if (!window.confirm(`确认将全部 ${count} 项同步冲突统一${choice === 'keep_local' ? '保留本机版本' : '采用 NAS 远端版本'}？`)) return
    setBusy(true)
    setError('')
    try {
      await api.resolveAllConflicts(choice)
      const latest = await api.syncConflicts()
      setItems(latest.conflicts)
    } catch (e: any) { setError(e.message) }
    finally { setBusy(false) }
  }
  return <Sheet onClose={() => { if (!busy) onClose() }}>
    <div className="max-w-2xl">
      <header className="sheet-head flex justify-between items-center gap-3 flex-wrap border-b border-gray-200">
        <h3 id="sheet-title" className="font-semibold">
          确认同步冲突{items ? ` (${items.length} 项)` : ''}
        </h3>
        <div className="flex items-center gap-2">
          {items && items.length > 0 && (
            <>
              <button type="button" disabled={busy} className="control secondary" onClick={() => void resolveAll('keep_local')}>全部保留本机</button>
              <button type="button" disabled={busy} className="control secondary" onClick={() => void resolveAll('keep_remote')}>全部采用 NAS</button>
            </>
          )}
          <button type="button" className="icon-control" aria-label="关闭" disabled={busy} onClick={onClose}><X size={18} /></button>
        </div>
      </header>
      <div className="sheet-body space-y-3">
        {error && <p role="alert" className="text-red-700 text-sm">{error}</p>}
        {!items && !error && <p className="text-sm text-gray-500">正在读取冲突…</p>}
        {items?.length === 0 && (
          <p className="text-sm text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2.5">
            全部同步冲突已裁决完成，请点击下方「继续同步」完成本次双向同步。
          </p>
        )}
        {items?.map(item => {
          const crop = item.local.face_crop_url || item.remote.face_crop_url
          const photoName = item.local.photo_file_name || item.remote.photo_file_name
          const localText = item.local.display_label || (typeof item.local.value === 'string' ? item.local.value : JSON.stringify(item.local.value))
          const remoteText = item.remote.display_label || (typeof item.remote.value === 'string' ? item.remote.value : JSON.stringify(item.remote.value))
          return <section key={item.id} className="border-t first:border-t-0 py-3 first:pt-0 space-y-2 text-sm">
            <div className="flex items-start gap-3">
              {crop && <AvatarImg src={crop} alt="" className="w-14 h-14 rounded-lg object-cover border border-gray-200 shrink-0" />}
              <div className="min-w-0 flex-1 space-y-1">
                <strong className="block">{item.summary}</strong>
                {photoName && <span className="text-xs text-gray-500">涉及照片：{photoName}</span>}
              </div>
            </div>
            <div className="grid grid-cols-2 gap-4 break-all">
              <div className="rounded-lg bg-gray-50 p-2.5 space-y-2">
                <div className="text-xs text-gray-500">本机修改</div>
                <div className="font-medium text-gray-900">{localText}</div>
                <button type="button" disabled={busy} className="control secondary" onClick={() => void resolve(item.id, 'keep_local')}>保留本机</button>
              </div>
              <div className="rounded-lg bg-blue-50 p-2.5 space-y-2">
                <div className="text-xs text-blue-700">NAS 远端修改</div>
                <div className="font-medium text-blue-950">{remoteText}</div>
                <button type="button" disabled={busy} className="control secondary" onClick={() => void resolve(item.id, 'keep_remote')}>采用 NAS</button>
              </div>
            </div>
          </section>
        })}
      </div>
      <footer className="sheet-foot flex justify-end gap-2">
        <button type="button" disabled={busy} className="control secondary" onClick={onClose}>关闭</button>
        {items?.length === 0 && (
          <button type="button" disabled={busy} className="control primary" onClick={onContinue}>继续同步</button>
        )}
      </footer>
    </div>
  </Sheet>
}

const issueLabels:Record<string,string> = {
  empty_file:'空文件', decode_failed:'解码失败', missing_source:'原片缺失', permission_denied:'无访问权限',
  analysis_failed:'识别失败', import_failed:'导入失败', unindexed:'未入库',
}
const states = {open:'待处理',ignored:'已忽略',resolved:'已恢复'} as const

export function IssuesModal({root,readonly,busy:externalBusy=false,job,track,refresh,onClose}:{
  root:string; readonly:boolean; busy?:boolean; job:JobState|null; track:(job:JobState)=>void
  refresh:()=>Promise<unknown>; onClose:()=>void
}) {
  const [status,setStatus]=useState<IssueStatus>('open')
  const [category,setCategory]=useState('')
  const [q,setQ]=useState('')
  const [offset,setOffset]=useState(0)
  const [data,setData]=useState<IssuePage>()
  const [loadedFilter,setLoadedFilter]=useState<{status:IssueStatus;category:string;q:string}|null>(null)
  const [msg,setMsg]=useState('')
  const [acting,setActing]=useState(false)
  const actingRef=useRef(false)
  const [tick,reload]=React.useReducer(n=>n+1,0)
  const jobRunning=job?.status==='queued'||job?.status==='running'
  const writeBusy=externalBusy||jobRunning||acting
  const filterSynced=Boolean(
    loadedFilter
    && loadedFilter.status===status
    && loadedFilter.category===category
    && loadedFilter.q===q
  )
  useEffect(()=>{
    const controller=new AbortController()
    const reqFilter={status,category,q}
    const timer=setTimeout(()=>api.issues(status,category,q,offset,controller.signal).then(page=>{
      if (controller.signal.aborted) return
      if (offset && !page.items.length) setOffset(0)
      else {
        setData(page)
        setLoadedFilter(reqFilter)
      }
    }).catch(e=>{if (!controller.signal.aborted) setMsg(e.message)}),150)
    return ()=>{clearTimeout(timer);controller.abort()}
  },[status,category,q,offset,tick,jobRunning])
  async function act(fn:()=>Promise<unknown>) {
    if (actingRef.current) return
    actingRef.current=true
    setActing(true)
    setMsg('')
    try { await fn() } catch(e:any) {setMsg(e.message)}
    finally {
      actingRef.current=false
      setActing(false)
    }
  }
  return <Sheet onClose={onClose}><div className="issue-sheet text-sm">
    <header className="sheet-head space-y-3">
      <h3 id="sheet-title">资料库健康 · 问题原片清单</h3>
      <div className="flex gap-2 flex-wrap">
        {!readonly && <>
          <button className="control primary" disabled={writeBusy} onClick={()=>act(()=>api.auditIssues().then(track))}>排查未入库/损坏原片</button>
          <button className="control" disabled={writeBusy||!data?.summary.open} onClick={()=>act(()=>api.retryIssues().then(track))}>重试待处理原片</button>
          {status === 'open' && (data?.total ?? 0) > 0 && (
            <button
              className="control secondary"
              disabled={writeBusy || !filterSynced}
              onClick={() => {
                if (!loadedFilter || !filterSynced) return
                const target = loadedFilter
                if (!window.confirm(`确认批量忽略当前筛选下的 ${data?.total ?? 0} 条待处理问题记录？`)) return
                void act(async () => {
                  const res = await api.ignoreFilteredIssues(target.category, target.q)
                  setMsg(`已批量忽略 ${res.ignored} 条记录`)
                  reload()
                  await refresh()
                })
              }}
            >
              批量忽略当前筛选 ({data?.total})
            </button>
          )}
        </>}
        <button className="control" disabled={acting} title="导出此类别的全部状态" onClick={()=>act(()=>api.exportIssues(category))}>导出 CSV</button>
      </div>
      <div className="review-tabs">
        {(Object.keys(states) as IssueStatus[]).map(k=><button key={k} aria-pressed={k===status}
          onClick={()=>{setStatus(k);setOffset(0)}}>{states[k]} {data?.summary[k]??0}</button>)}
        <select aria-label="问题类别" value={category} onChange={e=>{setCategory(e.target.value);setOffset(0)}}>
          <option value="">全部类别</option>
          {Object.entries(issueLabels).map(([k,v])=><option key={k} value={k}>{v}</option>)}
        </select>
        <input placeholder="搜索文件名、路径或原因" value={q} onChange={e=>{setQ(e.target.value);setOffset(0)}}/>
      </div>
      <p role="status">{jobRunning ? job?.message : job?.kind.endsWith('_issues') ? job.error||job.message : ''} {msg}</p>
      {jobRunning && job && <progress className="w-full" max={1} value={job.total?job.progress:undefined}/>}
    </header>
    <section className="sheet-body divide-y">
      {data?.total===0 && <p className="py-10 text-center text-gray-500">当前筛选下没有问题原片</p>}
      {data?.items.map(row=><article key={row.id} className="py-4 space-y-2 break-all">
        <strong>{row.file_name}</strong> <span className="rounded bg-amber-50 text-amber-800 px-2">{issueLabels[row.category]||row.category}</span>
        <p className="text-gray-500">{row.rel_path} · {row.file_size.toLocaleString()} 字节 · 重试 {row.retry_count} 次</p>
        <p>{row.detail}</p>
        <div className="flex gap-4 text-blue-700">
          <button disabled={acting} onClick={()=>act(async()=>{
            await copyText(joinWinPath(root, row.rel_path))
            setMsg('已复制路径')
          })}>复制路径</button>
          <button disabled={acting} onClick={()=>act(()=>api.revealIssue(row.id))}>定位文件</button>
          {!readonly && <>
            <button disabled={writeBusy} onClick={()=>act(()=>api.retryIssues([row.id]).then(track))}>重试</button>
            <button disabled={writeBusy} onClick={()=>act(async()=>{
              await api.issueStatus(row.id,row.status==='open'?'ignored':'open')
              reload()
              await refresh()
            })}>{row.status==='open'?'忽略':'恢复'}</button>
          </>}
        </div>
      </article>)}
    </section>
    <footer className="sheet-foot flex items-center gap-3">
      共 {data?.total??0} 项
      <button className="control secondary" disabled={!offset} onClick={()=>setOffset(offset-50)}>上一页</button>
      <button className="control secondary" disabled={offset+50>=(data?.total??0)} onClick={()=>setOffset(offset+50)}>下一页</button>
      <button className="control primary ml-auto" onClick={onClose}>关闭</button>
    </footer>
  </div></Sheet>
}

import React, { useCallback, useEffect, useState } from 'react'
import {
  CheckCircle2,
  Folder,
  FolderOpen,
  Images,
  Loader2,
  RefreshCw,
  Search,
  Server,
  Settings,
  Share,
  Users,
  X,
} from 'lucide-react'
import { api } from './api'
import { LibraryView } from './components/LibraryView'
import {
  AddSourceFolder,
  ConfirmPublish,
  ExportModal,
  NasSetup,
  RemoveSourceFolder,
  SettingsModal,
} from './components/Modals'
import { NasPhotoViewer } from './components/NasPhotoViewer'
import { PeopleStudio } from './components/PeopleStudio'
import type {
  BatchInfo,
  JobState,
  PeopleStats,
  PersonOut,
  PhotoSummary,
  SystemInfo,
} from './types'

const EMPTY_STATS: PeopleStats = {
  total_persons: 0,
  fg_faces: 0,
  bg_faces: 0,
  auto_faces: 0,
  manual_faces: 0,
  pending_faces: 0,
  cluster_count: 0,
  hard_negatives: 0,
}

export default function App() {
  const [sysInfo, setSysInfo] = useState<SystemInfo | null>(null)
  const [view, setView] = useState<'library' | 'people'>('library')

  const [photos, setPhotos] = useState<PhotoSummary[]>([])
  const [batches, setBatches] = useState<BatchInfo[]>([])
  const [persons, setPersons] = useState<PersonOut[]>([])
  const [peopleStats, setPeopleStats] = useState<PeopleStats>(EMPTY_STATS)

  const [activeBatch, setActiveBatch] = useState('')
  const [activeFolder, setActiveFolder] = useState('')
  const [folders, setFolders] = useState<Awaited<ReturnType<typeof api.listFolders>>>([])
  const [addFolder, setAddFolder] = useState(false)
  const [removeFolder, setRemoveFolder] = useState('')
  const [selectedPersonIds, setSelectedPersonIds] = useState<string[]>([])
  const [searchInput, setSearchInput] = useState('')
  const [searchQuery, setSearchQuery] = useState('')

  const [showExport, setShowExport] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  const [activeJob, setActiveJob] = useState<JobState | null>(null)
  const [toast, setToast] = useState('')

  const role = sysInfo?.settings.catalog_role
  const reader = role === 'reader'
  const publisher = role === 'publisher'
  const [transfer, setTransfer] = useState(false)
  const productName = '人物分类图库'
  useEffect(() => { document.title = productName }, [])

  const [estimate, setEstimate] = useState<Awaited<ReturnType<typeof api.previewCatalog>> | null>(null)
  const [deleting, setDeleting] = useState(false)
  const jobBusy = activeJob?.status === 'running' || activeJob?.status === 'queued'
  const sources = sysInfo?.settings.nas_source_folders ?? []
  const excluded = sysInfo?.library_stats.excluded_folders ?? []
  const [folderQuery, setFolderQuery] = useState('')
  const setup = publisher && !sources.length && !excluded.length && sysInfo?.library_stats.photo_count === 0
  const [allowEmptySave, setAllowEmptySave] = useState(false)
  const [total, setTotal] = useState(0)
  const [loadingMore, setLoadingMore] = useState(false)
  const [viewerId, setViewerId] = useState('')
  const viewerIndex = viewerId ? photos.findIndex((p) => p.id === viewerId) : -1
  const changeViewer = (i: number) => setViewerId(photos[i]?.id ?? '')
  useEffect(() => {
    if (viewerId && (viewerIndex < 0 || view !== 'library')) setViewerId('')
  }, [viewerId, viewerIndex, view])
  const [exportTarget, setExportTarget] = useState<PhotoSummary | null>(null)

  const listVersion = React.useRef(0)
  const listAbort = React.useRef<AbortController | null>(null)
  const lastLiveRefresh = React.useRef(0)

  const trackJob = (job: JobState) => setActiveJob({ ...job, status: 'queued' })

  const showToast = useCallback((msg: string) => {
    setToast(msg)
    window.setTimeout(() => setToast((cur) => (cur === msg ? '' : cur)), 5000)
  }, [])

  const infoSeq = React.useRef(0)
  const loadSystem = useCallback(async () => {
    const seq = ++infoSeq.current
    const info = await api.getSystemInfo()
    if (seq !== infoSeq.current) return
    setSysInfo(info)
    setAllowEmptySave(Boolean(info.library_stats.empty_removal))
    const dirs = await api.listFolders()
    if (seq === infoSeq.current) {
      setFolders(dirs)
      setActiveFolder((path) => (path && !dirs.some((d) => d.path === path) ? '' : path))
    }
  }, [])

  const peopleSeq = React.useRef(0)
  const loadPeople = useCallback(async () => {
    const seq = ++peopleSeq.current
    const res = await api.listPeople()
    if (seq !== peopleSeq.current) return
    setPersons(res.persons)
    setPeopleStats(res.stats)
    const ids = new Set(res.persons.map((p) => p.id))
    setSelectedPersonIds((prev) => (prev.every((id) => ids.has(id)) ? prev : prev.filter((id) => ids.has(id))))
  }, [])

  const batchSeq = React.useRef(0)
  const loadBatches = useCallback(async () => {
    const version = ++batchSeq.current
    const next = await api.listBatches()
    if (version === batchSeq.current) setBatches(next)
  }, [])

  const [revision, refreshView] = React.useReducer((n: number) => n + 1, 0)
  const loadedLimit = React.useRef(120)

  React.useLayoutEffect(() => {
    listVersion.current++
    listAbort.current?.abort()
    loadedLimit.current = 120
    setViewerId('')
    setPhotos([])
    setTotal(0)
  }, [activeBatch, activeFolder, selectedPersonIds, searchQuery])

  const loadPhotos = useCallback(async (offset = 0) => {
    const version = ++listVersion.current
    if (!offset) {
      listAbort.current?.abort()
      listAbort.current = new AbortController()
    }
    const signal = listAbort.current?.signal
    try {
      const p = await api.listPhotos(
        {
          batch: activeBatch,
          folder: activeFolder,
          personIds: selectedPersonIds,
          q: searchQuery,
          limit: offset ? 120 : loadedLimit.current,
          offset,
        },
        signal,
      )
      if (version !== listVersion.current) return
      setTotal(p.total)
      loadedLimit.current = Math.min(5000, Math.max(120, offset + p.items.length))
      setPhotos((prev) => (offset ? [...new Map([...prev, ...p.items].map((item) => [item.id, item])).values()] : p.items))
    } catch (err: any) {
      if (err?.name === 'AbortError') return
      throw err
    }
  }, [activeBatch, activeFolder, selectedPersonIds, searchQuery])

  useEffect(() => {
    Promise.all([loadSystem(), loadPeople(), loadBatches()]).catch((e) => showToast(e.message))
  }, [loadSystem, loadPeople, loadBatches, showToast])

  useEffect(() => {
    if (!role || view !== 'library') return
    loadPhotos().catch((e) => showToast(e.message))
    return () => {
      listVersion.current++
      listAbort.current?.abort()
    }
  }, [loadPhotos, role, view, revision, showToast])

  const startScan = async (path = '', add = false) => {
    const job = await api.scanFolder(path, add)
    trackJob(job)
    if (add) {
      setFolderQuery('')
      setActiveFolder('')
      setActiveBatch('')
      setView('library')
      await loadSystem()
    }
  }

  const removeSource = async () => {
    if (!removeFolder || deleting) return
    setDeleting(true)
    try {
      const result = await api.removeFolder(removeFolder)
      setFolderQuery('')
      if (activeFolder === removeFolder || activeFolder.startsWith(removeFolder + '/')) setActiveFolder('')
      setActiveBatch('')
      setSelectedPersonIds([])
      refreshView()
      await Promise.all([loadSystem(), loadBatches(), loadPeople()])
      showToast(`已移出 ${result.removed_photos} 张照片的索引。原片已保留，保存到 NAS 后可同步`)
    } catch (e: any) {
      showToast(e.message)
    } finally {
      setDeleting(false)
      setRemoveFolder('')
    }
  }

  const transferIndex = async (confirmed = false) => {
    setTransfer(true)
    setActiveJob(null)
    try {
      if (publisher && !confirmed) {
        setEstimate(await api.previewCatalog())
        return
      }
      const result = await api.transferCatalog(reader ? 'sync' : 'publish')
      if (publisher) await loadSystem()
      if (reader) {
        setActiveFolder('')
        refreshView()
        setActiveBatch('')
        setSelectedPersonIds([])
        setSearchInput('')
        setSearchQuery('')
        await Promise.all([loadSystem(), loadPeople(), loadBatches()])
      }
      showToast(`已${reader ? '同步' : '保存'}索引 · ${result.photos} 张 · ${result.persons} 人 · ${result.published_at.replace('T', ' ')}`)
    } catch (e: any) {
      showToast(e.message)
    } finally {
      if (confirmed) setEstimate(null)
      setTransfer(false)
    }
  }

  // Reconnect after refresh without overriding a job started in this tab.
  useEffect(() => {
    if (!role || reader) return
    let closed = false
    api.listJobs().then((jobs) => {
      const running = jobs.find((job) => ['import', 'analyze'].includes(job.kind) && ['queued', 'running'].includes(job.status))
      if (running && !closed) setActiveJob((prev) => prev ?? running)
    }).catch(() => {})
    return () => { closed = true }
  }, [role, reader])

  // Poll active background job
  useEffect(() => {
    if (!activeJob || ['done', 'failed', 'cancelled'].includes(activeJob.status)) return
    let pending = false
    let stopped = false
    const timer = window.setInterval(async () => {
      if (pending) return
      pending = true
      try {
        const latest = await api.getJob(activeJob.id)
        if (stopped) return
        setActiveJob(latest)
        if (
          publisher
          && ['import', 'analyze'].includes(latest.kind)
          && latest.status === 'running'
          && ((latest.result?.indexed ?? 0) > 0 || (latest.result?.analyzed ?? 0) > 0 || latest.result?.phase === 'analyzing')
        ) {
          const now = Date.now()
          if (now - lastLiveRefresh.current >= 1800) {
            lastLiveRefresh.current = now
            refreshView()
            void Promise.all([loadSystem(), loadBatches(), latest.result?.phase === 'analyzing' && loadPeople()])
              .catch((e) => showToast(e.message))
          }
        }
        if (latest.status === 'cancelled' && publisher && ['import', 'analyze'].includes(latest.kind)) {
          refreshView()
          await Promise.all([loadPeople(), loadSystem(), loadBatches()])
          showToast('已暂停后台任务，已导入的照片可直接浏览，稍后可继续识别剩余人脸')
          setActiveJob(null)
        } else if (latest.status === 'done') {
          if (latest.kind !== 'export') {
            refreshView()
            await Promise.all([loadPeople(), loadSystem(), ['import', 'analyze'].includes(latest.kind) && loadBatches()])
          }
          showToast(
            latest.result?.errors?.[0]
              || (latest.kind === 'import' && publisher
                ? (latest.total ? '导入与后台人脸识别完成，可到「人物」打标签或「保存到 NAS」' : '未找到照片，请检查原片路径')
                : latest.message || '后台任务已完成'),
          )
          if (latest.result?.failed || ['import', 'analyze'].includes(latest.kind)) setActiveJob(null)
        } else if (latest.status === 'failed') {
          if (publisher) {
            refreshView()
            await Promise.all([loadSystem(), loadBatches(), loadPeople()])
          }
          showToast(`任务失败：${latest.error || latest.message}`)
        }
      } catch {
        /* retry transient polling failure */
      } finally {
        pending = false
      }
    }, 600)
    return () => {
      stopped = true
      window.clearInterval(timer)
    }
  }, [activeJob, loadBatches, loadPeople, loadSystem, showToast, publisher])

  const handleRevealPhoto = useCallback(async (photoId: string, fileName?: string) => {
    try {
      const res = await api.revealPhoto(photoId)
      showToast(`已在文件夹中定位 ${fileName || res.file_name}`)
    } catch (e: any) {
      showToast(e.message)
    }
  }, [showToast])

  const handleAnalyzePending = useCallback(async () => {
    try {
      const job = await api.analyzePending()
      trackJob(job)
    } catch (e: any) {
      showToast(e.message)
    }
  }, [showToast])

  const albums = React.useMemo(() => {
    const paths = new Set(folders.map((f) => f.path.toLowerCase()))
    return batches.filter((b) => !paths.has(b.batch_name.split('\\').join('/').toLowerCase()))
  }, [batches, folders])

  const selectBatch = (batch: string) => {
    setActiveBatch(batch)
    setActiveFolder('')
    if (view === 'people') setView('library')
  }

  const brand = (
    <div className="brand">
      <svg width="32" height="32" viewBox="0 0 36 36" fill="none" aria-hidden>
        <rect x="2" y="8" width="26" height="24" rx="6" transform="rotate(-11 2 8)" fill="#80c3f2" />
        <rect x="7" y="7" width="27" height="25" rx="6.5" fill="#1673de" stroke="white" strokeWidth="1.8" />
        <circle cx="25" cy="15" r="3" fill="#ffda7c" />
        <path d="M11 24.5 16.5 17 23 24.5Z" fill="white" />
        <path d="M19 24.5 25 19 30 24.5Z" fill="#a5e4fd" />
      </svg>
      <span>{productName}</span>
    </div>
  )

  return (
    <div className="studio">
      <aside className="sidebar">
        {brand}
        <nav aria-label="工作区">
          <button aria-current={view === 'library' ? 'page' : undefined} onClick={() => setView('library')}>
            <Images />NAS 图库
          </button>
          <button aria-current={view === 'people' ? 'page' : undefined} onClick={() => setView('people')}>
            <Users />人物
            {publisher && !!(peopleStats.pending_faces + peopleStats.cluster_count) && (
              <small title="待确认的人脸与待命名的组数">
                {peopleStats.pending_faces + peopleStats.cluster_count}
              </small>
            )}
          </button>
        </nav>
        <div className="rail-content">
          {!setup && (
            <section className="rail-group rail-sources">
              <h2>
                文件夹
                {publisher && (
                  <button disabled={jobBusy || deleting} onClick={() => startScan().catch((e) => showToast(e.message))}>
                    全部扫描
                  </button>
                )}
              </h2>
              {publisher && (
                <button
                  className="source-add"
                  disabled={jobBusy || deleting || transfer}
                  onClick={() => setAddFolder(true)}
                >
                  ＋ 添加文件夹
                </button>
              )}
              {(folders.length > 10 || folderQuery) && (
                <input
                  type="search"
                  className="folder-filter"
                  aria-label="筛选文件夹"
                  placeholder="筛选文件夹"
                  value={folderQuery}
                  onChange={(e) => setFolderQuery(e.target.value)}
                />
              )}
              <div className="rail-list">
                <button aria-pressed={!activeFolder && !activeBatch && view === 'library'} onClick={() => selectBatch('')}>
                  <Images /><span>全部文件夹</span><small>{sysInfo?.library_stats.photo_count ?? 0}</small>
                </button>
                {folders
                  .filter((f) => f.path.toLowerCase().includes(folderQuery.trim().toLowerCase()))
                  .map((f) => (
                    <div className="source-row" key={f.path}>
                      <button
                        title={f.path}
                        aria-label={'查看目录 ' + f.path}
                        aria-pressed={activeFolder === f.path && view === 'library'}
                        onClick={() => { setActiveBatch(''); setActiveFolder(f.path); setView('library') }}
                      >
                        <FolderOpen /><span>{f.path}</span><small>{f.count}</small>
                      </button>
                      {publisher && (
                        <div className="scope-actions">
                          <button
                            title="刷新扫描"
                            aria-label={'刷新扫描 ' + f.path}
                            disabled={jobBusy || deleting}
                            onClick={() => startScan(f.path).catch((e) => showToast(e.message))}
                          >
                            <RefreshCw />
                          </button>
                          <button
                            title="移出图库，保留原片"
                            aria-label={'移出图库 ' + f.path}
                            disabled={jobBusy || deleting || transfer}
                            onClick={() => setRemoveFolder(f.path)}
                          >
                            <X />
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                {publisher && !!excluded.length && (
                  <details className="ignored-folders">
                    <summary>已跳过的文件夹 · {excluded.length}</summary>
                    {excluded.map((path) => (
                      <button
                        key={path}
                        title={path}
                        aria-label={'重新添加 ' + path}
                        disabled={jobBusy || deleting || transfer}
                        onClick={() => startScan(path, true).catch((e) => showToast(e.message))}
                      >
                        <span>{path}</span><small>重新添加</small>
                      </button>
                    ))}
                  </details>
                )}
              </div>
            </section>
          )}
          {!!albums.length && (
            <section className="rail-group">
              <h2>活动相簿</h2>
              <div className="rail-list">
                {albums.map((b) => (
                  <div className="album-row" key={b.batch_name}>
                    <button
                      title={b.batch_name}
                      aria-pressed={activeBatch === b.batch_name && view !== 'people'}
                      onClick={() => selectBatch(b.batch_name)}
                    >
                      <Folder /><span>{b.batch_name || '未命名活动'}</span><small>{b.count}</small>
                    </button>
                  </div>
                ))}
              </div>
            </section>
          )}
          {view !== 'people' && (
            <section className="rail-group rail-people">
              <h2>
                按人物查找
                {selectedPersonIds.length
                  ? <button onClick={() => setSelectedPersonIds([])}>清除</button>
                  : <span>可多选</span>}
              </h2>
              <div className="rail-list">
                {persons.map((p) => (
                  <button
                    key={p.id}
                    title={p.name + (p.role_tag ? ' · ' + p.role_tag : '')}
                    aria-pressed={selectedPersonIds.includes(p.id)}
                    onClick={() => setSelectedPersonIds((prev) => (prev.includes(p.id) ? prev.filter((id) => id !== p.id) : [...prev, p.id]))}
                  >
                    {p.cover_url ? <img src={p.cover_url} loading="lazy" alt="" /> : <i>{p.name[0]}</i>}
                    <span>{p.name}</span><small>{p.photo_count}</small>
                  </button>
                ))}
                {!persons.length && <p>{reader ? '同步后可按姓名查找。' : '在「人物」中为照片里的人命名。'}</p>}
              </div>
            </section>
          )}
        </div>
        <div className="rail-foot">
          <Server size={16} />
          <span>{reader ? 'NAS 查阅端' : 'NAS 维护端'}</span>
          <small>{sysInfo?.library_stats.photo_count ?? 0} 张</small>
        </div>
      </aside>

      <div className="workspace">
        <header className="studio-toolbar">
          <form
            onSubmit={(e) => {
              e.preventDefault()
              setSearchQuery(searchInput.trim())
              setView('library')
            }}
            role="search"
            className="studio-search"
          >
            <Search size={17} />
            <input
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="搜索人物、活动、日期或标签"
              title="可用「姓名 + 姓名」查找合照"
              aria-label="搜索图库"
            />
            {(searchInput || searchQuery) && (
              <button
                type="button"
                onClick={() => {
                  setSearchInput('')
                  setSearchQuery('')
                }}
                aria-label="清空搜索"
              >
                <X size={13} />
              </button>
            )}
          </form>

          <div className="toolbar-actions">
            <button
              disabled={transfer || jobBusy || deleting || (setup && !allowEmptySave)}
              onClick={() => void transferIndex()}
              className={reader ? 'control primary' : 'control secondary'}
            >
              <RefreshCw size={15} className={transfer ? 'animate-spin' : ''} />
              {transfer ? (publisher && !estimate ? '估算中…' : '传输中…') : reader ? '同步索引' : '保存到 NAS'}
            </button>
            <button
              onClick={() => {
                setExportTarget(null)
                setShowExport(true)
              }}
              className={reader ? 'control secondary' : 'control primary'}
            >
              <Share size={16} /> 导出原片
            </button>
            <button
              onClick={() => setShowSettings(true)}
              title="设置"
              className="icon-control"
              aria-label="设置"
            >
              <Settings size={19} />
            </button>
          </div>
        </header>

        {view === 'library' && setup && sysInfo && (
          <NasSetup
            settings={sysInfo.settings}
            busy={jobBusy}
            onSaved={async () => { await Promise.all([loadSystem(), loadBatches(), loadPeople()]); refreshView() }}
            onJobStarted={trackJob}
          />
        )}
        {view === 'library' && !setup && (
          <LibraryView
            publisher={publisher}
            reader={reader}
            total={total}
            loadingMore={loadingMore}
            onMore={async () => {
              setLoadingMore(true)
              try { await loadPhotos(photos.length) }
              catch (e: any) { showToast(e.message) }
              finally { setLoadingMore(false) }
            }}
            photos={photos}
            batches={batches}
            activeBatch={activeFolder || activeBatch}
            selectedPersons={persons.filter((p) => selectedPersonIds.includes(p.id))}
            pendingAnalysisCount={sysInfo?.library_stats.pending_analysis_count ?? 0}
            jobBusy={jobBusy}
            onClearPersons={() => setSelectedPersonIds([])}
            onAnalyzePending={handleAnalyzePending}
            onReveal={(photo) => void handleRevealPhoto(photo.id, photo.file_name)}
            onOpenReview={changeViewer}
            onOpenImport={() => startScan().catch((e) => showToast(e.message))}
          />
        )}

        {view === 'people' && (
          <PeopleStudio
            reader={reader || jobBusy}
            persons={persons}
            stats={peopleStats}
            onRefresh={async () => { await Promise.all([loadPeople(), loadSystem()]); refreshView() }}
            onViewPersonPhotos={(pid) => {
              setActiveFolder('')
              setActiveBatch('')
              setSearchInput('')
              setSearchQuery('')
              setSelectedPersonIds([pid])
              setView('library')
            }}
            onRevealPhoto={(photoId, fileName) => void handleRevealPhoto(photoId, fileName)}
            onToast={showToast}
          />
        )}

        {view === 'library' && viewerIndex >= 0 && (
          <NasPhotoViewer
            key={viewerId}
            readOnly={jobBusy}
            photos={photos}
            index={viewerIndex}
            publisher={publisher}
            persons={persons}
            suspended={showExport || showSettings}
            onChangeIndex={changeViewer}
            onClose={() => setViewerId('')}
            onReveal={(photo) => void handleRevealPhoto(photo.id, photo.file_name)}
            onExport={(photo) => { setExportTarget(photo); setShowExport(true) }}
            onPhotoUpdated={(updated) => {
              setPhotos((prev) => prev.map((p) => (p.id === updated.id ? updated : p)))
            }}
            onRefreshPeople={async () => {
              refreshView()
              await Promise.all([loadPeople(), loadSystem()])
            }}
            onToast={showToast}
          />
        )}

        <footer className="status-bar" role="status">
          <div className="flex items-center gap-3 min-w-0">
            {activeJob && ['queued', 'running'].includes(activeJob.status) ? (
              <div className="flex min-w-0 items-center gap-2 text-blue-700">
                <Loader2 size={12} className="animate-spin" />
                <span className="truncate">{activeJob.message}</span>
                <div
                  role="progressbar"
                  aria-label="后台任务进度"
                  aria-valuenow={Math.round(activeJob.progress * 100)}
                  className="w-28 shrink-0 h-1.5 bg-gray-200 rounded-full overflow-hidden"
                >
                  <div className="h-full bg-blue-600 transition-all" style={{ width: `${Math.round(activeJob.progress * 100)}%` }} />
                </div>
                <button
                  onClick={() => api.cancelJob(activeJob.id).catch((e) => showToast(e.message))}
                  className="shrink-0 text-red-700 hover:underline"
                >
                  取消
                </button>
              </div>
            ) : toast ? (
              <span className="text-blue-700 truncate" title={toast}>{toast}</span>
            ) : activeJob?.status === 'done' && activeJob.result?.output_dir ? (
              <div className="flex items-center gap-2 text-blue-700">
                <CheckCircle2 size={12} />
                <span>已导出 {activeJob.result.exported} 个原片文件</span>
                <button
                  onClick={() => api.openFolder(activeJob.result.output_dir)}
                  className="underline flex items-center gap-1 text-blue-700"
                >
                  <FolderOpen size={11} /> 打开导出目录
                </button>
              </div>
            ) : (
              <span className="truncate">
                {reader ? '可离线查找，预览和导出需连接 NAS' : '修改人物分类后请保存到 NAS'}
              </span>
            )}
          </div>

          {sysInfo && (
            <span className="shrink-0">
              {sysInfo.library_stats.photo_count} 张照片　{sysInfo.library_stats.person_count} 位人物
            </span>
          )}
        </footer>
      </div>

      {addFolder && publisher && sysInfo && (
        <AddSourceFolder
          root={sysInfo.settings.photo_root}
          onClose={() => setAddFolder(false)}
          onSubmit={(path) => startScan(path, true)}
        />
      )}
      {removeFolder && publisher && (
        <RemoveSourceFolder
          folder={removeFolder}
          busy={deleting}
          onClose={() => setRemoveFolder('')}
          onConfirm={removeSource}
        />
      )}
      {estimate && publisher && (
        <ConfirmPublish
          data={estimate}
          busy={transfer}
          onClose={() => setEstimate(null)}
          onConfirm={() => void transferIndex(true)}
        />
      )}
      {showExport && (
        <ExportModal
          folder={view === 'library' ? activeFolder : ''}
          single={exportTarget}
          query={view === 'library' ? searchQuery : ''}
          activeBatch={view === 'people' ? '' : activeBatch}
          selectedPersonIds={view === 'library' ? selectedPersonIds : []}
          persons={persons}
          onClose={() => { setShowExport(false); setExportTarget(null) }}
          onJobStarted={trackJob}
        />
      )}
      {showSettings && sysInfo && (
        <SettingsModal
          sysInfo={sysInfo}
          onClose={() => setShowSettings(false)}
          onSaved={async () => {
            refreshView()
            await Promise.all([loadSystem(), loadPeople(), loadBatches()])
            showToast('设置已保存')
          }}
        />
      )}
    </div>
  )
}

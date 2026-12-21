import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  CheckCircle2,
  ScanSearch,
  FolderOpen,
  Images,
  Loader2,
  Minimize2,
  RefreshCw,
  Search,
  Server,
  Settings,
  Share,
  Users,
  X,
} from 'lucide-react'
import { api } from './api'
import { FolderTree } from './components/FolderTree'
import { ReferenceDialog, VisualBanner, useVisualSearch } from './components/VisualSearch'
import { LibraryView } from './components/LibraryView'
import {
  AddSourceFolder,
  SyncConflictsModal,
  ConfirmPublish,
  ExportErrorsModal,
  ExportModal,
  NasSetup,
  RemoveSourceFolder,
  SettingsModal, IssuesModal,
} from './components/Modals'
import { NasPhotoViewer } from './components/NasPhotoViewer'
import { PeopleStudio } from './components/PeopleStudio'
import type {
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
  cluster_count: 0, frequent_cluster_count: 0, singleton_cluster_count: 0,
  hard_negatives: 0,
}

function fmtDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}秒`
  const m = Math.floor(s / 60)
  const remS = s % 60
  if (m < 60) return remS ? `${m}分${remS}秒` : `${m}分`
  const h = Math.floor(m / 60)
  const remM = m % 60
  return remM ? `${h}小时${remM}分` : `${h}小时`
}

export default function App() {
  const [sysInfo, setSysInfo] = useState<SystemInfo | null>(null)
  const [view, setView] = useState<'library' | 'people'>('library')

  const [photos, setPhotos] = useState<PhotoSummary[]>([])
  const [persons, setPersons] = useState<PersonOut[]>([])
  const [peopleStats, setPeopleStats] = useState<PeopleStats>(EMPTY_STATS)

  const [activeFolder, setActiveFolder] = useState('')
  const [folders, setFolders] = useState<Awaited<ReturnType<typeof api.listFolders>>>([])
  const [addFolder, setAddFolder] = useState(false)
  const [removeFolder, setRemoveFolder] = useState('')
  const [selectedPersonIds, setSelectedPersonIds] = useState<string[]>([])
  const [searchInput, setSearchInput] = useState('')
  const [searchQuery, setSearchQuery] = useState('')

  const [sortOrder,setSortOrder] = useState<'desc'|'asc'>('desc')
  const [dateFrom,setDateFrom] = useState('')
  const [dateTo,setDateTo] = useState('')
  const [onlyRaw,setOnlyRaw] = useState(false)
  const [personMode,setPersonMode] = useState<'all'|'any'>('all')
  const [photoIds,setPhotoIds] = useState<string[]>()
  const [checkedPhotoIds, setCheckedPhotoIds] = useState<string[]>([])
  const [showExport, setShowExport] = useState(false)
  const [status, setStatus] = useState<Awaited<ReturnType<typeof api.syncCheck>>>()
  const [showSettings, setShowSettings] = useState(false)
  const [showIssues,setShowIssues] = useState(false)
  const [activeJob, setActiveJob] = useState<JobState | null>(null)
  const [toast, setToast] = useState('')
  const [toastAction, setToastAction] = useState<{ label: string; onClick: () => void | Promise<void> } | null>(null)
  const [syncMode, setSyncMode] = useState<'v3' | 'v2'>('v3')

  const role = sysInfo?.settings.catalog_role
  const reader = sysInfo?.reader_only === true
  const publisher = !!sysInfo && !reader
  const [transfer, setTransfer] = useState(false)
  const productName = '人物分类图库'
  useEffect(() => { document.title = productName }, [])

  const [estimate, setEstimate] = useState<Awaited<ReturnType<typeof api.previewCatalog>> | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [exportErrors, setExportErrors] = useState<string[] | null>(null)
  const [peopleActivePersonId, setPeopleActivePersonId] = useState('')
  const jobBusy = activeJob?.status === 'running' || activeJob?.status === 'queued'
  const jobWriting = jobBusy && !['export', 'audit_issues'].includes(activeJob?.kind ?? '')
  const [jobStartedAt, setJobStartedAt] = useState(0)
  const [nowTick, setNowTick] = useState(() => Date.now())
  const jobStartedIdRef = React.useRef('')
  const sources = sysInfo?.settings.nas_source_folders ?? []
  const excluded = sysInfo?.library_stats.excluded_folders ?? []
  const [folderQuery, setFolderQuery] = useState('')
  const setup = publisher && !sources.length && !excluded.length && sysInfo?.library_stats.photo_count === 0
  const [allowEmptySave, setAllowEmptySave] = useState(false)
  const [total, setTotal] = useState(0)
  const [loadingMore, setLoadingMore] = useState(false)
  const [viewerId, setViewerId] = useState('')
  const allowPaste = view === 'library' && !viewerId && !showExport && !showSettings && !addFolder
    && !estimate && !removeFolder && !setup
  const showResults = useCallback(() => {
    setView('library')
    setViewerId('')
  }, [])
  const visual = useVisualSearch(allowPaste, showResults)
  const shown = visual.result?.items ?? photos
  const [snapshot,setSnapshot] = useState<PhotoSummary[]>([])
  const live = view === 'people' ? snapshot : shown
  const viewerPhotos = viewerId && live.some(p=>p.id===viewerId) ? live : snapshot
  const viewerIndex = viewerId ? viewerPhotos.findIndex((p) => p.id === viewerId) : -1
  const changeViewer = (i: number) => {
    const rows = viewerId ? viewerPhotos : shown
    setSnapshot(rows)
    setViewerId(rows[i]?.id ?? '')
  }
  useEffect(()=>{ if (!viewerId) setSnapshot([]) },[viewerId])
  const [exportTarget, setExportTarget] = useState<PhotoSummary | null>(null)

  const listVersion = React.useRef(0)
  const listAbort = React.useRef<AbortController | null>(null)
  const lastLiveRefresh = React.useRef(0)
  const libraryScrollRef = React.useRef(0)
  const moreInFlightRef = React.useRef(false)

  const trackJob = (job: JobState) => {
    jobStartedIdRef.current = job.id
    setJobStartedAt(Date.now())
    setNowTick(Date.now())
    setActiveJob({ ...job, status: 'queued' })
  }

  useEffect(() => {
    if (!activeJob || !jobBusy) {
      if (!jobBusy) jobStartedIdRef.current = ''
      return
    }
    if (jobStartedIdRef.current !== activeJob.id) {
      jobStartedIdRef.current = activeJob.id
      setJobStartedAt(Date.now())
      setNowTick(Date.now())
    }
    const timer = window.setInterval(() => setNowTick(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [activeJob?.id, jobBusy])

  const showToast = useCallback((msg: string, action?: { label: string; onClick: () => void | Promise<void> }) => {
    setToast(msg)
    setToastAction(action ?? null)
    window.setTimeout(() => {
      setToast((cur) => {
        if (cur === msg) {
          setToastAction(null)
          return ''
        }
        return cur
      })
    }, action ? 8000 : 5000)
  }, [])

  const infoSeq = React.useRef(0)
  const loadSystem = useCallback(async () => {
    const seq = ++infoSeq.current
    const info = await api.getSystemInfo()
    if (seq !== infoSeq.current) return
    setSysInfo(info)
    setStatus(prev => prev && { ...prev, pending_ops: info.library_stats.pending_ops_count })
    setAllowEmptySave(Boolean(info.library_stats.empty_removal))
    const dirs = await api.listFolders()
    if (seq === infoSeq.current) {
      setFolders(dirs)
      setActiveFolder((path) => (path && !dirs.some((d) => d.path === path) ? '' : path))
    }
  }, [])

  const [learningStatus, setLearningStatus] = useState<SystemInfo['library_stats']['learning_status']>()
  const [personFilter, setPersonFilter] = useState('')
  const [debouncedPersonFilter, setDebouncedPersonFilter] = useState('')
  useEffect(() => {
    const trimmed = personFilter.trim().toLowerCase()
    if (!trimmed) {
      setDebouncedPersonFilter('')
      return
    }
    const timer = window.setTimeout(() => setDebouncedPersonFilter(trimmed), 150)
    return () => window.clearTimeout(timer)
  }, [personFilter])
  const filteredSidebarPersons = useMemo(
    () => (persons.length <= 8 || !debouncedPersonFilter
      ? persons
      : persons.filter(p => (p.name + ' ' + p.role_tag).toLowerCase().includes(debouncedPersonFilter))),
    [persons, debouncedPersonFilter],
  )
  const toolbarSearchHints = useMemo(() => {
    const seen = new Set<string>()
    const hints: string[] = []
    for (const p of persons) {
      if (hints.length >= 200) break
      if (p.name && !seen.has(p.name)) { seen.add(p.name); hints.push(p.name) }
    }
    for (const f of folders) {
      if (hints.length >= 260) break
      const seg = f.path.split('/').pop() || f.path
      if (seg && !seen.has(seg)) { seen.add(seg); hints.push(seg) }
    }
    return hints
  }, [persons, folders])
  const peopleSeq = React.useRef(0)
  const loadPeople = useCallback(async () => {
    const seq = ++peopleSeq.current
    const res = await api.listPeople()
    if (seq !== peopleSeq.current) return
    setLearningStatus(res.learning_status)
    setPersons(res.persons)
    setPeopleStats(res.stats)
    const ids = new Set(res.persons.map((p) => p.id))
    setSelectedPersonIds((prev) => (prev.every((id) => ids.has(id)) ? prev : prev.filter((id) => ids.has(id))))
    setPeopleActivePersonId((prev) => (prev && !ids.has(prev) ? '' : prev))
  }, [])

  const lastFetchedSig = React.useRef('')
  const viewRef = React.useRef(view)
  viewRef.current = view
  const onPeopleUpdated = useCallback(async () => {
    if (viewRef.current === 'people') lastFetchedSig.current = ''
    await Promise.all([loadPeople(), loadSystem()])
  }, [loadPeople, loadSystem])
  const [revision, refreshView] = React.useReducer((n: number) => n + 1, 0)
  const nextCursor = React.useRef<string | null>(null)
  const hasMore = React.useRef(false)
  const loadedLimit = React.useRef(120)
  const filterSig = JSON.stringify([activeFolder, selectedPersonIds, searchQuery, sortOrder, dateFrom, dateTo, onlyRaw, personMode])
  const fetchSig = filterSig + '|' + revision

  React.useLayoutEffect(() => {
    listVersion.current++
    listAbort.current?.abort()
    loadedLimit.current = 120
    libraryScrollRef.current = 0
    lastFetchedSig.current = ''
    setViewerId('')
    setPhotos([])
    setTotal(0)
    setCheckedPhotoIds([])
  }, [filterSig])

  const loadPhotos = useCallback(async (offset = 0, sig = '') => {
    if (offset && !hasMore.current) return
    const version = ++listVersion.current
    if (!offset) {
      nextCursor.current = null
      hasMore.current = false
      listAbort.current?.abort()
      listAbort.current = new AbortController()
    }
    const signal = listAbort.current?.signal
    try {
      const fetchPage = (offset: number, limit: number, cursor?: string | null) => api.listPhotos(
        {
          folder: activeFolder,
          personIds: selectedPersonIds,
          q: searchQuery,
          sort: sortOrder, dateFrom, dateTo, onlyRaw, personMode, limit,
          offset: cursor ? undefined : offset,
          cursor: cursor ?? undefined, include_total: !offset,
        },
        signal,
      )
      const count = offset ? 120 : Math.min(loadedLimit.current, 600)
      const p = await fetchPage(offset, Math.min(count, 5000), nextCursor.current)
      while (!offset && count > 5000 && version === listVersion.current && p.items.length < Math.min(count, p.total ?? count) && p.has_more !== false) {
        const next = await fetchPage(p.items.length, Math.min(5000, count - p.items.length), p.next_cursor)
        p.next_cursor = next.next_cursor
        p.has_more = next.has_more
        if (!next.items.length) break
        p.items.push(...next.items)
      }
      if (version !== listVersion.current) return
      nextCursor.current = p.next_cursor ?? null
      hasMore.current = p.has_more ?? (offset + p.items.length < (p.total ?? Infinity))
      if (p.total != null) setTotal(p.total)
      loadedLimit.current = Math.min(600, Math.max(120, offset + p.items.length))
      if (!offset && sig) lastFetchedSig.current = sig
      setPhotos((prev) => {
        if (!offset) return p.items
        const seen = new Set(prev.map((item) => item.id))
        const added = p.items.filter((item) => !seen.has(item.id))
        return added.length ? [...prev, ...added] : prev
      })
    } catch (err: any) {
      if (err?.name === 'AbortError') return
      throw err
    }
  }, [activeFolder, selectedPersonIds, searchQuery, sortOrder, dateFrom, dateTo, onlyRaw, personMode])

  useEffect(() => {
    Promise.all([loadSystem(), loadPeople()]).catch((e) => showToast(e.message))
  }, [loadSystem, loadPeople, showToast])

  useEffect(() => {
    if (!role || view !== 'library') return
    if (lastFetchedSig.current === fetchSig) return
    loadPhotos(0, fetchSig).catch((e) => showToast(e.message))
    return () => {
      listVersion.current++
      listAbort.current?.abort()
    }
  }, [loadPhotos, role, view, fetchSig, showToast])

  const startScan = async (path = '', add = false) => {
    const job = await api.scanFolder(path, add)
    trackJob(job)
    if (add) {
      setFolderQuery('')
      setActiveFolder('')
      visual.exit()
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
      visual.exit()
      setSelectedPersonIds([])
      refreshView()
      await Promise.all([loadSystem(), loadPeople()])
      showToast(`已移出 ${result.removed_photos} 张照片的索引。原片已保留，双向同步后其他工作站可见`)
    } catch (e: any) {
      showToast(e.message)
    } finally {
      setDeleting(false)
      setRemoveFolder('')
    }
  }

  const [progress, setProgress] = useState<Awaited<ReturnType<typeof api.syncProgress>> | null>(null)
  useEffect(() => {
    if (!transfer) return
    let stopped = false
    let pending = false
    let failures = 0
    const timer = window.setInterval(async () => {
      if (pending) return
      pending = true
      try {
        const state = syncMode === 'v3' ? await api.syncProgress() : await api.getCatalogProgress()
        failures = 0
        if (!stopped) setProgress(state.active ? state : null)
      } catch {
        if (!stopped && ++failures === 3) showToast('无法获取传输进度，请检查本机服务连接')
      } finally {
        pending = false
      }
    }, 400)
    return () => {
      stopped = true
      window.clearInterval(timer)
      setProgress(null)
    }
  }, [transfer, syncMode, showToast])

  const transferStatus = transfer && progress && (
    <div className="flex items-center gap-2 text-blue-700">
      <span>{progress.message}</span>
      <progress aria-label="索引传输进度" max={progress.total || 1} value={progress.total ? progress.current : undefined} />
      {progress.total > 0 && <span>{progress.current}/{progress.total}</span>}
      {progress.bytes_done > 0 && (
        <span className="text-xs text-gray-500">
          {(progress.bytes_done / 1048576).toFixed(1)} MB
          {progress.speed_bps ? ` (${(progress.speed_bps / 1048576).toFixed(1)} MB/s)` : ''}
        </span>
      )}
      <button type="button" disabled={progress.cancelled || progress.phase === 'commit' || progress.cancellable === false}
        onClick={() => void (syncMode === 'v3' ? api.cancelSync() : api.cancelCatalogTransfer()).catch(e => showToast(e.message))}>
        {syncMode === 'v3' ? '取消同步' : '取消传输'}
      </button>
    </div>
  )

  const transferIndex = async (confirmed = false, pulling = reader) => {
    if (pulling && publisher && (sysInfo?.library_stats.photo_count || sysInfo?.library_stats.pending_ops_count)
      && !window.confirm('同步索引会用 NAS 版本替换本机图库，未保存的修改会丢失。继续同步？')) return
    setSyncMode('v2')
    setTransfer(true)
    setActiveJob(null)
    try {
      if (!pulling && !confirmed) {
        setEstimate(await api.previewCatalog())
        return
      }
      const result = pulling ? await api.transferCatalog('sync') : await api.publishCatalog(estimate?.plan_id)
      if (!pulling) await loadSystem()
      if (pulling) {
        if (result.unchanged) {
          showToast(`索引已是最新 · ${result.photos} 张 · ${result.persons} 人`)
          return
        }
        refreshView()
        visual.exit()
        await Promise.all([loadSystem(), loadPeople()])
      }
      showToast(`已${pulling ? '同步' : '保存'}索引 · ${result.photos} 张 · ${result.persons} 人 · ${result.published_at.replace('T', ' ')}`)
    } catch (e: any) {
      showToast(e.message)
    } finally {
      if (confirmed) setEstimate(null)
      setTransfer(false)
    }
  }

  // Reconnect after refresh without overriding a job started in this tab.
  useEffect(() => {
    if (!role) return
    let closed = false
    api.listJobs().then((jobs) => {
      const running = jobs.find((job) => ['import', 'analyze', 'export'].includes(job.kind) && ['queued', 'running'].includes(job.status))
      if (running && !closed) setActiveJob((prev) => prev ?? running)
    }).catch(() => {})
    return () => { closed = true }
  }, [role, reader])

  // Poll active background job
  useEffect(() => {
    if (!activeJob || !jobBusy) return
    let pending = false
    let stopped = false
    let failures = 0
    let refreshEmpty = sysInfo?.library_stats.photo_count === 0
    lastLiveRefresh.current = Date.now()
    const timer = window.setInterval(async () => {
      if (pending) return
      pending = true
      try {
        const latest = await api.getJob(activeJob.id)
        if (stopped) return
        failures = 0
        setActiveJob(latest)
        if (
          publisher
          && ['import', 'analyze'].includes(latest.kind)
          && latest.status === 'running'
          && ((latest.result?.indexed ?? 0) > 0 || (latest.result?.analyzed ?? 0) > 0 || latest.result?.phase === 'analyzing')
        ) {
          const now = Date.now()
          if (refreshEmpty || (latest.result?.phase === 'indexing' && now - lastLiveRefresh.current >= 30000)) {
            refreshEmpty = false
            lastLiveRefresh.current = now
            refreshView()
            void Promise.all([loadSystem(), loadPeople()])
              .catch((e) => showToast(e.message))
          }
        }
        if (latest.status === 'cancelled' && publisher && ['import', 'analyze'].includes(latest.kind)) {
          refreshView()
          await Promise.all([loadPeople(), loadSystem()])
          showToast('已暂停后台任务，已导入的照片可直接浏览，稍后可继续识别剩余人脸')
          setActiveJob(null)
        } else if (latest.status === 'done') {
          if (latest.kind !== 'export') {
            refreshView()
            await Promise.all([loadPeople(), loadSystem()])
          }
          const errList: string[] = latest.result?.all_errors?.length ? latest.result.all_errors : (latest.result?.errors ?? [])
          const errCount = errList.length || (latest.result?.failed ?? 0)
          if (['import', 'analyze'].includes(latest.kind) && errCount > 0) {
            showToast(
              `任务完成，但有 ${errCount} 项异常：${errList[0] || '请检查问题原片'}`,
              { label: '查看问题原片', onClick: () => setShowIssues(true) },
            )
          } else if (latest.kind === 'export' && (latest.result?.failed ?? 0) > 0 && errList.length > 0) {
            showToast(
              `已导出 ${latest.result.exported ?? 0} 个文件，${latest.result.failed} 项失败`,
              { label: '查看失败详情', onClick: () => setExportErrors(errList) },
            )
          } else {
            showToast(
              latest.result?.errors?.[0]
                || (latest.kind === 'import' && publisher
                  ? (latest.total ? '导入与后台人脸识别完成，可到「人物」打标签或「双向同步 NAS」' : '未找到照片，请检查原片路径')
                  : latest.message || '后台任务已完成'),
            )
          }
          if (['import', 'analyze'].includes(latest.kind)) setActiveJob(null)
        } else if (latest.status === 'failed') {
          if (publisher) {
            refreshView()
            await Promise.all([loadSystem(), loadPeople()])
          }
          showToast(`任务失败：${latest.error || latest.message}`)
        }
      } catch {
        if (!stopped && ++failures === 3) showToast('后台任务连接中断，正在重试，请检查本机服务')
      } finally {
        pending = false
      }
    }, 600)
    return () => {
      stopped = true
      window.clearInterval(timer)
    }
  }, [activeJob?.id, jobBusy, loadPeople, loadSystem, showToast, publisher])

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

  const selectFolder = (path: string) => {
    visual.exit()
    setActiveFolder(path)
    setView('library')
  }

  const [dismissed, dismiss] = useState('')
  const [conflicts, setConflicts] = useState(false)
  const idle = publisher && !jobBusy && !transfer && !deleting && !conflicts
  const checkOnStart = sysInfo?.settings.check_updates_on_start
  useEffect(() => {
    if (!idle) return
    let closed = false
    let checking = false
    const check = async () => {
      if (checking) return
      checking = true
      try {
        const next = await api.syncCheck()
        if (!closed) setStatus(next)
      } catch { /* Retry on the next idle check. */ }
      finally { checking = false }
    }
    if (checkOnStart !== false) void check()
    const timer = window.setInterval(check, 60000)
    return () => { closed = true; clearInterval(timer) }
  }, [idle, checkOnStart, sysInfo?.settings.index_share])
  const notice = status && (status.open_conflicts || (status.protocol === 3 && status.has_update))
    ? [status.remote_revision, status.remote_published_at, status.open_conflicts].join('/') : ''
  const pending = status?.pending_ops ?? sysInfo?.library_stats.pending_ops_count ?? 0
  const syncNow = async () => {
    setConflicts(false)
    setSyncMode('v3')
    setTransfer(true)
    try {
      const result = await api.syncRun()
      setStatus(undefined)
      if (result.status === 'conflicts') setConflicts(true)
      refreshView()
      visual.exit()
      await Promise.all([loadSystem(), loadPeople()])
      const prefix = result.bootstrapped_remote ? '已发布初始快照 · ' : result.bootstrapped_local ? '已拉取快照 · ' : ''
      showToast(result.message || (result.unchanged ? '已是最新版本' :
        prefix + '拉取 ' + result.pulled_ops + ' 项 · 推送 ' + result.pushed_ops + ' 项 · 自动合并 ' + result.auto_merged + ' 项'))
    } catch (e: any) { showToast(e.message) }
    finally { setTransfer(false) }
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
          <button aria-current={view === 'library' ? 'page' : undefined} onClick={() => { visual.exit(); setView('library') }}>
            <Images />NAS 图库
          </button>
          <button aria-current={view === 'people' ? 'page' : undefined} onClick={() => { visual.exit(); setView('people') }}>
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
              {(folders.length > 0 || folderQuery) && (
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
                <button aria-pressed={!(visual.result?.folder ?? activeFolder) && view === 'library'} onClick={() => selectFolder('')}>
                  <Images /><span>全部文件夹</span><small>{sysInfo?.library_stats.photo_count ?? 0}</small>
                </button>
                <FolderTree
                  key={sysInfo?.library_stats.library_dir}
                  folders={folders}
                  query={folderQuery}
                  active={view === 'library' ? visual.result?.folder ?? activeFolder : ''}
                  busy={jobBusy || deleting || transfer}
                  publisher={publisher}
                  select={selectFolder}
                  scan={path => startScan(path).catch(e => showToast(e.message))}
                  remove={setRemoveFolder}
                />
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
          {view !== 'people' && (
            <section className="rail-group rail-people">
              <h2>
                按人物查找
                {selectedPersonIds.length
                  ? <button onClick={() => { visual.exit(); setSelectedPersonIds([]) }}>清除</button>
                  : <span>可多选</span>}
              </h2>
              {persons.length > 8 && <input className="person-search" type="search" placeholder="筛选人物" aria-label="筛选人物"
                value={personFilter} onChange={e => setPersonFilter(e.target.value)} />}
              <div className="rail-list">
                {filteredSidebarPersons.map((p) => (
                  <button
                    key={p.id}
                    title={p.name + (p.role_tag ? ' · ' + p.role_tag : '')}
                    aria-pressed={!visual.result && selectedPersonIds.includes(p.id)}
                    onClick={() => {
                      visual.exit()
                      setSelectedPersonIds(prev => prev.includes(p.id) ? prev.filter(id => id !== p.id) : [...prev, p.id])
                    }}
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
          <span>{reader ? 'NAS 工作站（只读）' : 'NAS 工作站'}</span>
          <small>{sysInfo?.library_stats.photo_count ?? 0} 张</small>
        </div>
      </aside>

      <div className="workspace">
        <header className="studio-toolbar">
          <form
            onSubmit={(e) => {
              e.preventDefault()
              visual.exit()
              setSearchQuery(searchInput.trim())
              setView('library')
            }}
            role="search"
            className="studio-search"
          >
            <button type="submit" className="search-icon-btn" title="回车搜索" aria-label="执行搜索">
              <Search size={17} />
            </button>
            <input
              list="toolbar-search-hints"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="搜索人物、活动、日期或标签"
              title="可用「姓名 + 姓名」查找合照"
              aria-label="搜索图库"
            />
            <datalist id="toolbar-search-hints">
              {toolbarSearchHints.map((hint) => <option key={hint} value={hint} />)}
            </datalist>
            {(searchInput || searchQuery) ? (
              <>
                <button
                  type="button"
                  onClick={() => {
                    visual.exit()
                    setSearchInput('')
                    setSearchQuery('')
                  }}
                  aria-label="清空搜索"
                >
                  <X size={13} />
                </button>
                {searchInput.trim() && (
                  <button type="submit" className="search-submit" title="回车搜索">搜索</button>
                )}
              </>
            ) : (
              <span className="search-hint" aria-hidden>回车搜索</span>
            )}
          </form>

          <button className="control visual-entry" disabled={!role || setup} onClick={visual.choose}>
            <ScanSearch size={17} />以图搜图
          </button>
          <div className="toolbar-actions">
            {!!sysInfo?.library_stats.open_issues_count &&
              <button className="control text-amber-800" onClick={()=>setShowIssues(true)}>问题原片 {sysInfo.library_stats.open_issues_count}</button>}
            <button disabled={transfer || jobBusy || deleting || !sysInfo}
              onClick={() => void (reader ? transferIndex() : syncNow())} className="control primary">
              <RefreshCw size={15} className={transfer ? 'animate-spin' : ''} />
              {transfer ? '传输中…' : reader ? '同步索引' : '双向同步 NAS'}
              {publisher && pending > 0 && <span title="待同步操作" className="rounded-full bg-blue-100 text-blue-800 px-2 text-xs">{pending}</span>}
            </button>
            <button
              disabled={visual.result?.total === 0}
              title={view === 'people' && peopleActivePersonId
                ? `导出「${persons.find(p => p.id === peopleActivePersonId)?.name ?? ''}」的原片`
                : undefined}
              onClick={() => {
                setExportTarget(null)
                if (view === 'library' && !visual.result && checkedPhotoIds.length > 0) {
                  setPhotoIds(checkedPhotoIds)
                }
                setShowExport(true)
              }}
              className={reader ? 'control secondary' : 'control primary'}
            >
              <Share size={16} /> {view === 'library' && !visual.result && checkedPhotoIds.length > 0 ? `导出已选 (${checkedPhotoIds.length})` : '导出原片'}
            </button>
            {window.desktopApi?.isDesktop && (
              <button
                type="button"
                onClick={() => window.desktopApi?.minimizeToTray?.()}
                title="最小化到托盘"
                className="icon-control"
                aria-label="最小化到托盘"
              >
                <Minimize2 size={17} />
              </button>
            )}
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
        {idle && status && notice && notice !== dismissed && (
          <div role="status" className="flex items-center gap-4 bg-blue-50 text-blue-900 px-5 py-2 text-sm">
            {status.open_conflicts ? '有 ' + status.open_conflicts + ' 项修改需要确认' : 'NAS 索引已更新至 R' + status.remote_revision}
            <button className="underline" onClick={() => status.open_conflicts ? setConflicts(true) : void syncNow()}>
              {status.open_conflicts ? '查看冲突' : '立即双向同步'}
            </button>
            <button className="ml-auto" aria-label="关闭同步提醒" onClick={() => dismiss(notice)}>×</button>
          </div>
        )}

        {view === 'library' && setup && sysInfo && (
          <NasSetup
            settings={sysInfo.settings}
            busy={jobBusy}
            onSaved={async () => { await Promise.all([loadSystem(), loadPeople()]); refreshView() }}
            onJobStarted={trackJob}
            onSyncExisting={async () => { await syncNow() }}
          />
        )}
        {view === 'library' && !setup && (
          <LibraryView
            selectionKey={JSON.stringify([activeFolder,selectedPersonIds,searchQuery,dateFrom,dateTo,onlyRaw,personMode,sortOrder,visual.result?.items.map(p=>p.id)])}
            canClear={allowPaste && !visual.open}
            selectedIds={checkedPhotoIds}
            onSelectionChange={setCheckedPhotoIds}
            onExportIds={ids=>{setPhotoIds(ids);setShowExport(true)}}
            scrollTopRef={libraryScrollRef}
            filters={{sortOrder,setSortOrder,dateFrom,setDateFrom,dateTo,setDateTo,onlyRaw,setOnlyRaw,personMode,setPersonMode}}
            publisher={publisher}
            reader={reader}
            total={visual.result?.total ?? total}
            loadingMore={loadingMore}
            onMore={async () => {
              if (moreInFlightRef.current) return
              moreInFlightRef.current = true
              setLoadingMore(true)
              try { await loadPhotos(photos.length) }
              catch (e: any) { showToast(e.message) }
              finally {
                moreInFlightRef.current = false
                setLoadingMore(false)
              }
            }}
            photos={shown}
            hasPhotos={Boolean(sysInfo?.library_stats.photo_count)}
            banner={visual.result && <VisualBanner search={visual} folder={activeFolder} />}
            activeFolder={activeFolder}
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
            onPreviewPhotoId={id=>api.getPhoto(id).then(p=>{setSnapshot([p]);setViewerId(p.id)}).catch(e=>showToast(e.message))}
            learningStatus={learningStatus}
            onLearningStatusChange={setLearningStatus}
            onActivePersonChange={setPeopleActivePersonId}
            onPeopleUpdated={onPeopleUpdated}
            reader={reader || jobWriting}
            persons={persons}
            stats={peopleStats}
            onRefresh={async () => { await Promise.all([loadPeople(), loadSystem()]); refreshView() }}
            onViewPersonPhotos={(pid) => {
              setActiveFolder('')
              visual.exit()
              setSearchInput('')
              setSearchQuery('')
              setSelectedPersonIds([pid])
              refreshView()
              setView('library')
            }}
            onRevealPhoto={(photoId, fileName) => void handleRevealPhoto(photoId, fileName)}
            onToast={showToast}
          />
        )}

        {viewerIndex >= 0 && (
          <NasPhotoViewer
            readOnly={jobWriting}
            photos={viewerPhotos}
            index={viewerIndex}
            total={view === 'library' && !visual.result ? total : viewerPhotos.length}
            hasMore={view === 'library' && !visual.result && photos.length < total}
            onLoadMore={async () => { await loadPhotos(photos.length) }}
            publisher={publisher}
            persons={persons}
            suspended={showExport || showSettings}
            isSelected={checkedPhotoIds.includes(viewerPhotos[viewerIndex]?.id ?? '')}
            onToggleSelect={view === 'library' ? (pid) => {
              setCheckedPhotoIds((prev) => prev.includes(pid) ? prev.filter((id) => id !== pid) : [...prev, pid])
            } : undefined}
            onChangeIndex={changeViewer}
            onClose={() => setViewerId('')}
            onReveal={(photo) => void handleRevealPhoto(photo.id, photo.file_name)}
            onExport={(photo) => { setExportTarget(photo); setShowExport(true) }}
            onPhotoUpdated={(updated) => {
              setSnapshot(rows=>rows.map(p=>p.id===updated.id?updated:p))
              visual.update(updated)
              setPhotos((prev) => prev.map((p) => (p.id === updated.id ? updated : p)))
            }}
            onRefreshPeople={onPeopleUpdated}
            onToast={showToast}
          />
        )}

        <footer className="status-bar" role="status">
          <div className="flex items-center gap-3 min-w-0">
            {transferStatus || (activeJob && ['queued', 'running'].includes(activeJob.status) ? (() => {
              const elapsedSec = jobStartedAt ? Math.max(0, Math.floor((nowTick - jobStartedAt) / 1000)) : 0
              const etaSec = activeJob.current > 0 && activeJob.total > activeJob.current && elapsedSec >= 2
                ? Math.max(1, Math.round((elapsedSec / activeJob.current) * (activeJob.total - activeJob.current)))
                : null
              return (
                <div className="flex min-w-0 items-center gap-2 text-blue-700">
                  <Loader2 size={12} className="animate-spin shrink-0" />
                  <span className="truncate">{toast?.includes('连接中断') ? toast : activeJob.message}</span>
                  <div
                    role="progressbar"
                    aria-label="后台任务进度"
                    aria-valuenow={Math.round(activeJob.progress * 100)}
                    className="w-40 shrink-0 h-1.5 bg-gray-200 rounded-full overflow-hidden"
                  >
                    <div className="h-full bg-blue-600 transition-all" style={{ width: `${Math.round(activeJob.progress * 100)}%` }} />
                  </div>
                  {activeJob.total > 0 && (
                    <span className="shrink-0 text-gray-500">{activeJob.current}/{activeJob.total}</span>
                  )}
                  {elapsedSec > 0 && (
                    <span className="shrink-0 text-gray-500">
                      已用 {fmtDuration(elapsedSec)}{etaSec != null ? ` · 约剩 ${fmtDuration(etaSec)}` : ''}
                    </span>
                  )}
                  <button
                    onClick={() => api.cancelJob(activeJob.id).catch((e) => showToast(e.message))}
                    className="shrink-0 text-red-700 hover:underline"
                  >
                    取消
                  </button>
                </div>
              )
            })() : toast ? (
              <div className="flex items-center gap-2 min-w-0">
                <span className="text-blue-700 truncate" title={toast}>{toast}</span>
                {toastAction && (
                  <button
                    type="button"
                    className="shrink-0 underline font-medium text-blue-800"
                    onClick={() => {
                      const fn = toastAction.onClick
                      setToastAction(null)
                      void fn()
                    }}
                  >
                    {toastAction.label}
                  </button>
                )}
              </div>
            ) : activeJob?.status === 'done' && activeJob.result?.output_dir ? (
              <div className="flex items-center gap-2 text-blue-700">
                <CheckCircle2 size={12} />
                <span>已导出 {activeJob.result.exported} 个原片文件</span>
                {activeJob.result.failed > 0 && !!activeJob.result.failed_photo_ids?.length && (
                  <button className="underline text-amber-800" onClick={() => { setPhotoIds(activeJob.result.failed_photo_ids); setShowExport(true) }}>
                    重试失败 ({activeJob.result.failed})
                  </button>
                )}
                {activeJob.result.failed > 0 && ((activeJob.result.all_errors?.length ?? 0) > 0 || (activeJob.result.errors?.length ?? 0) > 0) && (
                  <button
                    type="button"
                    className="underline text-red-700"
                    onClick={() => setExportErrors(activeJob.result.all_errors?.length ? activeJob.result.all_errors : activeJob.result.errors)}
                  >
                    查看失败详情
                  </button>
                )}
                <button
                  onClick={() => api.openFolder(activeJob.result.output_dir)}
                  className="underline flex items-center gap-1 text-blue-700"
                >
                  <FolderOpen size={11} /> 打开导出目录
                </button>
              </div>
            ) : (
              <span className="truncate">
                {reader ? '可离线查找，预览和导出需连接 NAS' : '修改人物分类后请双向同步 NAS'}
              </span>
            ))}
          </div>

          {sysInfo && (
            <span className="shrink-0">
              {sysInfo.library_stats.photo_count} 张照片　{sysInfo.library_stats.person_count} 位人物
            </span>
          )}
        </footer>
      </div>

      {visual.open && <ReferenceDialog search={visual} />}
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
          progress={transferStatus}
          busy={transfer}
          onClose={() => setEstimate(null)}
          onConfirm={() => void transferIndex(true)}
        />
      )}
      {showExport && (
        <ExportModal
          photoIds={photoIds}
          {...(view === 'library' ? { dateFrom, dateTo, personMode, onlyRaw } : {})}
          folder={view === 'library' && !visual.result ? activeFolder : ''}
          single={exportTarget}
          resultIds={visual.result?.items.map(p => p.id)}
          query={view === 'library' && !visual.result ? searchQuery : ''}
          selectedPersonIds={
            view === 'library' && !visual.result
              ? selectedPersonIds
              : (view === 'people' && peopleActivePersonId ? [peopleActivePersonId] : [])
          }
          persons={persons}
          libraryTotal={sysInfo?.library_stats.photo_count}
          onClose={() => { setPhotoIds(undefined); setShowExport(false); setExportTarget(null) }}
          onJobStarted={trackJob}
        />
      )}
      {exportErrors && (
        <ExportErrorsModal errors={exportErrors} onClose={() => setExportErrors(null)} />
      )}
      {conflicts && <SyncConflictsModal onClose={() => {
        setConflicts(false)
        setStatus(undefined)
        refreshView()
        void Promise.all([loadSystem(), loadPeople()])
      }} onContinue={syncNow} />}
      {showIssues && sysInfo && <IssuesModal root={sysInfo.settings.photo_root} readonly={reader}
        job={activeJob} track={trackJob} refresh={loadSystem} onClose={()=>setShowIssues(false)}/>}
      {showSettings && sysInfo && (
        <SettingsModal
          onIssues={()=>{setShowSettings(false);setShowIssues(true)}}
          canPublish={idle && (!setup || allowEmptySave)}
          onPublish={() => { setShowSettings(false); void transferIndex(false, false) }}
          sysInfo={sysInfo}
          onClose={() => setShowSettings(false)}
          onSaved={async () => {
            visual.exit()
            refreshView()
            await Promise.all([loadSystem(), loadPeople()])
            showToast('设置已保存')
          }}
        />
      )}
    </div>
  )
}

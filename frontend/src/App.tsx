import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  CheckCircle2,
  ScanSearch,
  FolderOpen,
  Images,
  Loader2,
  Minimize2,
  PanelLeftClose,
  PanelLeftOpen,
  RefreshCw,
  Search,
  Server,
  Settings,
  Share,
  Users,
  X,
} from 'lucide-react'
import { api } from './api'
import { buildFolderTree } from './utils/folderTree'
import { PersonFolders } from './components/PersonFolders'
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
  ToastAction,
} from './types'

const EMPTY_IDS: string[] = []
const RAIL_DEFAULT = 272
const RAIL_MIN = 220
const RAIL_MAX = 560
const RAIL_WIDTH_KEY = 'npc_rail_width'
const RAIL_COLLAPSED_KEY = 'npc_rail_collapsed'

function maxAllowedRailWidth(viewportWidth: number): number {
  return Math.max(RAIL_MIN, Math.min(RAIL_MAX, viewportWidth - 780))
}

function defaultRailWidth(viewportWidth: number): number {
  return viewportWidth <= 1100 ? 220 : viewportWidth <= 1350 ? 240 : RAIL_DEFAULT
}

function clampRailWidth(width: number, viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1440): number {
  const maxW = maxAllowedRailWidth(viewportWidth)
  const safe = Number.isFinite(width) ? Math.round(width) : defaultRailWidth(viewportWidth)
  return Math.max(RAIL_MIN, Math.min(maxW, safe))
}

function readSavedRailWidth(): number | null {
  try {
    const raw = localStorage.getItem(RAIL_WIDTH_KEY)
    if (raw !== null && raw.trim() !== '') {
      const saved = Number(raw)
      if (Number.isFinite(saved) && saved > 0) {
        return Math.max(RAIL_MIN, Math.min(RAIL_MAX, Math.round(saved)))
      }
    }
  } catch { /* ignore */ }
  return null
}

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

const JobStatusBar = React.memo(function JobStatusBar({
  job,
  startedAt,
  connectionWarn,
  onCancel,
}: {
  job: JobState
  startedAt: number
  connectionWarn: string
  onCancel: (jobId: string) => void
}) {
  const [nowTick, setNowTick] = useState(() => Date.now())
  useEffect(() => {
    setNowTick(Date.now())
    const timer = window.setInterval(() => setNowTick(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [job.id])

  const elapsedSec = startedAt ? Math.max(0, Math.floor((nowTick - startedAt) / 1000)) : 0
  const etaSec = job.current > 0 && job.total > job.current && elapsedSec >= 2
    ? Math.max(1, Math.round((elapsedSec / job.current) * (job.total - job.current)))
    : null

  return (
    <div className="flex min-w-0 items-center gap-2 text-blue-700">
      <Loader2 size={12} className="animate-spin shrink-0" />
      <span className="truncate">{connectionWarn || job.message}</span>
      <div
        role="progressbar"
        aria-label="后台任务进度"
        aria-valuenow={Math.round(job.progress * 100)}
        className="w-40 shrink-0 h-1.5 bg-gray-200 rounded-full overflow-hidden"
      >
        <div className="h-full bg-blue-600 transition-all" style={{ width: `${Math.round(job.progress * 100)}%` }} />
      </div>
      {job.total > 0 && (
        <span className="shrink-0 text-gray-500">{job.current}/{job.total}</span>
      )}
      {elapsedSec > 0 && (
        <span className="shrink-0 text-gray-500">
          已用 {fmtDuration(elapsedSec)}{etaSec != null ? ` · 约剩 ${fmtDuration(etaSec)}` : ''}
        </span>
      )}
      <button
        onClick={() => onCancel(job.id)}
        className="shrink-0 text-red-700 hover:underline"
      >
        取消
      </button>
    </div>
  )
})

export default function App() {
  const [sysInfo, setSysInfo] = useState<SystemInfo | null>(null)
  const [view, setView] = useState<'library' | 'people'>('library')
  const [peopleMounted, setPeopleMounted] = useState(false)
  useEffect(() => {
    if (view === 'people') setPeopleMounted(true)
  }, [view])
  useEffect(() => {
    setPeopleMounted(false)
  }, [sysInfo?.library_stats.active_dir])

  const [photos, setPhotos] = useState<PhotoSummary[]>([])
  const [persons, setPersons] = useState<PersonOut[]>([])
  const [peopleStats, setPeopleStats] = useState<PeopleStats>(EMPTY_STATS)

  const [activeFolder, setActiveFolder] = useState('')
  const activeFolderRef = React.useRef(activeFolder)
  activeFolderRef.current = activeFolder
  const [includeSubfolders, setIncludeSubfolders] = useState(false)
  const [folders, setFolders] = useState<Awaited<ReturnType<typeof api.listFolders>>>([])
  const folderTree = useMemo(() => buildFolderTree(folders), [folders])
  const [customRailWidth, setCustomRailWidth] = useState<number | null>(() => readSavedRailWidth())
  const hasCustomRailWidth = customRailWidth !== null
  const [viewportWidth, setViewportWidth] = useState<number>(() => (typeof window !== 'undefined' ? window.innerWidth : 1440))
  const [railCollapsed, setRailCollapsed] = useState<boolean>(() => {
    try { return localStorage.getItem(RAIL_COLLAPSED_KEY) === '1' } catch { return false }
  })
  const [resizingRail, setResizingRail] = useState(false)
  const railDragRef = React.useRef<{
    startX: number
    startW: number
    currentW: number
    moved: boolean
    target: HTMLDivElement | null
    pointerId: number
    onMove: (ev: PointerEvent) => void
    onUp: (ev: PointerEvent) => void
    onCancel: (ev: PointerEvent) => void
  } | null>(null)
  const clampedRailWidth = clampRailWidth(
    hasCustomRailWidth ? customRailWidth : defaultRailWidth(viewportWidth),
    viewportWidth,
  )

  useEffect(() => {
    const onResize = () => setViewportWidth(window.innerWidth)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const cleanupRailDrag = useCallback(() => {
    const drag = railDragRef.current
    if (!drag) return
    railDragRef.current = null
    window.removeEventListener('pointermove', drag.onMove)
    window.removeEventListener('pointerup', drag.onUp)
    window.removeEventListener('pointercancel', drag.onCancel)
    try {
      if (drag.target?.hasPointerCapture(drag.pointerId)) {
        drag.target.releasePointerCapture(drag.pointerId)
      }
    } catch { /* ignore */ }
    document.body.style.userSelect = ''
    document.body.style.cursor = ''
    setResizingRail(false)
  }, [])

  useEffect(() => cleanupRailDrag, [cleanupRailDrag])

  const handleRailPointerDown = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    e.preventDefault()
    cleanupRailDrag()
    const target = e.currentTarget
    const pointerId = e.pointerId
    try { target.setPointerCapture(pointerId) } catch { /* ignore */ }
    const startW = clampRailWidth(customRailWidth ?? defaultRailWidth(window.innerWidth), window.innerWidth)
    const onMove = (ev: PointerEvent) => {
      const drag = railDragRef.current
      if (!drag) return
      if (Math.abs(ev.clientX - drag.startX) < 1 && !drag.moved) return
      drag.moved = true
      const nextW = clampRailWidth(drag.startW + (ev.clientX - drag.startX), window.innerWidth)
      drag.currentW = nextW
      setCustomRailWidth(nextW)
    }
    const onUp = () => {
      const drag = railDragRef.current
      if (!drag) return
      const finalW = drag.currentW
      const didMove = drag.moved
      cleanupRailDrag()
      if (didMove) {
        try { localStorage.setItem(RAIL_WIDTH_KEY, String(finalW)) } catch { /* ignore */ }
      }
    }
    const onCancel = () => {
      cleanupRailDrag()
    }
    railDragRef.current = { startX: e.clientX, startW, currentW: startW, moved: false, target, pointerId, onMove, onUp, onCancel }
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'col-resize'
    setResizingRail(true)
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onCancel)
  }, [customRailWidth, cleanupRailDrag])

  const resetRailWidth = useCallback(() => {
    cleanupRailDrag()
    setCustomRailWidth(null)
    try { localStorage.removeItem(RAIL_WIDTH_KEY) } catch { /* ignore */ }
  }, [cleanupRailDrag])

  const handleRailKeyDown = useCallback((e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      e.preventDefault()
      const delta = e.key === 'ArrowRight' ? 16 : -16
      setCustomRailWidth((prev) => {
        const base = clampRailWidth(prev ?? defaultRailWidth(window.innerWidth), window.innerWidth)
        const next = clampRailWidth(base + delta, window.innerWidth)
        try { localStorage.setItem(RAIL_WIDTH_KEY, String(next)) } catch { /* ignore */ }
        return next
      })
    } else if (e.key === 'Home') {
      e.preventDefault()
      resetRailWidth()
    }
  }, [resetRailWidth])

  const toggleRailCollapsed = useCallback((next: boolean) => {
    cleanupRailDrag()
    setRailCollapsed(next)
    try { localStorage.setItem(RAIL_COLLAPSED_KEY, next ? '1' : '0') } catch { /* ignore */ }
  }, [cleanupRailDrag])
  const [addFolder, setAddFolder] = useState(false)
  const [removeFolder, setRemoveFolder] = useState('')
  const [selectedPersonIds, setSelectedPersonIds] = useState<string[]>([])
  const [selectedRoleTag, setSelectedRoleTag] = useState('')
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
  const [toastAction, setToastAction] = useState<ToastAction | null>(null)
  const [toastActionBusy, setToastActionBusy] = useState(false)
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
  const [exportPersonOverride, setExportPersonOverride] = useState('')
  const [exportFolderOverride, setExportFolderOverride] = useState('')
  const jobBusy = activeJob?.status === 'running' || activeJob?.status === 'queued'
  const jobWriting = jobBusy && !['export', 'audit_issues'].includes(activeJob?.kind ?? '')
  const blockReview = reader || transfer || (jobBusy && !['export', 'audit_issues', 'import', 'analyze'].includes(activeJob?.kind ?? ''))
  const blockStructural = blockReview || jobWriting
  const [jobStartedAt, setJobStartedAt] = useState(0)
  const jobStartedIdRef = React.useRef('')
  const sources = sysInfo?.settings.nas_source_folders ?? []
  const excluded = sysInfo?.library_stats.excluded_folders ?? []
  const [folderQuery, setFolderQuery] = useState('')
  const setup = publisher && !sources.length && !excluded.length && sysInfo?.library_stats.photo_count === 0
  const [allowEmptySave, setAllowEmptySave] = useState(false)
  const [total, setTotal] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [loadingPhotos, setLoadingPhotos] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [viewerId, setViewerId] = useState('')
  const allowPaste = view === 'library' && !viewerId && !showExport && !showSettings && !addFolder
    && !estimate && !removeFolder && !setup
  const showResults = useCallback(() => {
    setView('library')
    setViewerId('')
  }, [])
  const visual = useVisualSearch(allowPaste, showResults)
  const visualResultRef = React.useRef(visual.result)
  visualResultRef.current = visual.result
  const visualExit = visual.exit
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

  const trackJob = useCallback((job: JobState) => {
    jobStartedIdRef.current = job.id
    setJobStartedAt(Date.now())
    setActiveJob({ ...job, status: 'queued' })
  }, [])

  useEffect(() => {
    if (!activeJob || !jobBusy) {
      if (!jobBusy) jobStartedIdRef.current = ''
      return
    }
    if (jobStartedIdRef.current !== activeJob.id) {
      jobStartedIdRef.current = activeJob.id
      setJobStartedAt(Date.now())
    }
  }, [activeJob?.id, jobBusy])

  const toastTimer = React.useRef<number>()
  const toastSeqRef = React.useRef(0)
  const toastActionBusyRef = React.useRef(false)
  const clearToast = useCallback(() => {
    toastSeqRef.current++
    window.clearTimeout(toastTimer.current)
    setToast('')
    setToastAction(null)
  }, [])
  useEffect(() => {
    clearToast()
    return () => window.clearTimeout(toastTimer.current)
  }, [sysInfo?.library_stats.active_dir, clearToast])
  const showToast = useCallback((msg: string, action?: ToastAction) => {
    toastSeqRef.current++
    window.clearTimeout(toastTimer.current)
    setToast(msg)
    setToastAction(action ?? null)
    toastTimer.current = window.setTimeout(clearToast, action?.undo ? 300000 : action ? 8000 : 5000)
  }, [clearToast])

  const handleCancelJob = useCallback((jobId: string) => {
    void api.cancelJob(jobId).catch((e) => showToast(e.message))
  }, [showToast])

  const infoSeq = React.useRef(0)
  const foldersSeq = React.useRef(0)
  const loadFolders = useCallback(async () => {
    const seq = ++foldersSeq.current
    const dirs = await api.listFolders()
    if (seq !== foldersSeq.current) return
    setFolders(dirs)
    setActiveFolder((path) => {
      if (!path) return path
      const lower = path.toLowerCase()
      const matched = dirs.find((d) => d.path.toLowerCase() === lower)
      return matched ? matched.path : ''
    })
  }, [])
  const loadSystem = useCallback(async (includeFolders = false) => {
    const seq = ++infoSeq.current
    const info = await api.getSystemInfo()
    if (seq !== infoSeq.current) return
    setSysInfo(info)
    setStatus(prev => prev && { ...prev, pending_ops: info.library_stats.pending_ops_count })
    setAllowEmptySave(Boolean(info.library_stats.empty_removal))
    if (includeFolders) await loadFolders()
  }, [loadFolders])

  const [learningStatus, setLearningStatus] = useState<SystemInfo['library_stats']['learning_status']>()
  const toolbarSearchHints = useMemo(() => {
    const seen = new Set<string>()
    const hints: string[] = []
    for (const p of persons) {
      if (hints.length >= 1000) break
      if (p.name && !seen.has(p.name)) { seen.add(p.name); hints.push(p.name) }
    }
    for (const f of folders) {
      if (hints.length >= 1200) break
      const seg = f.path.split('/').pop() || f.path
      if (seg && !seen.has(seg)) { seen.add(seg); hints.push(seg) }
    }
    return hints
  }, [persons, folders])
  const toolbarSearchDatalist = useMemo(() => (
    <datalist id="toolbar-search-hints">
      {toolbarSearchHints.map((hint) => <option key={hint} value={hint} />)}
    </datalist>
  ), [toolbarSearchHints])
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
    setSelectedRoleTag((prev) => (
      !prev || prev === '__uncategorized__' || res.persons.some((p) => (p.role_tag?.trim() || '') === prev)
        ? prev
        : ''
    ))
    setPeopleActivePersonId((prev) => (prev && !ids.has(prev) ? '' : prev))
  }, [])

  const [peopleDataRev, bumpPeopleDataRev] = React.useReducer((n: number) => n + 1, 0)
  const lastFetchedSig = React.useRef('')
  const viewRef = React.useRef(view)
  viewRef.current = view
  const selectedRoleTagRef = React.useRef(selectedRoleTag)
  selectedRoleTagRef.current = selectedRoleTag
  const [revision, refreshView] = React.useReducer((n: number) => n + 1, 0)
  const handleCategoryRenamed = useCallback((oldTag: string, newTag: string) => {
    const oldParam = oldTag === '未分类' ? '__uncategorized__' : oldTag
    const newParam = !newTag.trim() || newTag.trim() === '未分类' ? '__uncategorized__' : newTag.trim()
    setSelectedRoleTag((prev) => (prev === oldParam ? newParam : prev))
  }, [])

  const onPeopleUpdated = useCallback(async () => {
    if (viewRef.current === 'people') lastFetchedSig.current = ''
    bumpPeopleDataRev()
    await Promise.all([loadPeople(), loadSystem(false)])
    if (selectedRoleTagRef.current) {
      lastFetchedSig.current = ''
      refreshView()
    }
  }, [loadPeople, loadSystem])
  const nextCursor = React.useRef<string | null>(null)
  const hasMoreRef = React.useRef(false)
  const loadedLimit = React.useRef(120)
  const prevActiveFolderRef = React.useRef(activeFolder)
  React.useLayoutEffect(() => {
    if (prevActiveFolderRef.current !== activeFolder) {
      prevActiveFolderRef.current = activeFolder
      setIncludeSubfolders(false)
    }
  }, [activeFolder])

  const activeFolderNode = activeFolder ? folderTree.nodes.get(activeFolder.toLowerCase()) : undefined
  const activeHasSubfolders = Boolean(activeFolderNode && activeFolderNode.children.length > 0)
  const hasPhotoCrossFilter = Boolean(
    selectedPersonIds.length > 0
    || selectedRoleTag
    || searchQuery.trim()
    || dateFrom
    || dateTo
    || onlyRaw
  )
  const hasCrossFilter = hasPhotoCrossFilter || Boolean(visual.result)
  const effectiveDirectOnly = Boolean(activeFolder && activeHasSubfolders && !hasPhotoCrossFilter && !includeSubfolders)

  const selectionResetSig = JSON.stringify([activeFolder, selectedPersonIds, selectedRoleTag, searchQuery, dateFrom, dateTo, onlyRaw, personMode, effectiveDirectOnly])
  const prevSelectionResetSig = React.useRef(selectionResetSig)
  const filterSig = JSON.stringify([activeFolder, selectedPersonIds, selectedRoleTag, searchQuery, sortOrder, dateFrom, dateTo, onlyRaw, personMode, effectiveDirectOnly])
  const fetchSig = filterSig + '|' + revision

  const handleToastAction = async () => {
    if (!toastAction || toastActionBusyRef.current) return
    const action = toastAction
    const seq = toastSeqRef.current
    window.clearTimeout(toastTimer.current)
    toastActionBusyRef.current = true
    setToastActionBusy(true)
    try {
      await action.onClick()
      if (action.undo && viewRef.current === 'library') {
        lastFetchedSig.current = ''
        refreshView()
      }
      if (toastSeqRef.current === seq) {
        if (action.undo) showToast('已撤销标注')
        else clearToast()
      }
    } catch (error: any) {
      if (toastSeqRef.current === seq) {
        showToast(error.message || '操作失败，请刷新后重试')
      }
    } finally {
      toastActionBusyRef.current = false
      setToastActionBusy(false)
    }
  }

  React.useLayoutEffect(() => {
    listVersion.current++
    listAbort.current?.abort()
    loadedLimit.current = 120
    libraryScrollRef.current = 0
    lastFetchedSig.current = ''
    hasMoreRef.current = false
    setHasMore(false)
    setViewerId('')
    setPhotos([])
    setTotal(0)
    if (prevSelectionResetSig.current !== selectionResetSig) {
      prevSelectionResetSig.current = selectionResetSig
      setCheckedPhotoIds([])
    }
    if (role) setLoadingPhotos(true)
  }, [filterSig, selectionResetSig])

  const loadPhotos = useCallback(async (offset = 0, sig = '') => {
    if (offset && !hasMoreRef.current) return
    const version = ++listVersion.current
    if (!offset) {
      nextCursor.current = null
      hasMoreRef.current = false
      setHasMore(false)
      setLoadingPhotos(true)
      listAbort.current?.abort()
      listAbort.current = new AbortController()
    } else if (!listAbort.current || listAbort.current.signal.aborted) {
      listAbort.current = new AbortController()
    }
    const signal = listAbort.current?.signal
    try {
      const fetchPage = (offset: number, limit: number, cursor?: string | null) => api.listPhotos(
        {
          folder: activeFolder,
          directOnly: effectiveDirectOnly,
          personIds: selectedPersonIds,
          role_tag: selectedRoleTag || undefined,
          q: searchQuery,
          sort: sortOrder, dateFrom, dateTo, onlyRaw, personMode, limit,
          offset: cursor ? undefined : offset,
          cursor: cursor ?? undefined, include_total: !offset, include_faces: false,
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
      const nextHasMore = p.has_more ?? (offset + p.items.length < (p.total ?? Infinity))
      hasMoreRef.current = nextHasMore
      setHasMore(nextHasMore)
      if (p.total != null) setTotal(p.total)
      loadedLimit.current = Math.min(600, Math.max(120, offset + p.items.length))
      if (!offset && sig) lastFetchedSig.current = sig
      if (!offset) setLoadingPhotos(false)
      setPhotos((prev) => {
        if (!offset) return p.items
        const seen = new Set(prev.map((item) => item.id))
        const added = p.items.filter((item) => !seen.has(item.id))
        return added.length ? [...prev, ...added] : prev
      })
    } catch (err: any) {
      if (err?.name === 'AbortError') return
      if (!offset && version === listVersion.current) setLoadingPhotos(false)
      throw err
    }
  }, [activeFolder, effectiveDirectOnly, selectedPersonIds, selectedRoleTag, searchQuery, sortOrder, dateFrom, dateTo, onlyRaw, personMode])

  useEffect(() => {
    Promise.all([loadSystem(true), loadPeople()]).catch((e) => showToast(e.message))
  }, [loadSystem, loadPeople, showToast])

  useEffect(() => {
    if (!role || view !== 'library') return
    if (lastFetchedSig.current !== fetchSig) {
      loadPhotos(0, fetchSig).catch((e) => showToast(e.message))
    }
    return () => {
      listVersion.current++
      listAbort.current?.abort()
    }
  }, [loadPhotos, role, view, fetchSig, showToast])

  const startScan = useCallback(async (path = '', add = false) => {
    const job = await api.scanFolder(path, add)
    trackJob(job)
    if (add) {
      setFolderQuery('')
      setActiveFolder('')
      visualExit()
      setView('library')
      await loadSystem(true)
    }
  }, [trackJob, visualExit, loadSystem])

  const scanFolderCb = useCallback((path: string) => {
    void startScan(path).catch((e) => showToast(e.message))
  }, [startScan, showToast])

  const removeSource = async () => {
    if (!removeFolder || deleting) return
    setDeleting(true)
    try {
      const result = await api.removeFolder(removeFolder)
      setFolderQuery('')
      if (
        activeFolder.toLowerCase() === removeFolder.toLowerCase()
        || activeFolder.toLowerCase().startsWith(removeFolder.toLowerCase() + '/')
      ) {
        setActiveFolder('')
      }
      visualExit()
      setCheckedPhotoIds([])
      setSelectedPersonIds([])
      setSelectedRoleTag('')
      refreshView()
      await Promise.all([loadSystem(true), loadPeople()])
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
        {syncMode === 'v3' || progress.action === 'sync' ? '取消同步' : '取消传输'}
      </button>
    </div>
  )

  const transferIndex = async (confirmed = false, pulling = reader, opts?: { skipConfirm?: boolean; throwOnError?: boolean }) => {
    if (pulling && publisher && !opts?.skipConfirm && (sysInfo?.library_stats.photo_count || sysInfo?.library_stats.pending_ops_count)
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
      if (!pulling) await loadSystem(false)
      if (pulling) {
        if (result.unchanged) {
          await Promise.all([loadSystem(true), loadPeople()])
          showToast(`索引已是最新 · ${result.photos} 张 · ${result.persons} 人`)
          return
        }
        setCheckedPhotoIds([])
        refreshView()
        visualExit()
        await Promise.all([loadSystem(true), loadPeople()])
      }
      showToast(`已${pulling ? '同步' : '保存'}索引 · ${result.photos} 张 · ${result.persons} 人 · ${result.published_at.replace('T', ' ')}`)
    } catch (e: any) {
      await loadSystem(false).catch(() => {})
      showToast(e.message)
      if (opts?.throwOnError) throw e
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
      const running = jobs.find((job) =>
        ['import', 'analyze', 'export', 'audit_issues', 'retry_issues'].includes(job.kind)
        && ['queued', 'running'].includes(job.status)
      )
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
    const jobKind = activeJob.kind
    lastLiveRefresh.current = Date.now()
    const timer = window.setInterval(async () => {
      if (pending) return
      pending = true
      try {
        const latest = await api.getJob(activeJob.id)
        if (stopped) return
        failures = 0
        setActiveJob((prev) =>
          prev
          && prev.id === latest.id
          && prev.status === latest.status
          && prev.progress === latest.progress
          && prev.current === latest.current
          && prev.total === latest.total
          && prev.message === latest.message
          && prev.error === latest.error
            ? prev
            : latest
        )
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
            void Promise.all([loadSystem(latest.kind === 'import'), loadPeople()])
              .catch((e) => showToast(e.message))
          }
        }
        if (latest.status === 'cancelled') {
          if (latest.kind === 'import' && Number(latest.result?.archived || 0) > 0) {
            setCheckedPhotoIds([])
          }
          if (publisher && ['import', 'analyze', 'retry_issues'].includes(latest.kind)) {
            refreshView()
            await Promise.all([loadPeople(), loadSystem(latest.kind === 'import' || latest.kind === 'retry_issues')])
            showToast(
              latest.kind === 'retry_issues'
                ? '已取消问题原片重试'
                : '已暂停后台任务，已导入的照片可直接浏览，稍后可继续识别剩余人脸',
            )
          } else if (latest.kind === 'export') {
            showToast(latest.message || '已取消导出原片')
          } else if (latest.kind === 'audit_issues') {
            await loadSystem(false)
            showToast(latest.message || '已取消排查问题原片')
          } else {
            showToast(latest.message || '后台任务已取消')
          }
          setActiveJob(null)
        } else if (latest.status === 'done') {
          if (latest.kind === 'import' && Number(latest.result?.archived || 0) > 0) {
            setCheckedPhotoIds([])
          }
          if (latest.kind !== 'export') {
            refreshView()
            await Promise.all([loadPeople(), loadSystem(['import', 'retry_issues', 'audit_issues'].includes(latest.kind))])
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
          if (latest.kind === 'import') {
            setCheckedPhotoIds([])
          }
          if (publisher) {
            refreshView()
            await Promise.all([loadSystem(['import', 'retry_issues'].includes(latest.kind)), loadPeople()])
          }
          showToast(`任务失败：${latest.error || latest.message}`)
        }
      } catch (e: any) {
        if (stopped) return
        if (e?.status === 404) {
          if (jobKind === 'import') setCheckedPhotoIds([])
          setActiveJob(null)
          void Promise.all([loadSystem(true), loadPeople()]).catch(() => {})
          showToast('后台任务已结束或服务已重启，已刷新状态')
          return
        }
        if (++failures === 3) showToast('后台任务连接中断，正在重试，请检查本机服务')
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
  }, [trackJob, showToast])

  const selectFolder = useCallback((path: string) => {
    visualExit()
    if (path.toLowerCase() !== activeFolderRef.current.toLowerCase()) setIncludeSubfolders(false)
    setActiveFolder(path)
    setView('library')
  }, [visualExit])

  const handleExportFolder = useCallback((folderPath: string) => {
    setExportTarget(null)
    setPhotoIds(undefined)
    setExportPersonOverride('')
    setExportFolderOverride(folderPath)
    setShowExport(true)
  }, [])

  const selectPerson = useCallback((id: string) => {
    const wasVisual = Boolean(visualResultRef.current)
    visualExit()
    setSelectedRoleTag('')
    setSelectedPersonIds((prev) => (wasVisual ? [id] : (prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id])))
  }, [visualExit])

  const clearAllLibraryFilters = useCallback(() => {
    visualExit()
    setIncludeSubfolders(false)
    setActiveFolder('')
    setSelectedPersonIds([])
    setSelectedRoleTag('')
    setSearchInput('')
    setSearchQuery('')
    setDateFrom('')
    setDateTo('')
    setOnlyRaw(false)
  }, [visualExit])

  const visualRun = visual.run
  const findSimilarFromPhoto = useCallback(async (photo: PhotoSummary) => {
    try {
      const resp = await fetch(photo.thumb_url)
      if (!resp.ok) throw new Error('无法读取该照片缩略图')
      const blob = await resp.blob()
      const file = new File([blob], `${photo.id}.webp`, { type: blob.type || 'image/webp' })
      setViewerId('')
      await visualRun(file)
    } catch (e: any) {
      showToast(e.message || '启动相似画面搜索失败')
    }
  }, [visualRun, showToast])
  const selectCategory = useCallback((roleTag: string) => {
    const wasVisual = Boolean(visualResultRef.current)
    visualExit()
    setSelectedPersonIds([])
    setSelectedRoleTag((prev) => (!wasVisual && prev === roleTag ? '' : roleTag))
    setView('library')
  }, [visualExit])

  const visualResultIds = useMemo(
    () => visual.result?.items.map((p) => p.id),
    [visual.result],
  )
  const exportSelectedPersonIds = useMemo(
    () => (exportFolderOverride
      ? []
      : exportPersonOverride
        ? [exportPersonOverride]
        : (view === 'library' && !visual.result
          ? selectedPersonIds
          : (view === 'people' && peopleActivePersonId ? [peopleActivePersonId] : []))),
    [exportFolderOverride, exportPersonOverride, view, visual.result, selectedPersonIds, peopleActivePersonId],
  )
  const peopleExportBlocked = view === 'people' && !peopleActivePersonId
  const selectedPersonsList = useMemo(
    () => persons.filter((p) => selectedPersonIds.includes(p.id)),
    [persons, selectedPersonIds],
  )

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
  const syncNow = async (opts?: { throwOnError?: boolean }) => {
    setConflicts(false)
    setSyncMode('v3')
    setTransfer(true)
    try {
      const result = await api.syncRun()
      setStatus(undefined)
      if (result.status === 'conflicts') setConflicts(true)
      if (
        !result.unchanged
        && (result.bootstrapped_local || result.pulled_ops > 0 || result.auto_merged > 0 || result.status === 'synced')
      ) {
        setCheckedPhotoIds([])
      }
      refreshView()
      visualExit()
      await Promise.all([loadSystem(true), loadPeople()])
      const prefix = result.bootstrapped_remote ? '已发布初始快照 · ' : result.bootstrapped_local ? '已拉取快照 · ' : ''
      showToast(result.message || (result.unchanged ? '已是最新版本' :
        prefix + '拉取 ' + result.pulled_ops + ' 项 · 推送 ' + result.pushed_ops + ' 项 · 自动合并 ' + result.auto_merged + ' 项'))
    } catch (e: any) {
      await loadSystem(false).catch(() => {})
      showToast(e.message)
      if (opts?.throwOnError) throw e
    }
    finally { setTransfer(false) }
  }

  const floatingToast = viewerIndex >= 0 || jobBusy || transfer
  const toastContent = (
    <div className="flex items-center gap-2 min-w-0">
      <span className="text-blue-700 truncate" title={toast}>{toast}</span>
      {toastAction && (
        <button
          type="button"
          className="shrink-0 underline font-medium text-blue-800"
          disabled={toastActionBusy || (toastAction.undo && blockReview)}
          onClick={handleToastAction}
        >
          {toastActionBusy && toastAction.undo ? '正在撤销…' : toastAction.label}
        </button>
      )}
      {toastAction?.undo && (
        <button type="button" disabled={toastActionBusy} aria-label="关闭撤销提示" onClick={clearToast}><X size={14} /></button>
      )}
    </div>
  )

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
      <button
        type="button"
        className="rail-toggle-btn"
        title="收起左侧栏"
        aria-label="收起左侧栏"
        onClick={() => toggleRailCollapsed(true)}
      >
        <PanelLeftClose size={17} />
      </button>
    </div>
  )

  return (
    <div className="studio" style={{ '--rail': `${clampedRailWidth}px` } as React.CSSProperties}>
      <aside className={railCollapsed ? 'sidebar collapsed' : 'sidebar'}>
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
                  <button disabled={jobBusy || deleting || transfer} onClick={() => startScan().catch((e) => showToast(e.message))}>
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
              <div className="all-folders-pin">
                <button
                  type="button"
                  aria-pressed={!(visual.result?.folder ?? activeFolder) && view === 'library'}
                  onClick={() => selectFolder('')}
                >
                  <Images /><span>全部文件夹</span><small>{sysInfo?.library_stats.photo_count ?? 0}</small>
                </button>
              </div>
              <div className="rail-list">
                <FolderTree
                  key={sysInfo?.library_stats.library_dir}
                  folders={folders}
                  tree={folderTree}
                  query={folderQuery}
                  active={view === 'library' ? visual.result?.folder ?? activeFolder : ''}
                  busy={jobBusy || deleting || transfer}
                  publisher={publisher}
                  select={selectFolder}
                  scan={scanFolderCb}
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
                {(selectedPersonIds.length > 0 || selectedRoleTag)
                  ? <button onClick={() => { visual.exit(); setSelectedPersonIds([]); setSelectedRoleTag('') }}>清除</button>
                  : <span>可多选</span>}
              </h2>
              <PersonFolders key={sysInfo?.library_stats.active_dir}
                people={persons}
                selected={visual.result ? EMPTY_IDS : selectedPersonIds}
                selectedRoleTag={visual.result ? '' : selectedRoleTag}
                retryKey={`${revision}:${peopleDataRev}`}
                editable={publisher && !blockReview}
                readOnly={reader}
                updated={onPeopleUpdated}
                onCategoryRenamed={handleCategoryRenamed}
                notify={showToast}
                select={selectPerson}
                selectCategory={selectCategory}
              />
            </section>
          )}
        </div>
        <div className="rail-foot">
          <Server size={16} />
          <span>{reader ? 'NAS 工作站（只读）' : 'NAS 工作站'}</span>
          <small>{sysInfo?.library_stats.photo_count ?? 0} 张</small>
        </div>
        {!railCollapsed && (
          <div
            className={resizingRail ? 'sidebar-resizer dragging' : 'sidebar-resizer'}
            role="separator"
            aria-orientation="vertical"
            aria-label="调整左侧栏宽度"
            aria-valuemin={RAIL_MIN}
            aria-valuemax={maxAllowedRailWidth(viewportWidth)}
            aria-valuenow={clampedRailWidth}
            tabIndex={0}
            title="拖动调整左侧栏宽度，双击还原默认"
            onPointerDown={handleRailPointerDown}
            onDoubleClick={resetRailWidth}
            onKeyDown={handleRailKeyDown}
          />
        )}
      </aside>

      <div className="workspace">
        <div className="toolbar-shell">
          <header className="studio-toolbar">
          {railCollapsed && (
            <button
              type="button"
              className="icon-control"
              title="展开左侧栏"
              aria-label="展开左侧栏"
              onClick={() => toggleRailCollapsed(false)}
            >
              <PanelLeftOpen size={18} />
            </button>
          )}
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
            {toolbarSearchDatalist}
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
              disabled={jobBusy || transfer || visual.result?.total === 0 || peopleExportBlocked}
              title={peopleExportBlocked
                ? (reader
                  ? '请直接点击人物卡片左上角的导出按钮，或先点选人物进入图库后再导出'
                  : '请先在人物墙点选某人或在「核对与纠错」中选中人物后再导出')
                : (view === 'people' && peopleActivePersonId
                  ? `导出「${persons.find(p => p.id === peopleActivePersonId)?.name ?? ''}」的原片`
                  : undefined)}
              onClick={() => {
                setExportTarget(null)
                setExportPersonOverride('')
                setExportFolderOverride('')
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
        </div>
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
            busy={jobBusy || transfer}
            onSaved={async () => { await Promise.all([loadSystem(true), loadPeople()]); refreshView() }}
            onJobStarted={trackJob}
            onSyncExisting={async (protocol) => {
              if (protocol === 2) {
                await transferIndex(false, true, { skipConfirm: true, throwOnError: true })
              } else {
                await syncNow({ throwOnError: true })
              }
            }}
          />
        )}
        {!setup && (
          <div className={view === 'library' ? 'view-panel' : 'view-hidden'}>
            <LibraryView
              active={view === 'library'}
              revision={revision}
              selectionKey={JSON.stringify([activeFolder,selectedPersonIds,selectedRoleTag,searchQuery,dateFrom,dateTo,onlyRaw,personMode,effectiveDirectOnly,visualResultIds])}
              searchQuery={visual.result ? '' : searchQuery}
              canClear={allowPaste && !visual.open}
              selectedIds={checkedPhotoIds}
              onSelectionChange={setCheckedPhotoIds}
              onExportIds={ids=>{setExportFolderOverride('');setExportPersonOverride('');setPhotoIds(ids);setShowExport(true)}}
              scrollTopRef={libraryScrollRef}
              filters={{sortOrder,setSortOrder,dateFrom,setDateFrom,dateTo,setDateTo,onlyRaw,setOnlyRaw,personMode,setPersonMode}}
              publisher={publisher}
              reader={reader}
              total={visual.result?.total ?? total}
              hasMore={!visual.result && hasMore}
              loadingPhotos={!visual.result && loadingPhotos}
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
              folderTree={folderTree}
              hasCrossFilter={hasCrossFilter}
              includeSubfolders={includeSubfolders}
              effectiveDirectOnly={effectiveDirectOnly && !visual.result}
              onSetIncludeSubfolders={setIncludeSubfolders}
              onSelectFolder={selectFolder}
              onScanFolder={scanFolderCb}
              onExportFolder={handleExportFolder}
              selectedPersons={selectedPersonsList}
              selectedRoleTag={visual.result ? '' : selectedRoleTag}
              pendingAnalysisCount={sysInfo?.library_stats.pending_analysis_count ?? 0}
              jobBusy={jobBusy || transfer}
              onClearPersons={() => setSelectedPersonIds([])}
              onRemovePerson={(id) => setSelectedPersonIds((prev) => prev.filter((item) => item !== id))}
              onClearRoleTag={() => setSelectedRoleTag('')}
              onClearSearch={() => { setSearchInput(''); setSearchQuery('') }}
              onClearFolder={() => { setIncludeSubfolders(false); setActiveFolder('') }}
              onClearAllFilters={clearAllLibraryFilters}
              onAnalyzePending={handleAnalyzePending}
              onReveal={(photo) => void handleRevealPhoto(photo.id, photo.file_name)}
              onOpenReview={changeViewer}
              onOpenImport={() => startScan().catch((e) => showToast(e.message))}
            />
          </div>
        )}

        {peopleMounted && (
          <div className={view === 'people' ? 'view-panel' : 'view-hidden'}>
            <PeopleStudio
              key={sysInfo?.library_stats.active_dir}
              active={view === 'people'}
              reviewRevision={revision}
              peopleDataRev={peopleDataRev}
              onPreviewPhotoId={id=>api.getPhoto(id).then(p=>{setSnapshot([p]);setViewerId(p.id)}).catch(e=>showToast(e.message))}
              learningStatus={learningStatus}
              onLearningStatusChange={setLearningStatus}
              onActivePersonChange={setPeopleActivePersonId}
              onExportPerson={(pid) => {
                setExportTarget(null)
                setPhotoIds(undefined)
                setExportFolderOverride('')
                setExportPersonOverride(pid)
                setShowExport(true)
              }}
              onJumpFolder={(folder) => {
                visual.exit()
                setSelectedPersonIds([])
                setSelectedRoleTag('')
                setSearchInput('')
                setSearchQuery('')
                setDateFrom('')
                setDateTo('')
                setOnlyRaw(false)
                setIncludeSubfolders(false)
                setActiveFolder(folder)
                setView('library')
              }}
              onPeopleUpdated={onPeopleUpdated}
              readerOnly={reader}
              exportDisabled={jobBusy || transfer}
              blockReview={blockReview}
              blockStructural={blockStructural}
              persons={persons}
              stats={peopleStats}
              onRefresh={async () => { await Promise.all([loadPeople(), loadSystem(false)]); refreshView() }}
              onViewPersonPhotos={(pid) => {
                setActiveFolder('')
                visual.exit()
                setSearchInput('')
                setSearchQuery('')
                setSelectedRoleTag('')
                setDateFrom('')
                setDateTo('')
                setOnlyRaw(false)
                setSelectedPersonIds([pid])
                refreshView()
                setView('library')
              }}
              onRevealPhoto={(photoId, fileName) => void handleRevealPhoto(photoId, fileName)}
              onToast={showToast}
            />
          </div>
        )}

        {viewerIndex >= 0 && (
          <NasPhotoViewer
            readOnly={blockReview}
            exportDisabled={jobBusy || transfer}
            photoRoot={sysInfo?.settings.photo_root ?? ''}
            photos={viewerPhotos}
            index={viewerIndex}
            total={view === 'library' && !visual.result ? total : viewerPhotos.length}
            hasMore={view === 'library' && !visual.result && hasMore}
            onLoadMore={async () => {
              if (moreInFlightRef.current) return
              moreInFlightRef.current = true
              setLoadingMore(true)
              try { await loadPhotos(photos.length) }
              finally {
                moreInFlightRef.current = false
                setLoadingMore(false)
              }
            }}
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
            onExport={(photo) => { setExportFolderOverride(''); setExportPersonOverride(''); setExportTarget(photo); setShowExport(true) }}
            onFindSimilar={(photo) => void findSimilarFromPhoto(photo)}
            onSelectPerson={(pid) => {
              setViewerId('')
              visual.exit()
              setActiveFolder('')
              setSelectedRoleTag('')
              setSearchInput('')
              setSearchQuery('')
              setDateFrom('')
              setDateTo('')
              setOnlyRaw(false)
              setSelectedPersonIds([pid])
              setView('library')
            }}
            onPhotoUpdated={(updated) => {
              if (viewRef.current === 'people') {
                lastFetchedSig.current = ''
                refreshView()
              }
              setSnapshot(rows=>rows.map(p=>p.id===updated.id?updated:p))
              visual.update(updated)
              setPhotos((prev) => prev.map((p) => (p.id === updated.id ? updated : p)))
            }}
            onRefreshPeople={onPeopleUpdated}
            onToast={showToast}
          />
        )}

        {toast && floatingToast && (
          <div
            role="status"
            className={`fixed z-50 ${checkedPhotoIds.length > 0 && viewerIndex < 0 ? 'bottom-24' : 'bottom-12'} left-1/2 -translate-x-1/2 max-w-[85vw] bg-white border border-blue-100 text-sm px-4 py-2 rounded-lg shadow-lg`}
          >
            {toastContent}
          </div>
        )}
        <footer className="status-bar" role="status">
          <div className="flex items-center gap-3 min-w-0">
            {transferStatus || (activeJob && ['queued', 'running'].includes(activeJob.status) ? (
              <JobStatusBar
                job={activeJob}
                startedAt={jobStartedAt}
                connectionWarn={toast?.includes('连接中断') ? toast : ''}
                onCancel={handleCancelJob}
              />
            ) : toast && !floatingToast ? (
              toastContent
            ) : activeJob?.status === 'done' && activeJob.result?.output_dir ? (
              <div className="flex items-center gap-2 text-blue-700">
                <CheckCircle2 size={12} />
                <span>已导出 {activeJob.result.exported} 个原片文件</span>
                {activeJob.result.failed > 0 && !!activeJob.result.failed_photo_ids?.length && (
                  <button
                    disabled={jobBusy || transfer}
                    className="underline text-amber-800"
                    onClick={() => { setExportFolderOverride(''); setExportPersonOverride(''); setPhotoIds(activeJob.result.failed_photo_ids); setShowExport(true) }}
                  >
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
                  onClick={() => void api.openFolder(activeJob.result.output_dir).catch((e) => showToast(e.message))}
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
      {showExport && (() => {
        const exportModalFolder = exportFolderOverride || (view === 'library' && !visual.result && !exportPersonOverride ? activeFolder : '')
        const exportTargetFolderNode = exportModalFolder ? folderTree.nodes.get(exportModalFolder.toLowerCase()) : undefined
        return (
          <ExportModal
            photoIds={exportPersonOverride || exportFolderOverride ? undefined : photoIds}
            {...(view === 'library' && !exportPersonOverride && !exportFolderOverride ? { dateFrom, dateTo, personMode, onlyRaw } : {})}
            folder={exportModalFolder}
            initialDirectOnly={Boolean(!exportFolderOverride && view === 'library' && !visual.result && !exportPersonOverride && effectiveDirectOnly)}
            folderHasSubfolders={Boolean(exportTargetFolderNode?.children.length)}
            single={exportPersonOverride || exportFolderOverride ? null : exportTarget}
            resultIds={exportPersonOverride || exportFolderOverride ? undefined : visualResultIds}
            query={view === 'library' && !visual.result && !exportPersonOverride && !exportFolderOverride ? searchQuery : ''}
            roleTag={view === 'library' && !visual.result && !exportPersonOverride && !exportFolderOverride ? selectedRoleTag : ''}
            selectedPersonIds={exportSelectedPersonIds}
            persons={persons}
            libraryTotal={sysInfo?.library_stats.photo_count}
            onClose={() => { setPhotoIds(undefined); setExportPersonOverride(''); setExportFolderOverride(''); setShowExport(false); setExportTarget(null) }}
            onJobStarted={trackJob}
          />
        )
      })()}
      {exportErrors && (
        <ExportErrorsModal errors={exportErrors} onClose={() => setExportErrors(null)} />
      )}
      {conflicts && <SyncConflictsModal onClose={() => {
        setConflicts(false)
        setStatus(undefined)
        refreshView()
        void Promise.all([loadSystem(true), loadPeople()])
      }} onContinue={() => void syncNow()} />}
      {showIssues && sysInfo && <IssuesModal root={sysInfo.settings.photo_root} readonly={reader}
        busy={jobBusy || transfer}
        job={activeJob} track={trackJob} refresh={() => loadSystem(false)} onClose={()=>setShowIssues(false)}/>}
      {showSettings && sysInfo && (
        <SettingsModal
          onIssues={()=>{setShowSettings(false);setShowIssues(true)}}
          canPublish={idle && (!setup || allowEmptySave)}
          busy={jobBusy || transfer}
          onPublish={() => { setShowSettings(false); void transferIndex(false, false) }}
          sysInfo={sysInfo}
          onClose={() => setShowSettings(false)}
          onSaved={async (opts) => {
            visual.exit()
            refreshView()
            await Promise.all([loadSystem(true), loadPeople()])
            if (opts?.clusterEpsChanged) {
              showToast('设置已保存（聚类宽松度已更新）', {
                label: '立即按新阈值重聚未命名组',
                onClick: async () => {
                  const st = await api.retrainFaces({ background: true, recluster: true })
                  if (st && typeof st.revision === 'number') setLearningStatus(st)
                  await onPeopleUpdated()
                  showToast('已启动按新阈值重新聚类，完成后自动刷新')
                },
              })
            } else {
              showToast('设置已保存')
            }
          }}
        />
      )}
    </div>
  )
}

import { Sheet } from './Modals'
import React, { useEffect, useMemo, useState } from 'react'
import {
  Check,
  FolderOpen,
  GitMerge,
  RefreshCw,
  Search,
  SlidersHorizontal,
  Trash2,
  UserX,
} from 'lucide-react'
import { api, reviewFailure, undoFaceAction } from '../api'
import type { MergeCandidate, ClusterOut, FaceBox, LearningStatus, PendingItem, PeopleStats, PersonOut, ToastAction } from '../types'

// One face can be proposed for a different person after learning.
const pendingId = (item: PendingItem) => JSON.stringify([item.face.id, item.suggested_person.id])
const category = (value: string) => value.trim() === '未分类' ? '' : value.trim()

interface PeopleStudioProps {
  readerOnly?: boolean
  blockReview?: boolean
  blockStructural?: boolean
  reviewRevision?: number
  persons: PersonOut[]
  stats: PeopleStats
  learningStatus?: LearningStatus
  onLearningStatusChange?: (status: LearningStatus) => void
  onActivePersonChange?: (personId: string) => void
  onPeopleUpdated: () => Promise<void>
  onRefresh: () => void | Promise<void>
  onPreviewPhotoId: (photoId: string) => void
  onViewPersonPhotos: (personId: string) => void
  onRevealPhoto?: (photoId: string, fileName?: string) => void
  onToast: (msg: string, action?: ToastAction) => void
}

export const PeopleStudio: React.FC<PeopleStudioProps> = ({
  readerOnly = false,
  blockReview = false,
  blockStructural = false,
  reviewRevision = 0,
  persons,
  stats,
  learningStatus,
  onLearningStatusChange,
  onActivePersonChange,
  onPeopleUpdated,
  onRefresh,
  onPreviewPhotoId,
  onViewPersonPhotos,
  onRevealPhoto,
  onToast,
}) => {
  const reviewDisabled = readerOnly || blockReview
  const structuralDisabled = reviewDisabled || blockStructural
  const reviewTip = blockReview ? '后台同步或重试进行中，完成后可操作' : undefined
  const structuralTip = blockStructural ? '后台导入、识别或同步进行中，完成后可操作' : reviewTip

  const [subTab, setSubTab] = useState<'wall' | 'clusters' | 'pending' | 'known' | 'background'>(
    readerOnly || persons.length > 0 ? 'wall' : 'clusters'
  )
  const [tier, setTier] = useState<'frequent' | 'merge' | 'singletons'>('frequent')
  const [pairs, setPairs] = useState<MergeCandidate[]>([])
  const [selected, setSelected] = useState<number[]>([])
  const [clusters, setClusters] = useState<ClusterOut[]>([])
  const [queue, setQueue] = useState({
    view: '', items: [] as PendingItem[], active: null as string | null, drained: false,
  })
  const { items: pending, active: activePending } = queue
  const pendingMutation = React.useRef(0)
  const activeCard = React.useRef<HTMLDivElement>(null)
  const [bgFaces, setBgFaces] = useState<(FaceBox & { photo_file_name?: string })[]>([])
  const [bgTotal, setBgTotal] = useState(0)
  const [bgQuery, setBgQuery] = useState('')
  const [debouncedBgQuery, setDebouncedBgQuery] = useState('')
  const [personId, setPersonId] = useState('')
  const [knownSource, setKnownSource] = useState<'' | 'auto' | 'manual'>('')
  const [checkedKnown, setCheckedKnown] = useState<string[]>([])
  const [reassignInputs, setReassignInputs] = useState<Record<string, string>>({})
  const selectedPerson = persons.find(p => p.id === personId)

  useEffect(() => {
    onActivePersonChange?.(subTab === 'known' ? personId : '')
  }, [subTab, personId, onActivePersonChange])
  useEffect(() => () => onActivePersonChange?.(''), [onActivePersonChange])

  useEffect(() => {
    const trimmed = bgQuery.trim()
    if (!trimmed) {
      setDebouncedBgQuery('')
      return
    }
    const timer = window.setTimeout(() => setDebouncedBgQuery(trimmed), 200)
    return () => window.clearTimeout(timer)
  }, [bgQuery])

  const [pages, setPages] = useState({ wall: 0, clusters: 0, pending: 0, known: 0, background: 0 })
  const pageSize = subTab === 'clusters' ? 20 : subTab === 'background' ? 40 : 80
  const knownTotal = !selectedPerson
    ? 0
    : knownSource === 'manual'
      ? selectedPerson.confirmed_count
      : knownSource === 'auto'
        ? Math.max(0, selectedPerson.face_count - selectedPerson.confirmed_count)
        : selectedPerson.face_count
  const total = subTab === 'clusters'
    ? (tier === 'merge' ? 0 : tier === 'frequent' ? stats.frequent_cluster_count : stats.singleton_cluster_count)
    : subTab === 'pending' ? stats.pending_faces
    : subTab === 'known' ? knownTotal
    : subTab === 'background' ? bgTotal : 0
  const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1)
  const page = Math.min(pages[subTab], lastPage)
  const offset = page * pageSize
  const [personFaces, setPersonFaces] = useState<FaceBox[]>([])
  const [retraining, setRetraining] = useState(false)

  // Per-cluster naming & noise-exclusion state
  const [clusterNames, setClusterNames] = useState<Record<number, string>>({})
  const [clusterRoles, setClusterRoles] = useState<Record<number, string>>({})
  const categories = useMemo(() => Array.from(new Set([
    '学校领导', ...persons.map(p => category(p.role_tag || '')).filter(Boolean), '未分类',
  ])), [persons])
  const existingRoles = useMemo(() => new Map(persons.map(p => [p.name, category(p.role_tag || '')])), [persons])
  const [excludedByCluster, setExcludedByCluster] = useState<Record<number, Set<string>>>({})
  const [mergeTargetName, setMergeTargetName] = useState('')
  const [confirmingMerge, setConfirmingMerge] = useState(false)
  const [modalError, setModalError] = useState('')

  const [reloadTick, reload] = React.useReducer(n => n + 1, 0)
  const [silentTick, silentReload] = React.useReducer(n => n + 1, 0)
  const viewKey = [
    subTab,
    personId,
    offset,
    tier,
    subTab === 'known' ? knownSource : '',
    subTab === 'background' ? debouncedBgQuery : '',
  ].join(':')
  const requestKey = [viewKey, reloadTick, silentTick, reviewRevision].join(':')
  const visibleKey = subTab === 'pending' ? [viewKey, reloadTick, reviewRevision].join(':') : viewKey
  // A partially reviewed group keeps its server ID. Hide it for this pass, including
  // late responses and automatic learning refreshes, until the user asks to see it.
  const namedGroups = React.useRef(new Set<number>())
  React.useLayoutEffect(() => { namedGroups.current = new Set() }, [viewKey])
  const [loadedView, setLoadedView] = useState('')
  const [error, setError] = useState('')
  const loadingTab = loadedView !== visibleKey || (subTab === 'pending' && queue.drained)
  const controller = React.useRef<AbortController>()

  const [search, setSearch] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  useEffect(() => {
    const trimmed = search.trim().toLowerCase()
    if (!trimmed) {
      setDebouncedSearch('')
      return
    }
    const timer = window.setTimeout(() => setDebouncedSearch(trimmed), 150)
    return () => window.clearTimeout(timer)
  }, [search])
  const matches = useMemo(
    () => (debouncedSearch
      ? persons.filter(p => (p.name + ' ' + p.role_tag).toLowerCase().includes(debouncedSearch))
      : persons),
    [persons, debouncedSearch],
  )
  const searchBox = <input className="person-search" type="search" aria-label="搜索人物" placeholder="搜索姓名或分类"
    value={search} onChange={e => setSearch(e.target.value)} />

  // Lightweight polling via /api/system/status every 2.5s during background face learning;
  // only trigger heavy onPeopleUpdated every ~10s or immediately upon completion.
  const learning = !readerOnly && !!(learningStatus?.running || learningStatus?.queued)
  const wasLearning = React.useRef(false)
  useEffect(() => {
    if (wasLearning.current && !learning) silentReload()
    wasLearning.current = learning
    if (!learning) return
    let inFlight = false
    let ticks = 0
    const timer = window.setInterval(async () => {
      if (inFlight) return
      inFlight = true
      try {
        const st = await api.getSystemStatus()
        onLearningStatusChange?.(st.learning)
        const stillLearning = !!(st.learning?.running || st.learning?.queued)
        ticks++
        if (!stillLearning) {
          await onPeopleUpdated()
        } else if (ticks % 4 === 0) {
          await onPeopleUpdated()
        }
      } catch (e: any) {
        onToast(e.message)
      } finally {
        inFlight = false
      }
    }, 2500)
    return () => window.clearInterval(timer)
  }, [learning, onLearningStatusChange, onPeopleUpdated, onToast])

  useEffect(() => {
    if (readerOnly || subTab === 'wall') {
      setLoadedView('')
      return
    }
    const current = new AbortController()
    controller.current = current
    const { signal } = current
    async function loadData() {
      setError('')
      try {
        if (subTab === 'clusters') {
          setSelected([])
          if (tier === 'merge') {
            const data = await api.getClusterMergeCandidates(signal)
            if (!signal.aborted) setPairs(data.candidates)
            return
          }
          const rows = await api.listClusters(1, pageSize, offset, 16, signal, undefined, tier)
          if (!signal.aborted) {
            const visible = rows.filter(row => !namedGroups.current.has(row.cluster_id))
            setClusters(previous => visible.map(row => {
              const expanded = previous.find(c => c.cluster_id === row.cluster_id)
              return expanded && expanded.face_count === row.face_count
                && expanded.sample_faces.length > row.sample_faces.length
                && row.sample_faces.every((f, i) => expanded.sample_faces[i]?.id === f.id)
                ? expanded : row
            }))
          }
        } else if (subTab === 'pending') {
          const epoch = pendingMutation.current
          const rows = await api.listPending(pageSize, offset, signal)
          if (signal.aborted) return
          if (epoch !== pendingMutation.current) return reload()
          setQueue(previous => {
            const active = previous.view !== viewKey
              ? (rows.length ? pendingId(rows[0]) : null)
              : rows.some(item => pendingId(item) === previous.active) ? previous.active : null
            return { view: viewKey, items: rows, active, drained: false }
          })
        } else if (subTab === 'background') {
          const res = await api.listBackgroundFaces(pageSize, offset, debouncedBgQuery, signal)
          if (!signal.aborted) { setBgFaces(res.items); setBgTotal(res.total) }
        } else if (personId) {
          const rows = await api.getPersonFaces(personId, pageSize, offset, knownSource, signal)
          if (!signal.aborted) setPersonFaces(rows)
        }
      } catch (e: any) {
        if (!signal.aborted) {
          if (subTab === 'pending') setQueue(q => ({ ...q, drained: false }))
          setError(e.message || '加载失败')
        }
      } finally {
        if (!signal.aborted) setLoadedView(visibleKey)
      }
    }
    void loadData()
    return () => current.abort()
  }, [readerOnly, subTab, personId, offset, pageSize, tier, knownSource, debouncedBgQuery, viewKey, requestKey, visibleKey])

  const notice = loadingTab ? <div className="people-notice" role="status"><RefreshCw size={15} className="animate-spin" />加载中…</div>
    : error ? <div className="people-notice" role="alert">{error}<button className="control" onClick={reload}>重试</button></div> : null
  const locks = React.useRef(new Set<string>())
  const [busyFaceIds, setBusy] = useState(new Set<string>())
  const submittingClusters = busyFaceIds
  const busyPerson = busyFaceIds.has('person')
  const refreshReview = React.useCallback(async () => {
    setSelected([])
    await onPeopleUpdated()
    reload()
  }, [onPeopleUpdated])
  const run = React.useCallback(async (key: string, action: () => Promise<void>) => {
    if (locks.current.has(key)) return
    locks.current.add(key)
    setBusy(new Set(locks.current))
    try { await action() } catch (e: any) {
      if (e.name !== 'AbortError') onToast(await reviewFailure(e, refreshReview))
    }
    finally {
      locks.current.delete(key)
      setBusy(new Set(locks.current))
    }
  }, [onToast, refreshReview])
  const chooseTier = (value: typeof tier) => {
    setTier(value)
    setPages(prev => ({ ...prev, clusters: 0 }))
    setSelected([])
  }
  const review = (action: () => Promise<unknown>) => run('review', async () => {
    await action()
    setSelected([])
    await onPeopleUpdated()
    reload()
  })
  const handleRetrain = async () => {
    if (structuralDisabled || retraining || learning) return
    setRetraining(true)
    try {
      await api.retrainFaces({ background: true })
      await onPeopleUpdated()
    } catch (e: any) { onToast(e.message) }
    finally { setRetraining(false) }
  }

  const expand = (cl: ClusterOut) => run('cluster:' + cl.cluster_id, async () => {
    const signal = controller.current?.signal
    const [full] = await api.listClusters(1, 1, 0, 48, signal, cl.cluster_id)
    if (signal?.aborted) return
    if (!full || full.cluster_id !== cl.cluster_id || !cl.sample_faces.every((f, i) => full.sample_faces[i]?.id === f.id)) {
      reload()
      return onToast('聚类已变化，请重新核对')
    }
    setClusters(rows => rows.map(row => row === cl ? full : row))
  })

  const toggleExcludeInCluster = (clusterId: number, faceId: string) => {
    setExcludedByCluster((prev) => {
      const next = new Set(prev[clusterId] || [])
      if (next.has(faceId)) next.delete(faceId)
      else next.add(faceId)
      return { ...prev, [clusterId]: next }
    })
  }

  const submitClusterName = async (clusterId: number) => {
    if (reviewDisabled) return
    const name = (clusterNames[clusterId] || '').trim()
    if (!name) return onToast('请先输入人物姓名')
    const role = existingRoles.get(name) || category(clusterRoles[clusterId] || '')
    const group = clusters.find(c => c.cluster_id === clusterId)
    if (!group) return
    const pass = namedGroups.current
    const visible = group.sample_faces.map(f => f.id)
    const excluded = visible.filter(id => excludedByCluster[clusterId]?.has(id))
    if (visible.length - excluded.length <= 0) return onToast('请至少保留一张人脸')
    setSelected([])
    const res = await api.nameCluster(clusterId, name, role, excluded, visible, true)
    pass.add(clusterId)
    setClusters(rows => rows.filter(c => c.cluster_id !== clusterId))
    const clear = <T,>(prev: Record<number, T>) => {
      const next = { ...prev }
      delete next[clusterId]
      return next
    }
    setClusterNames(clear)
    setClusterRoles(clear)
    setExcludedByCluster(clear)
    await onPeopleUpdated()
    onToast(
      `已归类到「${name}」的照片有 ${res.assigned} 张，已排除 ${res.excluded_as_hard_negatives || 0} 张`
    )
  }

  const [deleting, setDeleting] = useState(false)
  const [checked, setChecked] = useState<string[]>([])
  useEffect(() => setChecked([]), [viewKey])
  useEffect(() => {
    const valid = new Set(pending.map(pendingId))
    setChecked(prev => {
      const next = prev.filter(id => valid.has(id))
      return next.length === prev.length ? prev : next
    })
  }, [pending])
  useEffect(() => setCheckedKnown([]), [viewKey])
  useEffect(() => {
    const valid = new Set(personFaces.map(f => f.id))
    setCheckedKnown(prev => {
      const next = prev.filter(id => valid.has(id))
      return next.length === prev.length ? prev : next
    })
  }, [personFaces])
  const removePending = React.useCallback((item: PendingItem) => {
    pendingMutation.current++
    const key = pendingId(item)
    setQueue(previous => {
      const index = previous.items.findIndex(row => pendingId(row) === key)
      if (index < 0) return previous
      const items = previous.items.filter((_, i) => i !== index)
      const neighbour = items[index] ?? items[index - 1]
      const active = previous.active === key ? (neighbour ? pendingId(neighbour) : null) : previous.active
      return { ...previous, items, active, drained: !items.length }
    })
    setReassignInputs(prev => {
      if (!(key in prev)) return prev
      const next = { ...prev }
      delete next[key]
      return next
    })
  }, [])
  useEffect(() => {
    if (queue.drained && queue.view === viewKey) reload()
  }, [queue.drained, queue.view, viewKey])
  React.useLayoutEffect(() => {
    if (!loadingTab) activeCard.current?.scrollIntoView({ block: 'nearest' })
  }, [pending, activePending, loadingTab])

  const batch = (action: 'confirm' | 'reject') => run('batch', async () => {
    if (reviewDisabled) return
    const items = pending.filter(i => checked.includes(pendingId(i))).map(i => ({ face: i.face, person_id: i.suggested_person.id }))
    if (!items.length) return
    await api.batchFaceAction(action, items)
    setChecked([])
    await onPeopleUpdated()
    reload()
  })

  const batchKnown = (action: 'reject' | 'background') => {
    if (reviewDisabled || !selectedPerson || !checkedKnown.length) return
    return run('batch-known', async () => {
      const items = personFaces.filter(f => checkedKnown.includes(f.id)).map(face => ({ face, person_id: action === 'reject' ? selectedPerson.id : undefined }))
      if (!items.length) return
      await api.batchFaceAction(action, items)
      const count = items.length
      setCheckedKnown([])
      await onPeopleUpdated()
      reload()
      onToast(action === 'reject' ? `已批量剔除 ${count} 张误判人脸` : `已批量将 ${count} 张人脸标为路人`)
    })
  }

  const markPasserby = React.useCallback((face: FaceBox, pendingItem?: PendingItem, fromKnown = false) => run(face.id, async () => {
    if (reviewDisabled) return
    const edit = await api.toggleFaceBackground(face)
    if (pendingItem) {
      removePending(pendingItem)
      await onPeopleUpdated()
    } else if (fromKnown) {
      let emptied = false
      setPersonFaces(rows => {
        const next = rows.filter(r => r.id !== face.id)
        emptied = rows.length > 0 && next.length === 0
        return next
      })
      await onPeopleUpdated()
      if (emptied && (knownTotal > 1 || page > 0)) reload()
    } else {
      await refreshReview()
    }
    onToast('已标为路人', undoFaceAction(edit, refreshReview))
  }), [run, reviewDisabled, removePending, onPeopleUpdated, refreshReview, onToast, knownTotal, page])

  const passer = (face: FaceBox, pendingItem?: PendingItem, fromKnown = false) => (
    <button
      type="button"
      className="passer"
      title={reviewTip}
      disabled={
        reviewDisabled
        || busyFaceIds.has(face.id)
        || busyFaceIds.has('batch')
        || (fromKnown && (busyFaceIds.has('batch-known') || busyPerson))
      }
      onClick={() => void markPasserby(face, pendingItem, fromKnown)}
    >
      标为路人
    </button>
  )

  const confirmPending = React.useCallback(async (item: PendingItem) => {
    if (reviewDisabled) return
    const edit = await api.assignFace(item.face, { person_id: item.suggested_person.id })
    removePending(item)
    await onPeopleUpdated()
    onToast(`已确认「${item.suggested_person.name}」，正样本已入库`, undoFaceAction(edit, refreshReview))
  }, [reviewDisabled, onPeopleUpdated, onToast, refreshReview, removePending])

  const rejectPending = React.useCallback(async (item: PendingItem) => {
    if (reviewDisabled) return
    const edit = await api.rejectFace(item.face, item.suggested_person.id)
    removePending(item)
    await onPeopleUpdated()
    onToast(`已剔除「${item.suggested_person.name}」的误判建议`, undoFaceAction(edit, refreshReview))
  }, [reviewDisabled, onPeopleUpdated, onToast, refreshReview, removePending])

  const reassignPending = async (item: PendingItem) => {
    if (reviewDisabled) return
    const targetName = (reassignInputs[pendingId(item)] || '').trim()
    if (!targetName) return onToast('请输入或选择目标人物姓名')
    const edit = await api.assignFace(item.face, { person_name: targetName })
    removePending(item)
    await onPeopleUpdated()
    onToast(`已改归到「${targetName}」`, undoFaceAction(edit, refreshReview))
  }

  // Keyboard shortcuts for rapid pending review: Y confirm, N reject, B passerby, Left/Right focus card
  React.useLayoutEffect(() => {
    if (reviewDisabled || subTab !== 'pending' || !pending.length || loadingTab || error) return
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null
      const tag = target?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target?.isContentEditable) return
      if (e.metaKey || e.ctrlKey || e.altKey || e.repeat || e.isComposing || e.defaultPrevented || locks.current.size) return
      if (document.querySelector('dialog[open], .nas-viewer')) return
      const index = pending.findIndex(row => pendingId(row) === activePending)
      const item = pending[index]
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        e.preventDefault()
        const next = e.key === 'ArrowLeft'
          ? (index < 0 ? pending.length - 1 : Math.max(0, index - 1))
          : Math.min(pending.length - 1, index + 1)
        setQueue(q => ({ ...q, active: pendingId(pending[next]) }))
      } else if (item && (e.key === 'y' || e.key === 'Y')) {
        e.preventDefault()
        void run(item.face.id, () => confirmPending(item))
      } else if (item && (e.key === 'n' || e.key === 'N')) {
        e.preventDefault()
        void run(item.face.id, () => rejectPending(item))
      } else if (item && (e.key === 'b' || e.key === 'B')) {
        e.preventDefault()
        void markPasserby(item.face, item)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [reviewDisabled, subTab, pending, activePending, loadingTab, error, run, confirmPending, rejectPending, markPasserby])

  const openPerson = (p: PersonOut) => {
    if (p.id !== personId) {
      setPages(prev => ({ ...prev, known: 0 }))
      setPersonFaces([])
      setKnownSource('')
      setCheckedKnown([])
      setMergeTargetName('')
      setConfirmingMerge(false)
      setDeleting(false)
      setModalError('')
      setPersonId(p.id)
    }
  }

  const rejectFromKnown = async (face: FaceBox) => {
    if (reviewDisabled || !selectedPerson) return
    const edit = await api.rejectFace(face, selectedPerson.id)
    let emptied = false
    setPersonFaces(rows => {
      const next = rows.filter(r => r.id !== face.id)
      emptied = rows.length > 0 && next.length === 0
      return next
    })
    await onPeopleUpdated()
    if (emptied && (knownTotal > 1 || page > 0)) reload()
    onToast(`已从「${selectedPerson.name}」中剔除误判照片`, undoFaceAction(edit, refreshReview))
  }

  const mergeTarget = selectedPerson
    ? persons.find(x => x.id !== selectedPerson.id && x.name === mergeTargetName.trim())
    : undefined

  return (
    <div className="people-view">
      <div className="people-head">
        <div className="page-heading">
          <div>
            <h1>人物</h1>
            <div className="page-meta">
              <span>{persons.length} 位人物</span>
              {!readerOnly && <>
                {learning && <span role="status">后台自动归类中…</span>}
                <span>{stats.fg_faces} 张人脸</span>
                <span>自动归类 {stats.auto_faces}</span>
                <span>忽略背景 {stats.bg_faces}</span>
              </>}
            </div>
          </div>
          {!readerOnly && (
            <button
              disabled={retraining || learning || structuralDisabled}
              title={structuralTip}
              className="control subtle"
              onClick={handleRetrain}
            >
              <RefreshCw size={15} className={retraining ? 'animate-spin' : ''} />
              {retraining ? '正在重新归类…' : '重新训练并归类'}
            </button>
          )}
        </div>
        {!readerOnly && (blockReview || blockStructural) && (
          <div role="status" className="text-xs text-blue-800 bg-blue-50 border border-blue-100 rounded-lg px-3 py-1.5 mb-2">
            {blockReview
              ? '后台同步或修复任务进行中，暂不可修改人物标注。'
              : '后台导入或识别进行中：可继续单张核对、命名与改名；删除、合并与重新归类将在任务完成后可用。'}
          </div>
        )}
        {!readerOnly && (
          <div className="category-tabs" aria-label="人物分类" role="group">
            <button onClick={() => setSubTab('wall')} aria-pressed={subTab === 'wall'}>人物墙<span>{persons.length}</span></button>
            <button onClick={() => setSubTab('clusters')} aria-pressed={subTab === 'clusters'}>待命名<span>{stats.cluster_count}</span></button>
            <button onClick={() => setSubTab('pending')} aria-pressed={subTab === 'pending'}>待确认<span>{stats.pending_faces}</span></button>
            <button onClick={() => setSubTab('known')} aria-pressed={subTab === 'known'}>核对与纠错<span>{persons.length}</span></button>
            <button onClick={() => setSubTab('background')} aria-pressed={subTab === 'background'}>已隐藏路人<span>{stats.bg_faces}</span></button>
          </div>
        )}
        {!readerOnly && subTab === 'clusters' && <div className="review-tabs">
          <button aria-pressed={tier === 'frequent'} onClick={() => chooseTier('frequent')}>高频未知人物 <b>{stats.frequent_cluster_count}</b></button>
          <button aria-pressed={tier === 'merge'} onClick={() => chooseTier('merge')}>疑似同人合并</button>
          <button aria-pressed={tier === 'singletons'} onClick={() => chooseTier('singletons')}>单脸收件箱 <b>{stats.singleton_cluster_count}</b></button>
        </div>}
        {!readerOnly && lastPage > 0 && <div className="flex items-center justify-end py-2 gap-3 text-sm">
          <button className="control" disabled={!page} onClick={() => setPages({ ...pages, [subTab]: page - 1 })}>上一页</button>
          <span>{page + 1} / {lastPage + 1}</span>
          <button className="control" disabled={page >= lastPage} onClick={() => setPages({ ...pages, [subTab]: page + 1 })}>下一页</button>
        </div>}
      </div>

      {(readerOnly || subTab === 'wall') && (
        <div className="people-scroll pt-5">
          {(persons.length > 0 || search) && searchBox}
          {persons.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm space-y-3">
              <div>{readerOnly ? '同步索引后，这里会展示已分类的人物头像墙。' : '尚未命名任何人物，请切换到「待命名」快速打标签。'}</div>
              {!readerOnly && stats.cluster_count > 0 && (
                <button className="control primary mx-auto" onClick={() => setSubTab('clusters')}>
                  前往待命名 ({stats.cluster_count} 组)
                </button>
              )}
            </div>
          ) : (
            <div className="people-wall">
              {matches.map((p) => (
                <div key={p.id} className="person-wall-card">
                  <button
                    type="button"
                    className="person-wall-open"
                    onClick={() => onViewPersonPhotos(p.id)}
                    title={`查看「${p.name}」的全部 ${p.photo_count} 张照片`}
                  >
                    <div className="person-avatar">
                      {p.cover_url ? (
                        <img src={p.cover_url} alt={p.name} loading="lazy" decoding="async" />
                      ) : (
                        <span>{p.name[0]}</span>
                      )}
                    </div>
                    <strong className="truncate">{p.name}</strong>
                    <small className="truncate">
                      {p.role_tag ? `${p.role_tag} · ` : ''}{p.photo_count} 张照片
                    </small>
                  </button>
                  {!readerOnly && (
                    <button
                      type="button"
                      className="person-wall-audit"
                      title={`核对或剔除「${p.name}」的人脸`}
                      aria-label={`核对 ${p.name}`}
                      onClick={(e) => {
                        e.stopPropagation()
                        openPerson(p)
                        setSubTab('known')
                      }}
                    >
                      <SlidersHorizontal size={13} />
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {!readerOnly && subTab === 'clusters' && (
        <div className="people-scroll">
          {tier === 'merge' && (notice || (pairs.length === 0 ? <p className="face-hint">暂无疑似同人分组</p> :
            pairs.map(({ cluster_a: a, cluster_b: b, similarity }) =>
              <div className="cluster my-3" key={a.rep_face_id + ':' + b.rep_face_id}>
                <strong className="text-blue-700 bg-blue-50 rounded-full px-3 py-1">相似度 {(similarity * 100).toFixed(1)}%</strong>
                <div className="grid grid-cols-2 gap-4 my-3">
                  {[a, b].map(c => <div key={c.cluster_id}>
                    <p className="text-sm mb-2">第 {c.cluster_id} 组 · {c.face_count} 张人脸 · {c.photo_count} 张照片 · {c.date_span}</p>
                    <div className="flex flex-wrap gap-1">{c.sample_faces.map(f =>
                      <button key={f.id} type="button" aria-label="预览原片" onClick={() => onPreviewPhotoId(f.photo_id)}>
                        <img className="w-16 h-16 object-cover rounded-lg" src={f.crop_url} alt="" loading="lazy" decoding="async" />
                      </button>)}</div>
                  </div>)}
                </div>
                <form className="cluster-form" onSubmit={e => {
                  e.preventDefault()
                  if (structuralDisabled || !!busyFaceIds.size) return
                  const name = String(new FormData(e.currentTarget).get('person')).trim()
                  if (name) review(() => api.mergeClusters(a.cluster_id, b.cluster_id, name))
                }}>
                  <button
                    type="button"
                    className="control"
                    disabled={structuralDisabled || !!busyFaceIds.size}
                    title={structuralTip}
                    onClick={() => review(() => api.mergeClusters(a.cluster_id, b.cluster_id))}
                  >
                    合并为一组
                  </button>
                  <input name="person" required disabled={structuralDisabled || !!busyFaceIds.size} list="known-persons-list" placeholder="输入姓名" />
                  <button className="control primary" disabled={structuralDisabled || !!busyFaceIds.size} title={structuralTip}>合并并命名</button>
                  <button
                    type="button"
                    className="control"
                    disabled={reviewDisabled || !!busyFaceIds.size}
                    title={reviewTip}
                    onClick={() => review(() => api.rejectMerge(a.rep_face_id, b.rep_face_id))}
                  >
                    不是同人
                  </button>
                </form>
              </div>)))}
          {tier !== 'merge' && <>
          {tier === 'singletons' && !!clusters.length && !notice && <div className="flex gap-4 items-center my-3">
            <label><input type="checkbox" checked={selected.length === clusters.length} onChange={e => setSelected(e.target.checked ? clusters.map(c => c.cluster_id) : [])} /> 全选当前页</label>
            <button
              className="control"
              disabled={structuralDisabled || !selected.length || !!busyFaceIds.size}
              title={structuralTip}
              onClick={() => review(() => api.dismissClusters(selected))}
            >
              批量标为路人 ({selected.length})
            </button>
          </div>}
          {!!clusters.length && <p className="face-hint">点选分错的人脸将其排除，再输入姓名。选择已有姓名可以归到同一人。</p>}
          {!notice && !!namedGroups.current.size && total > 0 && (
            <button className="control subtle" disabled={!!busyFaceIds.size} onClick={() => {
              namedGroups.current.clear()
              reload()
            }}>刷新待命名列表，查看剩余人脸</button>
          )}
          {notice || (clusters.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm">
              {namedGroups.current.size && total > 0 ? '本页已核对完毕' : tier === 'frequent' && stats.singleton_cluster_count > 0 ?
                <button className="control" onClick={() => chooseTier('singletons')}>暂无高频未知人物，前往单脸收件箱</button> : '暂无待命名的人脸'}
            </div>
          ) : (
            <div className="cluster-grid">
              {clusters.map((cl) => {
                const exSet = new Set(cl.sample_faces.filter(f => excludedByCluster[cl.cluster_id]?.has(f.id)).map(f => f.id))
                const key = 'cluster:' + cl.cluster_id
                const busy = submittingClusters.has(key)
                const anySampleBusy = cl.sample_faces.some(f => busyFaceIds.has(f.id))
                const keepCount = cl.sample_faces.length - exSet.size
                const confirmDisabled = reviewDisabled || busy || busyFaceIds.has('review') || anySampleBusy || keepCount <= 0
                const dismissDisabled = structuralDisabled || busy || busyFaceIds.has('review') || anySampleBusy
                const submit = () => run(key, () => submitClusterName(cl.cluster_id))
                const remainingCount = cl.face_count - cl.sample_faces.length
                const knownCategory = existingRoles.get(clusterNames[cl.cluster_id]?.trim())
                return (
                  <fieldset disabled={busy || busyFaceIds.has('review')} key={cl.cluster_id} className="cluster">
                    <div className="cluster-head">
                      <div className="flex items-center gap-2 flex-wrap">
                        {tier === 'singletons' && <>
                          <input type="checkbox" aria-label="选择分组" checked={selected.includes(cl.cluster_id)}
                            onChange={e => setSelected(e.target.checked ? [...selected, cl.cluster_id] : selected.filter(id => id !== cl.cluster_id))} />
                          <button
                            type="button"
                            className="control"
                            disabled={dismissDisabled}
                            title={structuralTip}
                            onClick={() => review(() => api.dismissClusters([cl.cluster_id]))}
                          >
                            标为路人
                          </button>
                        </>}
                        <span className="font-semibold text-base">第 {cl.cluster_id} 组</span>
                        <span className="text-xs text-gray-500">
                          共 {cl.face_count} 张人脸 · {cl.photo_count} 张照片 · {cl.date_span || '日期未知'} {exSet.size > 0 && <b className="text-red-700">· 已排除 {exSet.size} 张</b>}
                        </span>
                        {tier === 'frequent' && (
                          <button
                            type="button"
                            className="passer ml-1"
                            disabled={dismissDisabled}
                            title={structuralTip || '将该组全部人脸标为路人，可在「已隐藏路人」中恢复'}
                            onClick={() => {
                              if (cl.face_count >= 6 && !window.confirm(`确认将第 ${cl.cluster_id} 组的 ${cl.face_count} 张人脸整组标为路人？之后可在「已隐藏路人」中恢复。`)) return
                              void review(async () => {
                                await api.dismissClusters([cl.cluster_id])
                                onToast(`已将第 ${cl.cluster_id} 组（${cl.face_count} 张人脸）标为路人`, {
                                  label: '前往已隐藏路人',
                                  onClick: () => setSubTab('background'),
                                })
                              })
                            }}
                          >
                            整组标为路人
                          </button>
                        )}
                      </div>

                      <div className="cluster-form" onKeyDown={e => {
                        if (e.target instanceof HTMLInputElement && e.key === 'Enter' && !e.nativeEvent.isComposing) {
                          e.preventDefault()
                          if (!e.repeat && !confirmDisabled) void submit()
                        }
                      }}>
                        <input
                          list="known-persons-list"
                          disabled={reviewDisabled}
                          value={clusterNames[cl.cluster_id] || ''}
                          onChange={(e) => setClusterNames((p) => ({ ...p, [cl.cluster_id]: e.target.value }))}
                          placeholder="输入或选择姓名" aria-label="人物姓名"
                          className="bg-white border border-gray-200 rounded-lg px-2.5 py-1 text-xs text-gray-900 w-44"
                        />
                        <input
                          list="person-category-list"
                          disabled={reviewDisabled}
                          value={knownCategory || clusterRoles[cl.cluster_id] || ''}
                          readOnly={!!knownCategory}
                          title={knownCategory ? '已有分类，请在人物列表中移动' : '输入或选择分类，留空即未分类'}
                          onChange={(e) => setClusterRoles((p) => ({ ...p, [cl.cluster_id]: e.target.value }))}
                          placeholder="未分类" aria-label="人物分类"
                          className="bg-white border border-gray-200 rounded-lg px-2.5 py-1 text-xs text-gray-900 w-32"
                        />
                        <button
                          disabled={confirmDisabled}
                          title={reviewTip || (keepCount <= 0 ? '请至少保留一张人脸' : undefined)}
                          aria-busy={busy}
                          onClick={submit}
                          className="px-3 py-1 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold text-xs whitespace-nowrap"
                        >
                          {busy ? '保存中…' : `确认 ${keepCount} 张`}
                        </button>
                      </div>
                    </div>

                    {remainingCount > 0 && (
                      <p className="text-xs text-blue-700 bg-blue-50/70 rounded-lg px-3 py-1.5 mt-2">
                        仅确认已查看的样本。其余 {remainingCount} 张将由系统继续匹配，可刷新列表核对。
                      </p>
                    )}

                    <div className="cluster-samples">
                      {cl.sample_faces.map((f) => {
                        const excluded = exSet.has(f.id)
                        return (
                          <div key={f.id}>
                            <button type="button" onClick={() => onPreviewPhotoId(f.photo_id)} aria-label="预览原片">
                              <img src={f.crop_url} alt="" loading="lazy" decoding="async" />
                            </button>
                            {passer(f)}
                            <button type="button" className="passer"
                              disabled={reviewDisabled || busyFaceIds.has(f.id)}
                              onClick={() => toggleExcludeInCluster(cl.cluster_id, f.id)}
                              title={excluded ? '恢复这张人脸' : '排除这张人脸'} aria-pressed={excluded}>
                              {excluded ? '恢复' : '排除'}
                            </button>
                          </div>
                        )
                      })}
                    </div>
                    {cl.face_count > cl.sample_faces.length && cl.sample_faces.length < 48 &&
                      <button className="control subtle mt-2" onClick={() => expand(cl)}>展开更多 (最多 48 张)</button>}
                  </fieldset>
                )
              })}
            </div>
          ))}
          </>}
        </div>
      )}

      {/* Tab 2: Medium-Confidence Pending Triage Queue */}
      {!readerOnly && subTab === 'pending' && (
        <div className="people-scroll pt-5">
          {notice || (pending.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm">
              没有待确认的人脸。
            </div>
          ) : (
            <div className="pending-grid" aria-busy={!!busyFaceIds.size}>
              <div className="c-tools col-span-full justify-between">
                <div className="flex items-center gap-2 flex-wrap">
                  <button onClick={() => setChecked(checked.length === pending.length ? [] : pending.map(pendingId))}>全选本页</button>
                  <button disabled={reviewDisabled || !checked.length || !!busyFaceIds.size} title={reviewTip} onClick={() => batch('confirm')}>批量确认 ({checked.length})</button>
                  <button disabled={reviewDisabled || !checked.length || !!busyFaceIds.size} title={reviewTip} onClick={() => batch('reject')}>批量剔除 ({checked.length})</button>
                </div>
                <span className="text-xs text-gray-500 bg-gray-100 px-2.5 py-1 rounded-lg">
                  {activePending ? '快捷键：Y 确认 · N 剔除 · B 路人 · ←/→ 切换' : '建议已更新，请点选人脸或按 ←/→ 继续核对'}
                </span>
              </div>
              {pending.map(item => (
                <div
                  key={pendingId(item)}
                  ref={pendingId(item) === activePending ? activeCard : undefined}
                  onClick={() => setQueue(q => ({ ...q, active: pendingId(item) }))}
                  className={`bg-white border rounded-xl p-4 space-y-3 transition ${
                    pendingId(item) === activePending ? 'pending-card-active border-blue-400 ring-2 ring-blue-100' : 'border-gray-200'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <input aria-label={'选择 ' + item.photo_file_name} type="checkbox" checked={checked.includes(pendingId(item))}
                      onChange={e => setChecked(e.target.checked ? [...checked, pendingId(item)] : checked.filter(id => id !== pendingId(item)))} />
                    {passer(item.face, item)}
                    <span className="text-gray-500 truncate">{item.photo_batch} · {item.photo_file_name}</span>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {onRevealPhoto && (
                        <button
                          type="button"
                          onClick={() => onRevealPhoto(item.face.photo_id, item.photo_file_name)}
                          title="在文件夹中定位原图"
                          className="p-1 rounded hover:bg-gray-100 text-gray-500 hover:text-blue-700"
                        >
                          <FolderOpen size={13} />
                        </button>
                      )}
                      <span className="text-gray-500">
                        置信度 {Math.round(item.face.confidence * 100)}%
                      </span>
                    </div>
                  </div>

                  <div className="flex items-center justify-center gap-4 py-1">
                    <div className="text-center">
                      <button aria-label="预览原片" onClick={() => onPreviewPhotoId(item.face.photo_id)}>
                        <img src={item.face.crop_url} alt="" loading="lazy" decoding="async" className="w-20 h-20 rounded-xl object-cover border-2 border-amber-200" />
                      </button>
                      <div className="text-xs text-gray-500 mt-1">待确认</div>
                    </div>
                    <div className="text-gray-500 text-lg">≈</div>
                    <div className="text-center">
                      {item.suggested_person.cover_url ? (
                        <img src={item.suggested_person.cover_url} alt="" loading="lazy" decoding="async" className="w-20 h-20 rounded-xl object-cover border-2 border-blue-200" />
                      ) : (
                        <div className="w-20 h-20 rounded-xl bg-gray-100 flex items-center justify-center text-xl">{item.suggested_person.name[0]}</div>
                      )}
                      <div className="text-xs font-semibold text-blue-700 mt-1">{item.suggested_person.name}</div>
                    </div>
                  </div>

                  <div className="grid grid-cols-2 gap-2 pt-1">
                    <button
                      disabled={reviewDisabled || busyFaceIds.has(item.face.id) || busyFaceIds.has('batch')}
                      title={reviewTip}
                      aria-busy={busyFaceIds.has(item.face.id)}
                      onClick={() => run(item.face.id, () => confirmPending(item))}
                      className="py-1.5 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold text-xs flex items-center justify-center gap-1"
                    >
                      <Check size={14} /> 是此人
                    </button>
                    <button
                      disabled={reviewDisabled || busyFaceIds.has(item.face.id) || busyFaceIds.has('batch')}
                      title={reviewTip}
                      aria-busy={busyFaceIds.has(item.face.id)}
                      onClick={() => run(item.face.id, () => rejectPending(item))}
                      className="py-1.5 rounded-lg bg-red-50 hover:bg-red-100 text-red-700 border border-red-200 font-medium text-xs flex items-center justify-center gap-1"
                    >
                      <UserX size={14} /> 不是此人
                    </button>
                  </div>

                  <div className="flex gap-1.5 pt-2 border-t border-gray-100">
                    <input
                      list="known-persons-list"
                      disabled={reviewDisabled}
                      value={reassignInputs[pendingId(item)] || ''}
                      onChange={(e) => setReassignInputs((prev) => ({ ...prev, [pendingId(item)]: e.target.value }))}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                          e.preventDefault()
                          if (!e.repeat && !reviewDisabled && !locks.current.has('batch') && (reassignInputs[pendingId(item)] || '').trim()) {
                            void run(item.face.id, () => reassignPending(item))
                          }
                        }
                      }}
                      placeholder="改归他人：输入或选择姓名…"
                      aria-label={'改归他人 ' + item.photo_file_name}
                      className="flex-1 min-w-0 px-2.5 py-1 text-xs border border-gray-200 rounded-lg bg-gray-50 focus:bg-white"
                    />
                    <button
                      type="button"
                      disabled={reviewDisabled || busyFaceIds.has(item.face.id) || busyFaceIds.has('batch') || !(reassignInputs[pendingId(item)] || '').trim()}
                      title={reviewTip}
                      onClick={() => void run(item.face.id, () => reassignPending(item))}
                      className="px-2.5 py-1 rounded-lg bg-gray-100 hover:bg-blue-50 hover:text-blue-700 text-gray-700 text-xs font-medium shrink-0"
                    >
                      改归他人
                    </button>
                  </div>
                </div>
              ))}
            </div>
          ))}
        </div>
      )}

      {/* Tab 3: Known Persons Audit & Mistake Rejection */}
      {!readerOnly && subTab === 'known' && (
        <div className="flex-1 flex min-h-0 overflow-hidden">
          {/* Person List */}
          <div className="known-list">
            {searchBox}
            {persons.length === 0 ? (
              <div className="text-xs text-gray-500 p-4 text-center">暂无已知人物，请先在「待命名」中添加姓名。</div>
            ) : (
              matches.map((p) => (
                <button
                  key={p.id}
                  onClick={() => openPerson(p)}
                  className={`w-full flex items-center gap-3 p-2.5 rounded-xl border transition text-left ${
                    selectedPerson?.id === p.id
                      ? 'bg-blue-50 border-transparent'
                      : 'bg-white border-transparent hover:bg-gray-100'
                  }`}
                >
                  {p.cover_url ? (
                    <img src={p.cover_url} alt={p.name} loading="lazy" decoding="async" className="w-11 h-11 rounded-full object-cover shrink-0" />
                  ) : (
                    <div className="w-11 h-11 rounded-full bg-gray-100 flex items-center justify-center font-semibold">{p.name[0]}</div>
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="font-semibold text-sm text-gray-900 truncate">{p.name}</div>
                    <div className="text-xs text-gray-500">
                      {p.role_tag ? `${p.role_tag} · ` : ''}{p.photo_count} 张照 · 确认 {p.confirmed_count} / 剔除 {p.rejected_count}
                    </div>
                  </div>
                </button>
              ))
            )}
          </div>

          {/* Selected Person Detail & Face Audit */}
          <div className="flex-1 overflow-y-auto p-5">
            {!selectedPerson ? (
              <div className="h-full flex items-center justify-center text-sm text-gray-500">
                在左侧选择人物，核对人脸或查看相关照片。
              </div>
            ) : (
              <div className="space-y-4">
                <div className="flex items-center justify-between flex-wrap gap-3 pb-4 border-b border-gray-200">
                  <div className="flex items-center gap-3">
                    {selectedPerson.cover_url && (
                      <img src={selectedPerson.cover_url} alt="" loading="lazy" decoding="async" className="w-14 h-14 rounded-full object-cover border-2 border-blue-200" />
                    )}
                    <div>
                      <h2 className="text-lg font-semibold text-gray-900 flex items-center gap-2">
                        {selectedPerson.name}
                        {selectedPerson.role_tag && (
                          <span className="px-2 py-0.5 rounded-full bg-gray-100 text-xs text-gray-700 font-normal">
                            {selectedPerson.role_tag}
                          </span>
                        )}
                      </h2>
                      <div className="text-xs text-gray-500">
                        共 {selectedPerson.photo_count} 张照片 · 已确认正样本 {selectedPerson.confirmed_count} · 已学习硬负样本 {selectedPerson.rejected_count}
                      </div>
                    </div>
                  </div>

                  <div className="flex items-center gap-2 flex-wrap">
                    <button
                      onClick={() => onViewPersonPhotos(selectedPerson.id)}
                      className="px-3.5 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold text-xs flex items-center gap-1"
                    >
                      <Search size={13} /> 在图库中查看 TA 的全部照片
                    </button>
                    {persons.length > 1 && (
                      <div className="flex items-center gap-1">
                        <input
                          list="merge-targets-list"
                          disabled={structuralDisabled}
                          value={mergeTargetName}
                          onChange={(e) => setMergeTargetName(e.target.value)}
                          placeholder="合并到他人（输入姓名）..."
                          aria-label="合并到他人"
                          className="bg-white border border-gray-200 rounded-lg px-2.5 py-1.5 text-xs w-44"
                        />
                        <datalist id="merge-targets-list">
                          {persons.filter((x) => x.id !== selectedPerson.id).map((x) => (
                            <option key={x.id} value={x.name} />
                          ))}
                        </datalist>
                        {mergeTarget && (
                          <button
                            type="button"
                            disabled={busyPerson || structuralDisabled}
                            title={structuralTip}
                            onClick={() => { setModalError(''); setConfirmingMerge(true) }}
                            className="px-2.5 py-1.5 rounded-lg bg-blue-50 hover:bg-blue-100 text-blue-700 text-xs font-medium flex items-center gap-1"
                          >
                            <GitMerge size={12} /> 合并
                          </button>
                        )}
                      </div>
                    )}
                    <button
                      disabled={busyPerson || structuralDisabled}
                      aria-busy={busyPerson}
                      onClick={() => { setModalError(''); setDeleting(true) }}
                      className="p-1.5 rounded-lg bg-red-50 hover:bg-red-100 text-red-700"
                      title={structuralTip || '删除此人物'}
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                </div>

                <div className="text-xs text-gray-500">
                  优先显示把握较低的匹配结果。发现误认时，点击「剔除」或勾选多张批量处理。
                </div>

                <form key={JSON.stringify([personId, selectedPerson.name, selectedPerson.role_tag])} className="person-edit" onSubmit={e => {
                  e.preventDefault()
                  if (reviewDisabled || busyPerson || busyFaceIds.has('batch-known')) return
                  const data = new FormData(e.currentTarget)
                  void run('person', async () => {
                    await api.updatePerson(personId, { name: String(data.get('name')).trim(), role_tag: category(String(data.get('role'))) })
                    await onPeopleUpdated()
                    onToast('人物信息已保存')
                  })
                }}>
                  <input required disabled={reviewDisabled} name="name" aria-label="姓名" defaultValue={selectedPerson.name} />
                  <input disabled={reviewDisabled} name="role" list="person-category-list" aria-label="人物分类" placeholder="未分类" defaultValue={category(selectedPerson.role_tag || '')} />
                  <button
                    className="control"
                    disabled={reviewDisabled || busyPerson || busyFaceIds.has('batch-known')}
                    title={reviewTip}
                    aria-busy={busyPerson}
                  >
                    保存修改
                  </button>
                </form>

                {confirmingMerge && mergeTarget && (
                  <Sheet onClose={() => { if (!busyPerson) { setConfirmingMerge(false); setModalError('') } }}>
                    <div className="confirmation">
                      <h3 id="sheet-title">确认合并人物</h3>
                      <div>
                        <p>确认将「{selectedPerson.name}」合并到「{mergeTarget.name}」？此操作不可撤销。</p>
                        <p>「{selectedPerson.name}」名下的全部照片与样本将归并至「{mergeTarget.name}」。</p>
                        {modalError && <p role="alert" className="text-red-700 text-sm mt-2">{modalError}</p>}
                      </div>
                      <footer className="flex justify-end gap-2">
                        <button type="button" disabled={busyPerson} onClick={() => { setConfirmingMerge(false); setModalError('') }}>取消</button>
                        <button
                          type="button"
                          disabled={busyPerson || structuralDisabled}
                          onClick={() => run('person', async () => {
                            setModalError('')
                            try {
                              await api.mergePersons(mergeTarget.id, selectedPerson.id, true)
                              setConfirmingMerge(false)
                              setPersonId('')
                              setMergeTargetName('')
                              await onRefresh()
                              onToast(`已将「${selectedPerson.name}」合并到「${mergeTarget.name}」`)
                            } catch (e: any) {
                              setModalError(await reviewFailure(e, refreshReview))
                            }
                          })}
                        >
                          {busyPerson ? '合并中…' : '确认合并'}
                        </button>
                      </footer>
                    </div>
                  </Sheet>
                )}

                {deleting && (
                  <Sheet onClose={() => { if (!busyPerson) { setDeleting(false); setModalError('') } }}>
                    <div className="confirmation">
                      <h3 id="sheet-title">删除人物「{selectedPerson.name}」？</h3>
                      <div>
                        <p>其名下人脸将回到未分类聚类池。原片不受影响。</p>
                        {modalError && <p role="alert" className="text-red-700 text-sm mt-2">{modalError}</p>}
                      </div>
                      <footer className="flex justify-end gap-2">
                        <button type="button" disabled={busyPerson} onClick={() => { setDeleting(false); setModalError('') }}>取消</button>
                        <button
                          type="button"
                          className="!bg-red-600 hover:!bg-red-700 !text-white"
                          disabled={busyPerson || structuralDisabled}
                          onClick={() => run('person', async () => {
                            setModalError('')
                            try {
                              await api.deletePerson(selectedPerson.id, true)
                              setDeleting(false)
                              setPersonId('')
                              await onRefresh()
                              onToast(`已删除人物「${selectedPerson.name}」`)
                            } catch (e: any) {
                              setModalError(await reviewFailure(e, refreshReview))
                            }
                          })}
                        >
                          {busyPerson ? '删除中…' : '确认删除'}
                        </button>
                      </footer>
                    </div>
                  </Sheet>
                )}

                <div className="flex items-center justify-between flex-wrap gap-2">
                  <div className="c-tools !my-0" role="group" aria-label="人脸来源筛选">
                    {([['', '全部'], ['auto', '仅看自动归类'], ['manual', '人工确认']] as const).map(([val, label]) => (
                      <button
                        key={val || 'all'}
                        type="button"
                        aria-pressed={knownSource === val}
                        onClick={() => {
                          setKnownSource(val)
                          setPages(prev => ({ ...prev, known: 0 }))
                        }}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                  {personFaces.length > 0 && (
                    <div className="c-tools !my-0">
                      <button
                        type="button"
                        onClick={() => setCheckedKnown(checkedKnown.length === personFaces.length ? [] : personFaces.map(f => f.id))}
                      >
                        {checkedKnown.length === personFaces.length ? '取消全选' : '全选本页'}
                      </button>
                      <button
                        type="button"
                        disabled={reviewDisabled || !checkedKnown.length || !!busyFaceIds.size}
                        title={reviewTip}
                        onClick={() => void batchKnown('reject')}
                      >
                        批量剔除误判 ({checkedKnown.length})
                      </button>
                      <button
                        type="button"
                        disabled={reviewDisabled || !checkedKnown.length || !!busyFaceIds.size}
                        title={reviewTip}
                        onClick={() => void batchKnown('background')}
                      >
                        批量标为路人 ({checkedKnown.length})
                      </button>
                    </div>
                  )}
                </div>

                {selectedPerson.cover_locked && <small className="text-blue-600">已固定封面</small>}
                {notice || (personFaces.length === 0 ? (
                  <div className="text-center py-12 text-gray-500 text-sm">当前筛选下暂无人脸记录。</div>
                ) : (
                  <div className="known-grid">
                    {personFaces.map((f) => {
                      const faceLocked = reviewDisabled || busyFaceIds.has(f.id) || busyFaceIds.has('batch-known') || busyPerson
                      return (
                        <div key={f.id} className={`group bg-white border rounded-xl overflow-hidden ${checkedKnown.includes(f.id) ? 'border-blue-500 ring-2 ring-blue-100' : 'border-gray-200'}`}>
                          <div className="c-tools">
                            <input
                              type="checkbox"
                              disabled={faceLocked}
                              aria-label={'选择人脸 ' + (f.photo_file_name || f.id)}
                              checked={checkedKnown.includes(f.id)}
                              onChange={(e) => setCheckedKnown(e.target.checked ? [...checkedKnown, f.id] : checkedKnown.filter(id => id !== f.id))}
                            />
                            {passer(f, undefined, true)}
                            <button
                              disabled={faceLocked}
                              title={reviewTip}
                              onClick={() => run('person', async () => {
                                await api.setPersonCover(selectedPerson.id, selectedPerson.cover_locked && selectedPerson.cover_face_id === f.id ? null : f.id)
                                await onPeopleUpdated()
                              })}
                            >
                              {selectedPerson.cover_locked && selectedPerson.cover_face_id === f.id ? '取消固定封面' : '设为封面'}
                            </button>
                          </div>
                          <div className="relative aspect-square bg-gray-100">
                            <button aria-label="预览原片" className="w-full h-full" onClick={() => onPreviewPhotoId(f.photo_id)}>
                              <img src={f.crop_url} loading="lazy" decoding="async" alt="" className="w-full h-full object-cover" />
                            </button>
                            <span
                              className={`absolute top-1 left-1 px-1.5 py-0.5 rounded text-xs font-medium ${
                                f.assignment_source === 'manual'
                                  ? 'bg-blue-600 text-white'
                                  : 'bg-black/60 text-white'
                              }`}
                            >
                              {f.assignment_source === 'manual' ? '人工确认' : `匹配 ${Math.round(f.confidence * 100)}%`}
                            </span>
                            <div className="absolute inset-x-1 bottom-1 flex gap-1 opacity-0 group-hover:opacity-100 transition">
                              {onRevealPhoto && (
                                <button
                                  type="button"
                                  onClick={() => onRevealPhoto(f.photo_id, f.photo_file_name)}
                                  title="在文件夹中定位并选中原图"
                                  className="px-2 py-1 rounded bg-white/95 hover:bg-white text-gray-800 text-xs font-medium flex items-center justify-center"
                                >
                                  <FolderOpen size={12} />
                                </button>
                              )}
                              <button
                                disabled={faceLocked}
                                title={reviewTip}
                                aria-busy={busyFaceIds.has(f.id)}
                                onClick={() => run(f.id, () => rejectFromKnown(f))}
                                className="flex-1 py-1 rounded bg-red-600 hover:bg-red-700 text-white text-xs font-medium flex items-center justify-center gap-1"
                              >
                                <UserX size={12} /> 剔除误判
                              </button>
                            </div>
                          </div>
                          <div className="px-2 py-1.5 text-xs text-gray-500 truncate">
                            {f.photo_batch || f.photo_file_name}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Tab 4: Hidden / Passerby Faces Recovery */}
      {!readerOnly && subTab === 'background' && (
        <div className="people-scroll pt-5">
          <div className="flex items-center justify-between gap-3 mb-4 flex-wrap">
            <input
              type="search"
              className="person-search !mb-0"
              aria-label="搜索已隐藏路人"
              placeholder="按文件名、目录或日期搜索路人…"
              value={bgQuery}
              onChange={(e) => {
                setBgQuery(e.target.value)
                setPages(prev => ({ ...prev, background: 0 }))
              }}
            />
            <span className="text-xs text-gray-500">共 {bgTotal.toLocaleString()} 张已隐藏路人人脸</span>
          </div>
          {notice || (bgFaces.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm">
              {debouncedBgQuery ? '未找到匹配的已隐藏路人人脸。' : '暂无可恢复的已隐藏路人人脸。'}
            </div>
          ) : (
            <div className="grid grid-cols-2 sm:grid-cols-4 md:grid-cols-6 gap-3">
              {bgFaces.map((f) => (
                <div key={f.id} className="bg-white border border-gray-200 rounded-xl overflow-hidden flex flex-col">
                  <button type="button" onClick={() => onPreviewPhotoId(f.photo_id)} aria-label="预览原片" className="aspect-square bg-gray-100 overflow-hidden">
                    <img src={f.crop_url} alt="" loading="lazy" decoding="async" fetchPriority="low" className="w-full h-full object-cover" />
                  </button>
                  <div className="p-2 space-y-1.5 text-xs">
                    <div className="text-gray-500 truncate" title={f.photo_file_name}>{f.photo_file_name || f.photo_id.slice(0, 8)}</div>
                    <button
                      type="button"
                      disabled={reviewDisabled || busyFaceIds.has(f.id)}
                      title={reviewTip}
                      onClick={() => run(f.id, async () => {
                        const edit = await api.toggleFaceBackground(f)
                        let emptied = false
                        setBgFaces(rows => {
                          const next = rows.filter(r => r.id !== f.id)
                          emptied = rows.length > 0 && next.length === 0
                          return next
                        })
                        const remaining = Math.max(0, bgTotal - 1)
                        setBgTotal(remaining)
                        await onPeopleUpdated()
                        if (emptied && remaining > 0) reload()
                        onToast('已恢复为前景人脸（后台重新归类后会回到待命名或人物列表）', undoFaceAction(edit, refreshReview))
                      })}
                      className="w-full py-1 rounded bg-blue-50 hover:bg-blue-100 text-blue-700 font-medium"
                    >
                      恢复为前景
                    </button>
                  </div>
                </div>
              ))}
            </div>
          ))}
        </div>
      )}

      <datalist id="person-category-list">
        {categories.map(value => <option key={value} value={value} />)}
      </datalist>
      <datalist id="known-persons-list">
        {persons.map((p) => <option key={p.id} value={p.name} />)}
      </datalist>
    </div>
  )
}

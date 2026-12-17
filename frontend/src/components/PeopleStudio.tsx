import React, { useCallback, useEffect, useState } from 'react'
import {
  Check,
  FolderOpen,
  GitMerge,
  RefreshCw,
  Search,
  SlidersHorizontal,
  Trash2,
  UserX,
  X,
} from 'lucide-react'
import { api } from '../api'
import type { ClusterOut, FaceBox, PendingItem, PeopleStats, PersonOut } from '../types'

interface PeopleStudioProps {
  reader?: boolean
  persons: PersonOut[]
  stats: PeopleStats
  onRefresh: () => void
  onViewPersonPhotos: (personId: string) => void
  onRevealPhoto?: (photoId: string, fileName?: string) => void
  onToast: (msg: string) => void
}

export const PeopleStudio: React.FC<PeopleStudioProps> = ({
  reader = false,
  persons,
  stats,
  onRefresh,
  onViewPersonPhotos,
  onRevealPhoto,
  onToast,
}) => {
  const [subTab, setSubTab] = useState<'wall' | 'clusters' | 'pending' | 'known'>(
    reader || persons.length > 0 ? 'wall' : 'clusters'
  )
  const [clusters, setClusters] = useState<ClusterOut[]>([])
  const [pending, setPending] = useState<PendingItem[]>([])
  const [personId, setPersonId] = useState('')
  const selectedPerson = persons.find(p => p.id === personId)
  const generation = React.useRef(0)
  const [pages, setPages] = useState({wall:0, clusters:0, pending:0, known:0})
  const pageSize = subTab === 'clusters' ? 20 : 80
  const total = subTab === 'clusters' ? stats.cluster_count : subTab === 'pending' ? stats.pending_faces
    : subTab === 'known' ? selectedPerson?.face_count ?? 0 : 0
  const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1)
  const page = Math.min(pages[subTab], lastPage)
  const offset = page * pageSize
  const [personFaces, setPersonFaces] = useState<FaceBox[]>([])
  const [retraining, setRetraining] = useState(false)

  // Per-cluster naming & noise-exclusion state
  const [clusterNames, setClusterNames] = useState<Record<number, string>>({})
  const [clusterRoles, setClusterRoles] = useState<Record<number, string>>({})
  const [excludedByCluster, setExcludedByCluster] = useState<Record<number, Set<string>>>({})
  const [mergeTargetId, setMergeTargetId] = useState('')

  const loadData = useCallback(async () => {
    if (reader) return
    const version = ++generation.current
    if (subTab === 'clusters') {
      const cl = await api.listClusters(1, pageSize, offset)
      if (version !== generation.current) return
      // Group numbers are regenerated after training. Don't transfer a draft
      // name or exclusions onto a different group with the same number.
      setClusterNames({})
      setClusterRoles({})
      setExcludedByCluster({})
      setClusters(cl)
    } else if (subTab === 'pending') {
      const items = await api.listPending(pageSize, offset)
      if (version === generation.current) setPending(items)
    } else if (subTab === 'known' && selectedPerson) {
      const faces = await api.getPersonFaces(selectedPerson.id, pageSize, offset)
      if (version === generation.current) setPersonFaces(faces)
    }
  }, [reader, selectedPerson, subTab, pageSize, offset])

  useEffect(() => {
    loadData().catch(e => onToast(e.message))
    return () => { generation.current++ }
  }, [loadData, persons, onToast])

  const handleRetrain = async () => {
    setRetraining(true)
    try {
      const res = await api.retrainFaces()
      await onRefresh()
      onToast(
        `已自动归类 ${res.auto_assigned} 张，待确认 ${res.suggested} 张，待命名 ${res.unassigned_clusters} 组`
      )
    } finally {
      setRetraining(false)
    }
  }

  const toggleExcludeInCluster = (clusterId: number, faceId: string) => {
    setExcludedByCluster((prev) => {
      const next = new Set(prev[clusterId] || [])
      if (next.has(faceId)) next.delete(faceId)
      else next.add(faceId)
      return { ...prev, [clusterId]: next }
    })
  }

  const submitClusterName = async (clusterId: number) => {
    const name = (clusterNames[clusterId] || '').trim()
    if (!name) return onToast('请先输入人物姓名')
    const role = (clusterRoles[clusterId] || '').trim()
    const excluded = Array.from(excludedByCluster[clusterId] || [])
    const visible = clusters.find(c => c.cluster_id === clusterId)?.sample_faces.map(f => f.id) || []
    let res: any
    try {
      res = await api.nameCluster(clusterId, name, role, excluded, visible)
    } catch (err: any) {
      onToast(err.message)
      await loadData()
      return
    }
    setClusterNames({})
    setClusterRoles({})
    setExcludedByCluster({})
    await onRefresh()
    onToast(
      `已归类到「${name}」的照片有 ${res.assigned} 张，已排除 ${res.excluded_as_hard_negatives || 0} 张`
    )
  }

  const confirmPending = async (item: PendingItem) => {
    await api.assignFace(item.face.id, { person_id: item.suggested_person.id, retrain: true })
    await onRefresh()
    onToast(`已确认「${item.suggested_person.name}」，正样本已入库`)
  }

  const rejectPending = async (item: PendingItem) => {
    await api.rejectFace(item.face.id, item.suggested_person.id)
    await onRefresh()
    onToast(`已剔除「${item.suggested_person.name}」的误判建议，分类已更新`)
  }

  const openPerson = (p: PersonOut) => {
    if (p.id !== personId) {
      setPages(prev => ({...prev, known: 0}))
      setPersonFaces([])
      setMergeTargetId('')
      setPersonId(p.id)
    }
  }

  const rejectFromKnown = async (face: FaceBox) => {
    if (!selectedPerson) return
    await api.rejectFace(face.id, selectedPerson.id)
    await onRefresh()
    onToast(`已从「${selectedPerson.name}」中剔除误判照片，分类已更新`)
  }

  return (
    <div className="people-view">
      <div className="people-head">
        <div className="page-heading">
          <div>
            <h1>人物</h1>
            <div className="page-meta">
              <span>{persons.length} 位人物</span>
              {!reader && <>
                <span>{stats.fg_faces} 张人脸</span>
                <span>自动归类 {stats.auto_faces}</span>
                <span>忽略背景 {stats.bg_faces}</span>
              </>}
            </div>
          </div>
          {!reader && (
            <button disabled={retraining} className="control subtle" onClick={handleRetrain}>
              <RefreshCw size={15} className={retraining ? 'animate-spin' : ''} />
              {retraining ? '正在重新归类…' : '重新训练并归类'}
            </button>
          )}
        </div>
        {!reader && (
          <div className="category-tabs" aria-label="人物分类" role="group">
            <button onClick={() => setSubTab('wall')} aria-pressed={subTab === 'wall'}>人物墙<span>{persons.length}</span></button>
            <button onClick={() => setSubTab('clusters')} aria-pressed={subTab === 'clusters'}>待命名<span>{stats.cluster_count}</span></button>
            <button onClick={() => setSubTab('pending')} aria-pressed={subTab === 'pending'}>待确认<span>{stats.pending_faces}</span></button>
            <button onClick={() => setSubTab('known')} aria-pressed={subTab === 'known'}>核对与纠错<span>{persons.length}</span></button>
          </div>
        )}
        {!reader && lastPage > 0 && <div className="flex items-center justify-end py-2 gap-3 text-sm">
          <button className="control" disabled={!page} onClick={() => setPages({...pages, [subTab]:page-1})}>上一页</button>
          <span>{page+1} / {lastPage+1}</span>
          <button className="control" disabled={page >= lastPage} onClick={() => setPages({...pages, [subTab]:page+1})}>下一页</button>
        </div>}
      </div>

      {(reader || subTab === 'wall') && (
        <div className="people-scroll pt-5">
          {persons.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm space-y-3">
              <div>{reader ? '同步索引后，这里会展示已分类的人物头像墙。' : '尚未命名任何人物，请切换到「待命名」快速打标签。'}</div>
              {!reader && stats.cluster_count > 0 && (
                <button className="control primary mx-auto" onClick={() => setSubTab('clusters')}>
                  前往待命名 ({stats.cluster_count} 组)
                </button>
              )}
            </div>
          ) : (
            <div className="people-wall">
              {persons.map((p) => (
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
                  {!reader && (
                    <button
                      type="button"
                      className="person-wall-audit"
                      title={`核对或剔除「${p.name}」的人脸`}
                      aria-label={`核对 ${p.name}`}
                      onClick={(e) => {
                        e.stopPropagation()
                        void openPerson(p)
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

      {!reader && subTab === 'clusters' && (
        <div className="people-scroll">
          {!!clusters.length && <p className="face-hint">点选分错的人脸将其排除，再输入姓名。选择已有姓名可以归到同一人。</p>}
          {clusters.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm">
              暂无待命名的人脸
            </div>
          ) : (
            <div className="cluster-grid">
              {clusters.map((cl) => {
                const exSet = excludedByCluster[cl.cluster_id] || new Set<string>()
                return (
                  <div key={cl.cluster_id} className="cluster">
                    <div className="cluster-head">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-base">第 {cl.cluster_id} 组</span>
                        <span className="text-xs text-gray-500">
                          共 {cl.face_count} 张 {exSet.size > 0 && <b className="text-red-700">· 已排除 {exSet.size} 张</b>}
                        </span>
                      </div>

                      <div className="cluster-form">
                        <input
                          list="known-persons-list"
                          value={clusterNames[cl.cluster_id] || ''}
                          onChange={(e) => setClusterNames((p) => ({ ...p, [cl.cluster_id]: e.target.value }))}
                          placeholder="输入或选择姓名" aria-label="人物姓名"
                          className="bg-white border border-gray-200 rounded-lg px-2.5 py-1 text-xs text-gray-900 w-44"
                        />
                        <input
                          value={clusterRoles[cl.cluster_id] || ''}
                          onChange={(e) => setClusterRoles((p) => ({ ...p, [cl.cluster_id]: e.target.value }))}
                          placeholder="角色（选填）" aria-label="角色"
                          className="bg-white border border-gray-200 rounded-lg px-2 py-1 text-xs text-gray-900 w-24"
                        />
                        <button
                          onClick={() => submitClusterName(cl.cluster_id)}
                          className="px-3 py-1 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold text-xs whitespace-nowrap"
                        >
                          确认 {cl.sample_faces.length - exSet.size} 张
                        </button>
                      </div>
                    </div>

                    <div className="cluster-samples">
                      {cl.sample_faces.map((f) => {
                        const excluded = exSet.has(f.id)
                        return (
                          <button
                            key={f.id}
                            onClick={() => toggleExcludeInCluster(cl.cluster_id, f.id)}
                            title={excluded ? '恢复这张人脸' : '排除这张人脸'} aria-pressed={excluded}>
                            <img src={f.crop_url} alt="" loading="lazy" />
                            {excluded && <X size={18} />}
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
          <datalist id="known-persons-list">
            {persons.map((p) => <option key={p.id} value={p.name} />)}
          </datalist>
        </div>
      )}

      {/* Tab 2: Medium-Confidence Pending Triage Queue */}
      {!reader && subTab === 'pending' && (
        <div className="people-scroll pt-5">
          {pending.length === 0 ? (
            <div className="text-center py-20 text-gray-500 text-sm">
              没有待确认的人脸。
            </div>
          ) : (
            <div className="pending-grid">
              {pending.map((item) => (
                <div key={item.face.id} className="bg-white border border-gray-200 rounded-xl p-4 space-y-3">
                  <div className="flex items-center justify-between gap-2 text-xs">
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
                      <img src={item.face.crop_url} alt="" className="w-20 h-20 rounded-xl object-cover border-2 border-amber-200" />
                      <div className="text-xs text-gray-500 mt-1">待确认</div>
                    </div>
                    <div className="text-gray-500 text-lg">≈</div>
                    <div className="text-center">
                      {item.suggested_person.cover_url ? (
                        <img src={item.suggested_person.cover_url} alt="" className="w-20 h-20 rounded-xl object-cover border-2 border-blue-200" />
                      ) : (
                        <div className="w-20 h-20 rounded-xl bg-gray-100 flex items-center justify-center text-xl">{item.suggested_person.name[0]}</div>
                      )}
                      <div className="text-xs font-semibold text-blue-700 mt-1">{item.suggested_person.name}</div>
                    </div>
                  </div>

                  <div className="grid grid-cols-2 gap-2 pt-1">
                    <button
                      onClick={() => confirmPending(item)}
                      className="py-1.5 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold text-xs flex items-center justify-center gap-1"
                    >
                      <Check size={14} /> 是此人
                    </button>
                    <button
                      onClick={() => rejectPending(item)}
                      className="py-1.5 rounded-lg bg-red-50 hover:bg-red-100 text-red-700 border border-red-200 font-medium text-xs flex items-center justify-center gap-1"
                    >
                      <UserX size={14} /> 不是此人
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Tab 3: Known Persons Audit & Mistake Rejection */}
      {!reader && subTab === 'known' && (
        <div className="flex-1 flex min-h-0 overflow-hidden">
          {/* Person List */}
          <div className="known-list">
            {persons.length === 0 ? (
              <div className="text-xs text-gray-500 p-4 text-center">暂无已知人物，请先在「待命名」中添加姓名。</div>
            ) : (
              persons.map((p) => (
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
                    <img src={p.cover_url} alt={p.name} className="w-11 h-11 rounded-full object-cover shrink-0" />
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
                      <img src={selectedPerson.cover_url} alt="" className="w-14 h-14 rounded-full object-cover border-2 border-blue-200" />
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
                        <select
                          value={mergeTargetId}
                          onChange={(e) => setMergeTargetId(e.target.value)}
                          className="bg-white border border-gray-200 rounded-lg px-2 py-1.5 text-xs"
                        >
                          <option value="">合并到他人...</option>
                          {persons.filter((x) => x.id !== selectedPerson.id).map((x) => (
                            <option key={x.id} value={x.id}>{x.name}</option>
                          ))}
                        </select>
                        {mergeTargetId && (
                          <button
                            onClick={async () => {
                              await api.mergePersons(mergeTargetId, selectedPerson.id)
                              setPersonId('')
                              setMergeTargetId('')
                              await onRefresh()
                              onToast('人物已合并，分类已更新')
                            }}
                            className="px-2.5 py-1.5 rounded-lg bg-blue-50 text-blue-700 text-xs flex items-center gap-1"
                          >
                            <GitMerge size={12} /> 确认合并
                          </button>
                        )}
                      </div>
                    )}
                    <button
                      onClick={async () => {
                        if (!confirm(`确定删除人物「${selectedPerson.name}」？其名下人脸将回到未分类聚类池。`)) return
                        await api.deletePerson(selectedPerson.id)
                        setPersonId('')
                        await onRefresh()
                      }}
                      className="p-1.5 rounded-lg bg-red-50 hover:bg-red-100 text-red-700"
                      title="删除此人物"
                    >
                      <Trash2 size={14} />
                    </button>
                  </div>
                </div>

                <div className="text-xs text-gray-500">
                  优先显示把握较低的匹配结果。发现误认时，点击「剔除」。
                </div>

                <div className="known-grid">
                  {personFaces.map((f) => (
                    <div key={f.id} className="group bg-white border border-gray-200 rounded-xl overflow-hidden">
                      <div className="relative aspect-square bg-gray-100">
                        <img src={f.crop_url} loading="lazy" alt="" className="w-full h-full object-cover" />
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
                            onClick={() => rejectFromKnown(f)}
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
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

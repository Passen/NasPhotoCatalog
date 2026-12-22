import type {
  BackgroundFacesPage,
  ExportEstimate,
  FolderInfo,
  PhotoPage,
  SyncCheckStatus, SyncConflict, SyncProbeStatus, SyncProgress, SyncRevision, SyncRunResult,
  TimelineYear,
  BatchInfo,
  ClusterOut, MergeCandidate, IssuePage, IssueStatus,
  FaceBox,
  JobState,
  PendingItem,
  PeopleStats, LearningStatus,
  PersonOut,
  PhotoSummary,
  SystemInfo,
  ToastAction,
} from './types'

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init)
  if (!res.ok) {
    let msg = `请求失败 (${res.status})`
    try {
      const data = await res.json()
      if (data?.detail) msg = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
    } catch {
      /* ignore */
    }
    throw Object.assign(new Error(msg), { status: res.status })
  }
  return res.json() as Promise<T>
}

function post<T>(url: string, body: unknown) {
  return request<T>(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
}

// Send the state the user actually reviewed. The server compares it in the write transaction.
function expectedFace(face: FaceBox) {
  return {
    expected_source: face.assignment_source,
    expected_person_id: face.person_id || face.suggested_person_id || null,
    expected_background: face.is_background,
  }
}

type FaceEdit = { face_id: string; undo_token?: string }

export async function reviewFailure(error: Error & { status?: number }, refresh: () => Promise<void>) {
  if (error.status !== 409 || !/刷新|变化|失效|冲突|移出/.test(error.message)) return error.message
  const reason = error.message.replace(/，请刷新后.*$/, '')
  try {
    await refresh()
    return reason + '。已刷新，请核对后再操作。'
  } catch {
    return reason + '。自动刷新失败，请手动刷新。'
  }
}

export function undoFaceAction(result: FaceEdit, refresh: () => Promise<void>): ToastAction | undefined {
  if (!result.undo_token) return
  return {
    label: '撤销',
    undo: true,
    onClick: async () => {
      try {
        await post('/api/people/faces/' + result.face_id + '/undo', { undo_token: result.undo_token, async_retrain: true })
      } catch (error: any) {
        throw new Error(await reviewFailure(error, refresh))
      }
      try {
        await refresh()
      } catch {
        throw new Error('已撤销标注，但刷新界面失败，请手动刷新')
      }
    },
  }
}

export function undoBatchAction(
  result: { batch_undo_token?: string },
  refresh: () => Promise<void>,
): ToastAction | undefined {
  if (!result?.batch_undo_token) return
  const token = result.batch_undo_token
  return {
    label: '撤销',
    undo: true,
    onClick: async () => {
      try {
        await post('/api/people/undo-batch', { undo_token: token, async_retrain: true })
      } catch (error: any) {
        throw new Error(await reviewFailure(error, refresh))
      }
      try {
        await refresh()
      } catch {
        throw new Error('已撤销批次操作，但刷新界面失败，请手动刷新')
      }
    },
  }
}

export const api = {
  syncCheck: () => request<SyncCheckStatus>('/api/system/sync/check'),
  syncProbe: (indexShare: string, signal?: AbortSignal) =>
    request<SyncProbeStatus>('/api/system/sync/probe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ index_share: indexShare }),
      signal,
    }),
  syncProgress: () => request<SyncProgress>('/api/system/sync/progress'),
  cancelSync: () => post<{ cancelled: boolean }>('/api/system/sync/cancel', {}),
  previewCleanup: () => request<{ plan_id: string; file_count: number; total_bytes: number; grace_days: number; revision: number }>('/api/system/sync/cleanup/preview'),
  applyCleanup: (plan_id: string) => post<{ removed_files: number; freed_bytes: number }>('/api/system/sync/cleanup', { plan_id }),
  purgeSyncEmbeddings: () => post<{ removed_shards: number; freed_bytes: number; revision: number }>('/api/system/sync/purge-embeddings', {}),
  syncRun: (include_embeddings?: boolean | null) => post<SyncRunResult>('/api/system/sync/run', { include_embeddings }),
  syncConflicts: () => request<{ conflicts: SyncConflict[] }>('/api/system/sync/conflicts'),
  resolveConflict: (id: string, choice: 'keep_local' | 'keep_remote') =>
    post('/api/system/sync/conflicts/' + encodeURIComponent(id) + '/resolve', { choice }),
  resolveAllConflicts: (choice: 'keep_local' | 'keep_remote') =>
    post<{ resolved: number; resolution: string; choice: string }>('/api/system/sync/conflicts/resolve-all', { choice }),
  getSystemStatus: () =>
    request<{ busy: boolean; busy_writing?: boolean; job: JobState | null; transfer: SyncProgress; learning: LearningStatus }>('/api/system/status'),
  syncRevisions: () => request<{ revisions: SyncRevision[] }>('/api/system/sync/revisions'),
  rollbackRevision: (revision: number) => post('/api/system/sync/rollback', { revision }),
  publishCatalog: (planId?: string) =>
    request<{ photos: number; persons: number; published_at: string; unchanged?: boolean }>(
      '/api/system/catalog/publish' + (planId ? '?plan_id=' + encodeURIComponent(planId) : ''), { method: 'POST' }),
  similar: (file: File, folder: string, signal: AbortSignal) => {
    const body = new FormData()
    body.set('file', file)
    if (folder) body.set('folder', folder)
    return request<{ total: number; indexed_count: number; elapsed_ms: number; items: PhotoSummary[] }>(
      '/api/photos/similar', { method: 'POST', body, signal },
    )
  },
  getSystemInfo: (loadEngines = false) =>
    request<SystemInfo>(loadEngines ? '/api/system/info' : '/api/system/info?load_engines=false'),
  getCatalogProgress: () => request<SyncProgress>('/api/system/catalog/progress'),
  cancelCatalogTransfer: () => request<{ cancelled: boolean }>('/api/system/catalog/cancel', { method: 'POST' }),
  previewCatalog: () => request<{
    plan_id: string; index_share: string; photos: number; persons: number; faces: number
    has_existing_index: boolean; existing_revision: number
    estimated_total_bytes: number; existing_nas_bytes: number; catalog_bytes: number
    delta_upload_bytes: number; new_media_count: number; reused_media_count: number; removed_media_count: number
  }>('/api/system/catalog/preview'),
  transferCatalog: (action: 'sync' | 'publish') =>
    request<{ unchanged?: boolean; photos: number; persons: number; published_at: string }>(`/api/system/catalog/${action}`, { method: 'POST' }),
  updateSettings: (patch: Record<string, any>) =>
    request('/api/system/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  listFolders: () => request<FolderInfo[]>('/api/system/folders?nested=true'),
  scanFolder: (path = '', add = false) => request<JobState>('/api/system/folders/' + (add ? 'add' : 'scan'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path, scan: true }),
  }),
  removeFolder: (path: string) => request<{ removed_photos: number }>('/api/system/folders/remove', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path }),
  }),
  pickFolder: (title: string, initial = '') =>
    request<{ path: string }>(`/api/system/pick-folder?${new URLSearchParams({ title, initial })}`, { method: 'POST' }),
  openFolder: (path: string) =>
    request('/api/system/open-folder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    }),
  listJobs: () => request<JobState[]>('/api/system/jobs'),
  getJob: (jobId: string) => request<JobState>(`/api/system/jobs/${jobId}`),
  cancelJob: (jobId: string) => request(`/api/system/jobs/${jobId}/cancel`, { method: 'POST' }),

  listBatches: () => request<BatchInfo[]>('/api/photos/batches'),
  getTimeline: (
    folder = '',
    personIds: string[] = [],
    personMode: 'all' | 'any' = 'all',
    signal?: AbortSignal,
    roleTag = '',
    q = '',
    onlyRaw = false,
    directOnly = false,
  ) => {
    const sp = new URLSearchParams()
    if (folder) sp.set('folder', folder)
    if (directOnly === true) sp.set('direct_only', 'true')
    if (personIds.length) sp.set('person_ids', personIds.join(','))
    if (roleTag) sp.set('role_tag', roleTag)
    if (personMode) sp.set('person_mode', personMode)
    if (q.trim()) sp.set('q', q.trim())
    if (onlyRaw) sp.set('only_raw', 'true')
    return request<{ years: TimelineYear[] }>(`/api/photos/timeline?${sp.toString()}`, { signal })
  },
  listPhotos: (params: {
    sort?: 'asc' | 'desc'
    dateFrom?: string
    dateTo?: string
    onlyRaw?: boolean
    personMode?: 'all' | 'any'
    batch?: string
    folder?: string
    directOnly?: boolean
    personIds?: string[]
    role_tag?: string
    q?: string
    limit?: number
    cursor?: string
    include_total?: boolean
    include_faces?: boolean
    offset?: number
  }, signal?: AbortSignal) => {
    const sp = new URLSearchParams()
    if (params.sort) sp.set('sort', params.sort)
    if (params.dateFrom) sp.set('date_from', params.dateFrom)
    if (params.dateTo) sp.set('date_to', params.dateTo)
    if (params.onlyRaw) sp.set('only_raw', 'true')
    if (params.personMode) sp.set('person_mode', params.personMode)
    if (params.folder) sp.set('folder', params.folder)
    if (params.directOnly === true) sp.set('direct_only', 'true')
    if (params.batch) sp.set('batch', params.batch)
    if (params.personIds?.length) sp.set('person_ids', params.personIds.join(','))
    if (params.role_tag) sp.set('role_tag', params.role_tag)
    if (params.q) sp.set('q', params.q)
    if (params.limit) sp.set('limit', String(params.limit))
    if (params.offset) sp.set('offset', String(params.offset))
    if (params.cursor) sp.set('cursor', params.cursor)
    if (params.include_total !== undefined) sp.set('include_total', String(params.include_total))
    if (params.include_faces !== undefined) sp.set('include_faces', String(params.include_faces))
    return request<PhotoPage>(`/api/photos?${sp.toString()}`, { signal })
  },
  analyzePending: () => request<JobState>('/api/photos/analyze-pending', { method: 'POST' }),
  revealPhoto: (id: string) =>
    request<{ revealed: string; folder: string; file_name: string }>(`/api/photos/${id}/reveal`, { method: 'POST' }),
  getPhoto: (id: string, includeBg = false, signal?: AbortSignal) =>
    request<PhotoSummary>(`/api/photos/${id}?include_bg=${includeBg ? 'true' : 'false'}`, { signal }),
  estimateExport: (body: {
    output_dir: string; folder?: string; direct_only?: boolean; directOnly?: boolean; q?: string; batch_name?: string
    photo_ids?: string[]; person_ids?: string[]; role_tag?: string; group_by_person?: boolean; group_by_all_persons?: boolean
    date_from?: string; date_to?: string; person_mode?: 'any'|'all'
    only_raw?: boolean; preserve_structure?: boolean; file_format?: 'both'|'jpg'|'raw'
    use_hardlinks?: boolean
  }, signal?: AbortSignal) => {
    const { directOnly, ...rest } = body
    return request<ExportEstimate>('/api/photos/export/estimate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...rest, direct_only: Boolean(body.direct_only ?? directOnly) }),
      signal,
    })
  },
  startExport: (body: {
    output_dir: string; folder?: string; direct_only?: boolean; directOnly?: boolean; q?: string; batch_name?: string
    photo_ids?: string[]; person_ids?: string[]; role_tag?: string; group_by_person?: boolean; group_by_all_persons?: boolean
    date_from?: string; date_to?: string; person_mode?: 'any'|'all'
    only_raw?: boolean; preserve_structure?: boolean; file_format?: 'both'|'jpg'|'raw'
    use_hardlinks?: boolean
  }) => {
    const { directOnly, ...rest } = body
    return request<JobState>('/api/photos/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...rest, direct_only: Boolean(body.direct_only ?? directOnly) }),
    })
  },

  listPeople: () => request<{ persons: PersonOut[]; stats: PeopleStats; learning_status?: LearningStatus }>('/api/people'),
  updatePerson: (id: string, body: { name?: string; role_tag?: string; expected_role_tag?: string; threshold_override?: number | null }) =>
    request<PersonOut>(`/api/people/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  deletePerson: (id: string, async_retrain = false) => request(`/api/people/${id}?async_retrain=${async_retrain}`, { method: 'DELETE' }),
  mergePersons: (targetId: string, sourceId: string, async_retrain = false) =>
    request(`/api/people/${targetId}/merge`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_person_id: sourceId, async_retrain }),
    }),
  getPersonFaces: (id: string, limit = 80, offset = 0, source: '' | 'auto' | 'manual' = '', signal?: AbortSignal) => {
    const sp = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (source) sp.set('source', source)
    return request<FaceBox[]>(`/api/people/${id}/faces?${sp.toString()}`, { signal })
  },
  listPending: (limit = 80, offset = 0, signal?: AbortSignal) => request<PendingItem[]>(`/api/people/pending?limit=${limit}&offset=${offset}`, { signal }),
  listBackgroundFaces: (limit = 80, offset = 0, q = '', sort: 'salience' | 'recent' = 'salience', signal?: AbortSignal) => {
    const sp = new URLSearchParams({ limit: String(limit), offset: String(offset), sort })
    if (q.trim()) sp.set('q', q.trim())
    return request<BackgroundFacesPage>(`/api/people/background?${sp.toString()}`, { signal })
  },
  getClusterMergeCandidates: (signal?:AbortSignal) =>
    request<{candidates:MergeCandidate[]}>('/api/people/clusters/merge-candidates', {signal}),
  mergeClusters: (target_cluster_id:number, source_cluster_id?:number, person_name='', source_cluster_ids?:number[]) =>
    post<{ mode: string; assigned?: number; moved_faces?: number; total_faces?: number; batch_undo_token?: string }>(
      '/api/people/clusters/merge',
      { target_cluster_id, source_cluster_id: source_cluster_id ?? null, source_cluster_ids: source_cluster_ids ?? [], person_name },
    ),
  rejectMerge: (rep_face_a:string, rep_face_b:string) =>
    post('/api/people/clusters/reject-merge', {rep_face_a, rep_face_b}),
  dismissClusters: (cluster_ids:number[]) =>
    post<{ dismissed_clusters: number; dismissed_faces: number; batch_undo_token?: string }>('/api/people/clusters/dismiss', {cluster_ids}),
  renameCategory: (old_name: string, new_name: string) =>
    post<{ updated: number; old_name: string; new_name: string }>('/api/people/categories/rename', { old_name, new_name }),
  issues: (status:IssueStatus, category:string, q:string, offset:number, signal?:AbortSignal) =>
    request<IssuePage>('/api/system/issues?' + new URLSearchParams({status,category,q,offset:String(offset),limit:'50'}), {signal}),
  ignoreFilteredIssues: (category: string, q: string) =>
    post<{ ignored: number }>('/api/system/issues/ignore-filtered', { category, q }),
  auditIssues: () => post<JobState>('/api/system/issues/audit', {}),
  retryIssues: (issue_ids:string[]=[]) => post<JobState>('/api/system/issues/retry', {issue_ids}),
  revealIssue: (id:string) => post('/api/system/issues/'+id+'/reveal', {}),
  issueStatus: (id:string,status:IssueStatus) => post('/api/system/issues/'+id+'/status', {status}),
  exportIssues: async (category:string) => {
    const res = await fetch('/api/system/issues/export.csv?category='+encodeURIComponent(category))
    if (!res.ok) throw new Error('导出失败')
    const a = document.createElement('a')
    a.href = URL.createObjectURL(await res.blob())
    a.download = 'issues.csv'
    a.click()
    setTimeout(()=>URL.revokeObjectURL(a.href), 30000)
  },
  listClusters: (minSize = 1, limit = 0, offset = 0, sample_limit = 16, signal?: AbortSignal, clusterId?: number, tier: 'all'|'frequent'|'singletons' = 'all') =>
    request<ClusterOut[]>(`/api/people/clusters?tier=${tier}&min_size=${minSize}&limit=${limit}&offset=${offset}&sample_limit=${sample_limit}${clusterId == null ? '' : '&cluster_id=' + clusterId}`, { signal }),
  assignFace: (face: FaceBox, body: { person_id?: string; person_name?: string; role_tag?: string }) =>
    post<FaceEdit>(`/api/people/faces/${face.id}/assign`, { ...expectedFace(face), ...body, async_retrain: true }),
  rejectFace: (face: FaceBox, personId?: string) =>
    post<FaceEdit>(`/api/people/faces/${face.id}/reject`, {
      ...expectedFace(face), person_id: personId || null, retrain: true, async_retrain: true,
    }),
  setPersonCover: (personId: string, faceId: string | null) =>
    request('/api/people/'+personId+'/cover', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({face_id:faceId}) }),
  batchFaceAction: (action: 'confirm' | 'reject' | 'background' | 'restore_fg', items: { face: FaceBox; person_id?: string }[]) =>
    post<{ processed: number; batch_undo_token?: string }>('/api/people/faces/batch-action', {
      action, async_retrain: true,
      items: items.map(({ face, person_id }) => ({ face_id: face.id, person_id, ...expectedFace(face) })),
    }),
  toggleFaceBackground: (face: FaceBox) =>
    post<FaceEdit>(`/api/people/faces/${face.id}/toggle-background`, { ...expectedFace(face), async_retrain: true }),
  nameCluster: (clusterId: number, name: string, roleTag: string, excludeFaceIds: string[], reviewedFaceIds: string[], async_retrain = false, applyAll = false) =>
    request<{ assigned: number; excluded_as_hard_negatives: number; batch_undo_token?: string }>(`/api/people/clusters/${clusterId}/name`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, role_tag: roleTag, exclude_face_ids: excludeFaceIds, reviewed_face_ids: reviewedFaceIds, async_retrain, apply_all: applyAll }),
    }),
  retrainFaces: ({ background = false, recluster = false }: { background?: boolean; recluster?: boolean } = {}) =>
    request<LearningStatus>(`/api/people/retrain?background=${background}&recluster=${recluster}`, { method: 'POST' }),
}

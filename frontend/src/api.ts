import type {
  BatchInfo,
  ClusterOut,
  FaceBox,
  JobState,
  PendingItem,
  PeopleStats, LearningStatus,
  PersonOut,
  PhotoSummary,
  SystemInfo,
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
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

export const api = {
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
  previewCatalog: () => request<{
    index_share: string; photos: number; persons: number; faces: number
    has_existing_index: boolean; existing_revision: number
    estimated_total_bytes: number; existing_nas_bytes: number; catalog_bytes: number
    delta_upload_bytes: number; new_media_count: number; reused_media_count: number; removed_media_count: number
  }>('/api/system/catalog/preview'),
  transferCatalog: (action: 'sync' | 'publish') =>
    request<{ photos: number; persons: number; published_at: string }>(`/api/system/catalog/${action}`, { method: 'POST' }),
  updateSettings: (patch: Record<string, any>) =>
    request('/api/system/settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  listFolders: () => request<{ path: string; count: number }[]>('/api/system/folders?nested=true'),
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
  listPhotos: (params: {
    batch?: string
    folder?: string
    personIds?: string[]
    q?: string
    limit?: number
    offset?: number
  }, signal?: AbortSignal) => {
    const sp = new URLSearchParams()
    if (params.folder) sp.set('folder', params.folder)
    if (params.batch) sp.set('batch', params.batch)
    if (params.personIds?.length) sp.set('person_ids', params.personIds.join(','))
    if (params.q) sp.set('q', params.q)
    if (params.limit) sp.set('limit', String(params.limit))
    if (params.offset) sp.set('offset', String(params.offset))
    return request<{ total: number; items: PhotoSummary[] }>(`/api/photos?${sp.toString()}`, { signal })
  },
  analyzePending: () => request<JobState>('/api/photos/analyze-pending', { method: 'POST' }),
  revealPhoto: (id: string) =>
    request<{ revealed: string; folder: string; file_name: string }>(`/api/photos/${id}/reveal`, { method: 'POST' }),
  getPhoto: (id: string, includeBg = false) =>
    request<PhotoSummary>(`/api/photos/${id}?include_bg=${includeBg ? 'true' : 'false'}`),
  startExport: (body: Record<string, any>) =>
    request<JobState>('/api/photos/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  listPeople: () => request<{ persons: PersonOut[]; stats: PeopleStats; learning_status?: LearningStatus }>('/api/people'),
  updatePerson: (id: string, body: { name?: string; role_tag?: string; threshold_override?: number | null }) =>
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
  getPersonFaces: (id: string, limit = 0, offset = 0, signal?: AbortSignal) =>
    request<FaceBox[]>(`/api/people/${id}/faces?limit=${limit}&offset=${offset}`, { signal }),
  listPending: (limit = 80, offset = 0, signal?: AbortSignal) => request<PendingItem[]>(`/api/people/pending?limit=${limit}&offset=${offset}`, { signal }),
  listClusters: (minSize = 1, limit = 0, offset = 0, sample_limit = 16, signal?: AbortSignal, clusterId?: number) =>
    request<ClusterOut[]>(`/api/people/clusters?min_size=${minSize}&limit=${limit}&offset=${offset}&sample_limit=${sample_limit}${clusterId == null ? '' : '&cluster_id=' + clusterId}`, { signal }),
  assignFace: (faceId: string, body: { person_id?: string; person_name?: string; role_tag?: string; retrain?: boolean; async_retrain?: boolean }) =>
    request(`/api/people/faces/${faceId}/assign`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  rejectFace: (faceId: string, personId?: string, async_retrain = false) =>
    request(`/api/people/faces/${faceId}/reject`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ person_id: personId || null, retrain: true, async_retrain }),
    }),
  toggleFaceBackground: (faceId: string) =>
    request(`/api/people/faces/${faceId}/toggle-background`, { method: 'POST' }),
  nameCluster: (clusterId: number, name: string, roleTag: string, excludeFaceIds: string[], reviewedFaceIds: string[], async_retrain = false) =>
    request<{ assigned: number; excluded_as_hard_negatives: number }>(`/api/people/clusters/${clusterId}/name`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, role_tag: roleTag, exclude_face_ids: excludeFaceIds, reviewed_face_ids: reviewedFaceIds, async_retrain }),
    }),
  retrainFaces: ({ background = false, recluster = false }: { background?: boolean; recluster?: boolean } = {}) =>
    request(`/api/people/retrain?background=${background}&recluster=${recluster}`, { method: 'POST' }),
}

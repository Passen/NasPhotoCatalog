export interface FaceBox {
  id: string
  photo_id: string
  x: number
  y: number
  w: number
  h: number
  det_score: number
  sharpness: number
  salience_score: number
  yaw: number | null
  pitch: number | null
  is_background: boolean
  crop_url: string
  person_id: string | null
  person_name: string | null
  suggested_person_id: string | null
  suggested_person_name: string | null
  cluster_id: number | null
  assignment_source: 'unassigned' | 'auto' | 'suggested' | 'manual'
  confidence: number
  photo_file_name?: string
  photo_batch?: string
  photo_thumb_url?: string
}

export interface PhotoSummary {
  rel_path?: string
  similarity?: number
  match_label?: string
  id: string
  file_name: string
  has_raw: boolean
  use_raw: boolean
  batch_name: string
  stage: string
  tags: string
  captured_at: string
  width: number
  height: number
  scanned: boolean
  thumb_url: string
  person_names: string[]
  face_count: number
  faces: FaceBox[]
}

export interface PersonOut {
  cover_locked?: boolean
  id: string
  name: string
  role_tag: string
  cover_face_id: string | null
  cover_url: string
  face_count: number
  confirmed_count: number
  rejected_count: number
  photo_count: number
  threshold_override: number | null
}

export interface PeopleStats {
  total_persons: number
  fg_faces: number
  bg_faces: number
  auto_faces: number
  manual_faces: number
  pending_faces: number
  frequent_cluster_count: number
  singleton_cluster_count: number
  cluster_count: number
  hard_negatives: number
}

export interface ClusterOut {
  photo_count: number
  date_span: string
  top_batches?: string[]
  top_folders?: string[]
  cluster_id: number
  face_count: number
  sample_faces: FaceBox[]
}

export interface PendingItem {
  face: FaceBox
  photo_file_name: string
  photo_thumb_url: string
  photo_batch: string
  suggested_person: PersonOut
}

export interface FolderInfo {
  path: string
  count: number
  direct_count?: number
  cover_thumb_url?: string
}

export interface BatchInfo {
  batch_name: string
  count: number
  picked_count: number
  latest_at: string
}

export interface JobState {
  id: string
  kind: string
  status: 'queued' | 'running' | 'done' | 'failed' | 'cancelled'
  progress: number
  current: number
  total: number
  message: string
  result: Record<string, any>
  error: string | null
}

export interface LearningStatus {
  running: boolean
  queued: boolean
  revision: number
  last_finished_at: string
  last_result: Record<string, unknown>
  error: string | null
}

export interface SystemInfo {
  desktop_mode: boolean
  ai_available: boolean
  reader_only: boolean
  settings: {
    device_name: string
    check_updates_on_start: boolean
    sync_embeddings: boolean
    catalog_role: 'workspace' | 'publisher' | 'reader'
    photo_root: string
    nas_source_folders: string[]
    index_share: string
    library_dir: string
    models_dir: string
    passerby_min_rel_size: number
    passerby_min_sharpness: number
    passerby_max_yaw: number
    face_auto_threshold: number
    face_suggest_threshold: number
    face_cluster_eps: number
  }
  face_engine: {
    deferred?: boolean
    ready: boolean
    backend: string
    provider: string
    embedding_dim: number
  }
  library_stats: {
    open_issues_count: number
    pending_ops_count: number
    open_conflicts_count: number
    active_dir: string
    sync_revision: number
    device_name: string
    learning_status?: LearningStatus
    library_dir: string
    photo_count: number
    person_count: number
    pending_analysis_count?: number
    empty_removal?: boolean
    excluded_folders?: string[]
  }
}

export interface SyncProbeStatus {
  exists: boolean
  protocol: number
  revision?: number
  photos?: number
  persons?: number
  device_name?: string
  published_at?: string
  error: string
}

export interface SyncCheckStatus {
  configured: boolean
  connected: boolean
  protocol: number
  local_revision: number
  remote_revision: number
  behind_count: number
  pending_ops: number
  open_conflicts: number
  has_update: boolean
  remote_device: string
  remote_published_at: string
  remote_photos?: number
  remote_persons?: number
  error: string
}

export interface SyncProgress {
  active: boolean
  action: string
  phase: string
  direction?: string
  current: number
  total: number
  bytes_done: number
  bytes_total: number
  speed_bps?: number
  message: string
  cancelled: boolean
  cancellable?: boolean
}

export interface SyncConflictSide {
  value: unknown
  display_label?: string
  photo_file_name?: string
  face_crop_url?: string
  device_name?: string
}

export interface SyncConflict {
  id: string
  entity_type?: string
  field_name?: string
  summary: string
  local: SyncConflictSide
  remote: SyncConflictSide
}

export interface ExportEstimate {
  photo_count: number
  eligible_photos: number
  skipped_format: number
  file_count: number
  estimated_bytes: number
  free_bytes: number | null
  fits: boolean
  use_hardlinks: boolean
}

export interface TimelineYear {
  year: string
  count: number
  months: { month: string; ym: string; count: number }[]
}

export interface BackgroundFacesPage {
  total: number
  items: (FaceBox & { photo_file_name?: string; photo_captured_at?: string; photo_thumb_url?: string })[]
}

export interface ToastAction {
  label: string
  undo?: boolean
  onClick: () => void | Promise<void>
}

export interface SyncRunResult {
  status: 'synced' | 'empty' | 'conflicts'
  revision: number
  pulled_ops: number
  pushed_ops: number
  auto_merged: number
  conflicts: SyncConflict[]
  unchanged?: boolean
  bootstrapped_local?: boolean
  bootstrapped_remote?: boolean
  message?: string
}

export interface SyncRevision {
  revision: number
  commit_id: string
  published_at: string
  device_name: string
}

export type MergeCandidate = {
  cluster_a: ClusterOut & {rep_face_id:string}
  cluster_b: ClusterOut & {rep_face_id:string}
  similarity:number
}
export type IssueStatus = 'open'|'ignored'|'resolved'
export type IssuePage = {
  items: {id:string; file_name:string; rel_path:string; category:string; detail:string; file_size:number; retry_count:number; status:IssueStatus}[]
  total:number
  summary:Record<IssueStatus,number>
}

export interface PhotoPage {
  items: PhotoSummary[]
  total?: number | null
  next_cursor?: string | null
  has_more?: boolean
}

declare global {
  interface Window {
    desktopApi?: {
      isDesktop?: boolean
      minimizeToTray?: () => void
    }
  }
}

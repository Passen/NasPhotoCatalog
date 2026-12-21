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
  cluster_count: number
  hard_negatives: number
}

export interface ClusterOut {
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
  reader_only: boolean
  settings: {
    catalog_role: 'publisher' | 'reader'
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
    learning_status?: LearningStatus
    library_dir: string
    photo_count: number
    person_count: number
    pending_analysis_count?: number
    empty_removal?: boolean
    excluded_folders?: string[]
  }
}

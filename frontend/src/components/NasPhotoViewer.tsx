import React, { useEffect, useState } from 'react'
import { Check, ChevronLeft, ChevronRight, FolderOpen, Share, Users, UserX, X } from 'lucide-react'
import { api } from '../api'
import type { FaceBox, PersonOut, PhotoSummary } from '../types'

interface NasPhotoViewerProps {
  photos: PhotoSummary[]
  index: number
  publisher: boolean
  readOnly: boolean
  persons: PersonOut[]
  suspended: boolean
  onChangeIndex: (idx: number) => void
  onClose: () => void
  onReveal: (photo: PhotoSummary) => void
  onExport: (photo: PhotoSummary) => void
  onPhotoUpdated: (photo: PhotoSummary) => void
  onRefreshPeople: () => Promise<void>
  onToast: (msg: string) => void
}

export const NasPhotoViewer: React.FC<NasPhotoViewerProps> = ({
  photos,
  index,
  publisher,
  readOnly,
  persons,
  suspended,
  onChangeIndex,
  onClose,
  onReveal,
  onExport,
  onPhotoUpdated,
  onRefreshPeople,
  onToast,
}) => {
  const photo = photos[index]
  const [offline, setOffline] = useState(false)
  const [showFaces, setShowFaces] = useState(publisher)
  const faces = photo?.faces ?? []
  const [nameInputs, setNameInputs] = useState<Record<string, string>>({})
  const [busyFace, setBusyFace] = useState('')

  // The parent keys the viewer by photo id. Use the live list for analysis updates.
  useEffect(() => {
    if (suspended) return
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return
      if (e.key === 'Escape') {
        onClose()
      } else if (e.key === 'ArrowLeft' && index > 0) {
        onChangeIndex(index - 1)
      } else if (e.key === 'ArrowRight' && index < photos.length - 1) {
        onChangeIndex(index + 1)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [suspended, index, photos.length, onChangeIndex, onClose])

  if (!photo) return null

  const refreshCurrent = async () => {
    const updated = await api.getPhoto(photo.id, false)
    onPhotoUpdated(updated)
    await onRefreshPeople()
  }

  const assignFace = async (face: FaceBox) => {
    if (busyFace || readOnly) return
    const name = (nameInputs[face.id] ?? face.person_name ?? face.suggested_person_name ?? '').trim()
    if (!name) return onToast('请输入或选择姓名')
    setBusyFace(face.id)
    try {
      await api.assignFace(face.id, { person_name: name, async_retrain: true })
      await refreshCurrent()
      setNameInputs((prev) => ({ ...prev, [face.id]: '' }))
      onToast(`已归类为「${name}」`)
    } catch (e: any) {
      onToast(e.message)
    } finally {
      setBusyFace('')
    }
  }

  const rejectFace = async (face: FaceBox) => {
    if (busyFace || readOnly) return
    setBusyFace(face.id)
    try {
      await api.rejectFace(face.id, face.person_id || face.suggested_person_id || undefined, true)
      await refreshCurrent()
      onToast('已剔除该人物关联')
    } catch (e: any) {
      onToast(e.message)
    } finally {
      setBusyFace('')
    }
  }

  const fgFaces = faces.filter((f) => !f.is_background)
  const subtitle = [
    photo.batch_name,
    photo.file_name,
    photo.person_names.join('、'),
    `${index + 1} / ${photos.length}`,
  ].filter(Boolean).join(' · ')

  return (
    <div role="dialog" aria-modal="true" aria-label="原片预览" className="nas-viewer" onClick={onClose}>
      <div className="reader-top" onClick={(e) => e.stopPropagation()}>
        <span className="truncate" title={subtitle}>{subtitle}</span>
        <button className="control secondary" onClick={() => onReveal(photo)} title="在文件夹中定位并选中原图">
          <FolderOpen size={15} /> 定位原图
        </button>
        <button className="control primary" onClick={() => onExport(photo)}>
          <Share size={15} /> 导出本张
        </button>
        {publisher && (
          <button
            className={showFaces ? 'control tinted' : 'control subtle'}
            aria-pressed={showFaces}
            onClick={() => setShowFaces((v) => !v)}
          >
            <Users size={15} /> 人物 ({fgFaces.length})
          </button>
        )}
        <button autoFocus className="icon-control" onClick={onClose} aria-label="关闭预览">
          <X size={19} />
        </button>
      </div>

      <div className="nas-viewer-body" onClick={(e) => e.stopPropagation()}>
        <div className="nas-viewer-stage">
          {index > 0 && (
            <button
              className="step-photo"
              style={{ left: 16 }}
              onClick={() => onChangeIndex(index - 1)}
              aria-label="上一张"
            >
              <ChevronLeft size={19} />
            </button>
          )}
          <img
            alt={photo.file_name}
            src={offline ? photo.thumb_url : `/api/photos/${photo.id}/preview?max_side=1800`}
            onError={() => setOffline(true)}
          />
          {index < photos.length - 1 && (
            <button
              className="step-photo"
              style={{ right: 16 }}
              onClick={() => onChangeIndex(index + 1)}
              aria-label="下一张"
            >
              <ChevronRight size={19} />
            </button>
          )}
          {offline && (
            <p className="nas-offline-banner">
              原片暂时不可用，正在显示索引缩略图。请检查 NAS 连接或更新索引。
            </p>
          )}
        </div>

        {publisher && showFaces && (
          <aside className="nas-face-pane" aria-label="本图人物标注">
            <div className="nas-face-pane-head">
              <h3>本图人物</h3>
              <span>{photo.scanned ? `${fgFaces.length} 张人脸` : '待后台识别'}</span>
            </div>
            {readOnly && <p className="text-xs text-gray-500">后台任务完成后可修改人物。</p>}
            {!photo.scanned ? (
              <p className="text-xs text-gray-500 leading-relaxed">
                照片已导入，后台人脸识别完成后会自动显示人脸列表。
              </p>
            ) : fgFaces.length === 0 ? (
              <p className="text-xs text-gray-500 leading-relaxed">
                未检测到前景人物。
              </p>
            ) : (
              <div className="space-y-3">
                {fgFaces.map((f) => {
                  const val = nameInputs[f.id] ?? ''
                  const label = f.person_name || (f.suggested_person_name ? `建议：${f.suggested_person_name}` : '未命名')
                  return (
                    <div key={f.id} className="nas-face-card">
                      <div className="flex items-center gap-2.5">
                        {f.crop_url ? (
                          <img src={f.crop_url} alt="" className="w-12 h-12 rounded-full object-cover shrink-0 bg-gray-100" />
                        ) : (
                          <div className="w-12 h-12 rounded-full bg-gray-100 shrink-0" />
                        )}
                        <div className="min-w-0 flex-1">
                          <div className="text-sm font-medium text-gray-900 truncate">{label}</div>
                          <div className="text-xs text-gray-500">
                            {f.assignment_source === 'manual' ? '已确认'
                              : f.assignment_source === 'auto' ? `自动归类 ${Math.round(f.confidence * 100)}%`
                              : f.assignment_source === 'suggested' ? `待确认 ${Math.round(f.confidence * 100)}%`
                              : '未归类'}
                          </div>
                        </div>
                        {(f.person_id || f.suggested_person_id) && (
                          <button
                            disabled={readOnly || !!busyFace}
                            onClick={() => rejectFace(f)}
                            title="剔除误判"
                            className="icon-control"
                            aria-label="剔除误判"
                          >
                            <UserX size={15} />
                          </button>
                        )}
                      </div>
                      <div className="flex gap-1.5 mt-2">
                        <input
                          disabled={readOnly || !!busyFace}
                          list="nas-viewer-persons"
                          value={val}
                          onChange={(e) => setNameInputs((prev) => ({ ...prev, [f.id]: e.target.value }))}
                          onKeyDown={(e) => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) void assignFace(f) }}
                          placeholder={f.person_name ? '修改姓名…' : '输入或选择姓名…'}
                          className="flex-1 min-w-0 px-2.5 py-1 text-xs border border-gray-200 rounded-lg bg-white"
                        />
                        <button
                          disabled={readOnly || !!busyFace}
                          onClick={() => assignFace(f)}
                          className="px-2.5 py-1 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-medium flex items-center gap-1 shrink-0"
                        >
                          <Check size={12} /> 保存
                        </button>
                      </div>
                    </div>
                  )
                })}
                <datalist id="nas-viewer-persons">
                  {persons.map((p) => <option key={p.id} value={p.name} />)}
                </datalist>
              </div>
            )}
          </aside>
        )}
      </div>
    </div>
  )
}

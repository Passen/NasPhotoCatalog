import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Check, CheckSquare, ChevronLeft, ChevronRight, Copy, FolderOpen, Loader2, ScanSearch, Share, Users, UserX, X } from 'lucide-react'
import { api, reviewFailure, undoFaceAction } from '../api'
import { AvatarImg } from './AvatarImg'
import { PersonCombobox } from './PersonCombobox'
import { copyText, joinWinPath } from '../utils/clipboard'
import type { FaceBox, PersonOut, PhotoSummary, ToastAction } from '../types'

function sortFacesSpatially(faces: FaceBox[]): FaceBox[] {
  if (faces.length < 3) return [...faces].sort((a, b) => a.x - b.x || a.y - b.y)
  const heights = faces.map((f) => Math.max(0.01, f.h)).sort((a, b) => a - b)
  const medH = heights[Math.floor(heights.length / 2)]
  const rowTol = Math.max(0.035, medH * 0.65)
  const byY = [...faces].sort((a, b) => (a.y + a.h * 0.5) - (b.y + b.h * 0.5) || a.x - b.x)
  const rows: { avgY: number; items: FaceBox[] }[] = []
  for (const f of byY) {
    const cy = f.y + f.h * 0.5
    const last = rows[rows.length - 1]
    if (last && Math.abs(cy - last.avgY) <= rowTol) {
      last.items.push(f)
      last.avgY = last.items.reduce((s, item) => s + item.y + item.h * 0.5, 0) / last.items.length
    } else {
      rows.push({ avgY: cy, items: [f] })
    }
  }
  const out: FaceBox[] = []
  for (const row of rows) {
    row.items.sort((a, b) => a.x - b.x || a.y - b.y)
    out.push(...row.items)
  }
  return out
}

interface NasPhotoViewerProps {
  photos: PhotoSummary[]
  index: number
  total?: number
  hasMore?: boolean
  onLoadMore?: () => Promise<void>
  publisher: boolean
  readOnly: boolean
  exportDisabled?: boolean
  photoRoot?: string
  persons: PersonOut[]
  suspended: boolean
  isSelected?: boolean
  onToggleSelect?: (photoId: string) => void
  onChangeIndex: (idx: number) => void
  onClose: () => void
  onReveal: (photo: PhotoSummary) => void
  onExport: (photo: PhotoSummary) => void
  onFindSimilar?: (photo: PhotoSummary) => void
  onSelectPerson?: (personId: string) => void
  onPhotoUpdated: (photo: PhotoSummary) => void
  onRefreshPeople: () => Promise<void>
  onToast: (msg: string, action?: ToastAction) => void
}

export const NasPhotoViewer: React.FC<NasPhotoViewerProps> = ({
  photos,
  index,
  total,
  hasMore = false,
  onLoadMore,
  publisher,
  readOnly,
  exportDisabled = false,
  photoRoot = '',
  persons,
  suspended,
  isSelected = false,
  onToggleSelect,
  onChangeIndex,
  onClose,
  onReveal,
  onExport,
  onFindSimilar,
  onSelectPerson,
  onPhotoUpdated,
  onRefreshPeople,
  onToast,
}) => {
  const photo = photos[index]
  const dialogRef = useRef<HTMLDivElement>(null)
  const zoomPhotoRef = useRef<HTMLDivElement>(null)
  const [offline, setOffline] = useState(false)
  const [showFaces, setShowFaces] = useState(true)
  const [showBgFaces, setShowBgFaces] = useState(false)
  const [onlyPendingFaces, setOnlyPendingFaces] = useState(false)
  const [loadedFaces, setLoadedFaces] = useState<{ photoId: string; includeBg: boolean; faces: FaceBox[] } | null>(null)
  const loadedFacesRef = useRef(loadedFaces)
  loadedFacesRef.current = loadedFaces
  const currentView = useRef({ id: photo?.id, showBgFaces })
  currentView.current = { id: photo?.id, showBgFaces }
  const bgReqSeqRef = useRef(0)
  const [loadingBg, setLoadingBg] = useState(false)
  const [nameInputs, setNameInputs] = useState<Record<string, string>>({})
  const [busyFace, setBusyFace] = useState('')
  const [focusedFaceId, setFocusedFaceId] = useState('')
  const pendingFocusNextRef = useRef('')
  const faceCardRefs = useRef<Record<string, HTMLDivElement | null>>({})
  const faceInputRefs = useRef<Record<string, HTMLInputElement | null>>({})
  const canEditFaces = publisher && !readOnly

  const [zoom, setZoom] = useState(1)
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const [dragging, setDragging] = useState(false)
  const [hover, setHover] = useState('')
  const [ready, setReady] = useState('')
  const [retry, setRetry] = useState(0)
  const [naturalRatioState, setNaturalRatioState] = useState<{ photoId: string; ratio: number } | null>(null)
  const prev = photos[index - 1]?.id
  const next = photos[index + 1]?.id
  const preview = (id: string, attempt = 0) => '/api/photos/' + id + '/preview?max_side=1800' + (attempt ? '&r=' + attempt : '')
  const reset = () => { setZoom(1); setPan({ x: 0, y: 0 }); setDragging(false) }

  useEffect(() => {
    dialogRef.current?.focus()
  }, [])

  useEffect(() => {
    reset()
    setOffline(false)
    setHover('')
    setFocusedFaceId('')
    setNameInputs({})
    setLoadedFaces(null)
    setNaturalRatioState(null)
    setOnlyPendingFaces(false)
    pendingFocusNextRef.current = ''
  }, [photo?.id])

  useEffect(() => {
    if (!photo || !photo.scanned) {
      bgReqSeqRef.current++
      setLoadedFaces(null)
      setLoadingBg(false)
      return
    }
    const needBg = publisher && showBgFaces
    const cur = loadedFacesRef.current
    const hasCurrent = cur?.photoId === photo.id
    const hasRequiredBg = !needBg || Boolean(hasCurrent && cur.includeBg)
    const needFg = photo.face_count > 0 && (photo.faces?.length ?? 0) === 0 && !hasCurrent
    if (hasRequiredBg && !needFg) {
      setLoadingBg(false)
      return
    }
    const seq = ++bgReqSeqRef.current
    const ctrl = new AbortController()
    setLoadingBg(true)
    api.getPhoto(photo.id, needBg, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted && seq === bgReqSeqRef.current && currentView.current.id === photo.id) {
          setLoadedFaces({ photoId: photo.id, includeBg: needBg, faces: res.faces ?? [] })
        }
      })
      .catch((e: any) => {
        if (!ctrl.signal.aborted && e?.name !== 'AbortError' && seq === bgReqSeqRef.current) {
          onToast(e.message || '加载本图人脸失败')
        }
      })
      .finally(() => {
        if (!ctrl.signal.aborted && seq === bgReqSeqRef.current) setLoadingBg(false)
      })
    return () => {
      bgReqSeqRef.current++
      ctrl.abort()
    }
  }, [photo?.id, photo?.scanned, photo?.face_count, photo?.faces?.length, publisher, showBgFaces, onToast])

  useEffect(() => {
    if (!photo) return
    let cancelled = false
    const img = new Image()
    img.onload = () => {
      const done = () => { if (!cancelled) setReady(photo.id) }
      if (typeof img.decode === 'function') img.decode().then(done, done)
      else done()
    }
    img.onerror = () => { if (!cancelled) { setReady(''); setOffline(true) } }
    img.src = preview(photo.id, retry)
    return () => {
      cancelled = true
      img.onerror = img.onload = null
      img.src = ''
    }
  }, [photo?.id, retry])

  // Debounce ±1 prefetch by 250ms and cancel stale preloads when stepping rapidly.
  useEffect(() => {
    const ids = [prev, next].filter((id): id is string => Boolean(id))
    if (!ids.length) return
    const imgs: HTMLImageElement[] = []
    const timer = window.setTimeout(() => {
      for (const id of ids) {
        const img = new Image()
        img.src = preview(id)
        imgs.push(img)
      }
    }, 250)
    return () => {
      window.clearTimeout(timer)
      for (const img of imgs) img.src = ''
    }
  }, [prev, next])

  // Focus & scroll face card into view when clicking a face box on the photo.
  useEffect(() => {
    if (!focusedFaceId || !showFaces) return
    const frame = requestAnimationFrame(() => {
      faceCardRefs.current[focusedFaceId]?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
      faceInputRefs.current[focusedFaceId]?.focus()
    })
    return () => cancelAnimationFrame(frame)
  }, [focusedFaceId, showFaces, onlyPendingFaces])

  const [advancing, setAdvancing] = useState(false)
  const pendingStepRef = React.useRef<number | null>(null)
  const stepTo = React.useCallback((nextIndex: number) => {
    pendingStepRef.current = null
    onChangeIndex(nextIndex)
  }, [onChangeIndex])
  const stepNext = React.useCallback(async () => {
    if (index < photos.length - 1) {
      stepTo(index + 1)
      return
    }
    if (!hasMore || !onLoadMore || advancing) return
    setAdvancing(true)
    const prevLen = photos.length
    pendingStepRef.current = prevLen
    try {
      await onLoadMore()
    } catch (e: any) {
      pendingStepRef.current = null
      onToast(e.message || '加载下一页失败')
    } finally {
      setAdvancing(false)
    }
  }, [index, photos.length, hasMore, onLoadMore, advancing, stepTo, onToast])
  useEffect(() => {
    if (pendingStepRef.current !== null && photos.length > pendingStepRef.current) {
      const target = pendingStepRef.current
      pendingStepRef.current = null
      onChangeIndex(target)
    }
  }, [photos.length, onChangeIndex])

  useEffect(() => {
    if (suspended) return
    const onKey = (e: KeyboardEvent) => {
      if (document.querySelector('dialog[open]')) return
      const target = e.target as HTMLElement | null
      const tag = target?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target?.isContentEditable || target?.closest('.person-combobox-menu')) return
      if (e.key === 'Escape') {
        pendingStepRef.current = null
        onClose()
      } else if (e.key === 'ArrowLeft' && index > 0) {
        stepTo(index - 1)
      } else if (e.key === 'ArrowRight' && (index < photos.length - 1 || hasMore)) {
        void stepNext()
      } else if (e.key === '+' || e.key === '=') {
        e.preventDefault()
        setZoom((z) => Math.min(4, Number((z + 0.5).toFixed(2))))
      } else if (e.key === '-' || e.key === '_') {
        e.preventDefault()
        setZoom((z) => {
          const nextZ = Math.max(1, Number((z - 0.5).toFixed(2)))
          if (nextZ === 1) {
            setPan({ x: 0, y: 0 })
          } else if (z > 1) {
            const scale = (nextZ - 1) / (z - 1)
            setPan((p) => ({ x: p.x * scale, y: p.y * scale }))
          }
          return nextZ
        })
      } else if (e.key === '0') {
        e.preventDefault()
        reset()
      } else if (e.key === ' ' && onToggleSelect && photo) {
        e.preventDefault()
        onToggleSelect(photo.id)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [suspended, index, photos.length, hasMore, stepTo, stepNext, onClose, onToggleSelect, photo])

  const currentLoaded = photo && loadedFaces?.photoId === photo.id ? loadedFaces : null
  const naturalRatio = photo && naturalRatioState?.photoId === photo.id ? naturalRatioState.ratio : null
  const allFaces = currentLoaded?.faces ?? (photo?.faces ?? [])
  const fgFaces = useMemo(() => sortFacesSpatially(allFaces.filter((f) => !f.is_background)), [allFaces])
  const pendingFgCount = useMemo(
    () => fgFaces.filter((f) => f.assignment_source === 'unassigned' || f.assignment_source === 'suggested').length,
    [fgFaces],
  )
  const effectiveOnlyPending = onlyPendingFaces && pendingFgCount > 0
  const visibleFgFaces = useMemo(
    () => (effectiveOnlyPending ? fgFaces.filter((f) => f.assignment_source === 'unassigned' || f.assignment_source === 'suggested') : fgFaces),
    [fgFaces, effectiveOnlyPending],
  )

  useEffect(() => {
    if (onlyPendingFaces && pendingFgCount === 0) setOnlyPendingFaces(false)
  }, [onlyPendingFaces, pendingFgCount])

  if (!photo) return null

  const refreshCurrent = async () => {
    const photoId = photo.id
    const isCurrent = currentView.current.id === photoId
    const wantBg = publisher && isCurrent && currentView.current.showBgFaces
    const seq = isCurrent ? ++bgReqSeqRef.current : -1
    let updated: PhotoSummary
    try {
      updated = await api.getPhoto(photoId, wantBg)
      if (seq !== -1 && currentView.current.id === photoId && seq === bgReqSeqRef.current) {
        setLoadedFaces({ photoId, includeBg: wantBg, faces: updated.faces ?? [] })
      }
    } finally {
      if (seq !== -1 && currentView.current.id === photoId && seq === bgReqSeqRef.current) {
        setLoadingBg(false)
      }
    }
    onPhotoUpdated({ ...updated, faces: (updated.faces ?? []).filter((f) => !f.is_background) })
    await onRefreshPeople()
  }

  const editFace = async (face: FaceBox, action: () => ReturnType<typeof api.assignFace>, message: string, advanceFocus = false) => {
    if (busyFace || readOnly) return
    if (advanceFocus) {
      const idxCur = fgFaces.findIndex((x) => x.id === face.id)
      const remaining = [...fgFaces.slice(idxCur + 1), ...fgFaces.slice(0, Math.max(0, idxCur))]
      const nextTarget = remaining.find((x) => !x.person_id)
      pendingFocusNextRef.current = nextTarget?.id ?? ''
    } else {
      pendingFocusNextRef.current = ''
    }
    setBusyFace(face.id)
    try {
      const edit = await action()
      await refreshCurrent()
      setNameInputs(prev => ({ ...prev, [face.id]: '' }))
      onToast(message, undoFaceAction(edit, refreshCurrent))
    } catch (e: any) {
      pendingFocusNextRef.current = ''
      onToast(await reviewFailure(e, refreshCurrent))
    } finally {
      setBusyFace('')
      const nextId = pendingFocusNextRef.current
      if (nextId) {
        pendingFocusNextRef.current = ''
        requestAnimationFrame(() => {
          setFocusedFaceId(nextId)
          setHover(nextId)
          faceCardRefs.current[nextId]?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
          faceInputRefs.current[nextId]?.focus()
        })
      }
    }
  }

  const background = (face: FaceBox) => editFace(face, () => api.toggleFaceBackground(face),
    face.is_background ? '已恢复为前景人脸' : '已将该人脸标为路人')

  const assignFace = (face: FaceBox, suggestion = false, explicitName?: string) => {
    const name = suggestion
      ? face.suggested_person_name
      : (explicitName ?? nameInputs[face.id] ?? face.person_name ?? face.suggested_person_name ?? '').trim()
    if (!name) return onToast('请输入或选择姓名')
    return editFace(face, () => api.assignFace(face, suggestion && face.suggested_person_id
      ? { person_id: face.suggested_person_id } : { person_name: name }), `已归类为「${name}」`, true)
  }

  const rejectFace = (face: FaceBox) => editFace(face,
    () => api.rejectFace(face, face.person_id || face.suggested_person_id || undefined), '已剔除该人物关联')

  const bgFaces = publisher && showBgFaces ? allFaces.filter((f) => f.is_background) : []
  const loadingHd = ready !== photo.id && !offline
  const displayFaceCount = fgFaces.length || (currentLoaded !== null || photo.faces?.length ? 0 : photo.face_count)

  const boundPan = (v: number, size: number, z: number) => Math.max(-size * (z - 1) / 2, Math.min(v, size * (z - 1) / 2))
  const panToFace = (f: FaceBox) => {
    const el = zoomPhotoRef.current
    if (!el) return
    const targetZoom = zoom > 1 ? zoom : (fgFaces.length >= 8 ? 2 : 1)
    if (targetZoom <= 1) return
    if (targetZoom !== zoom) setZoom(targetZoom)
    const fx = f.x + f.w * 0.5 - 0.5
    const fy = f.y + f.h * 0.5 - 0.5
    setPan({
      x: boundPan(-fx * el.clientWidth * targetZoom, el.clientWidth, targetZoom),
      y: boundPan(-fy * el.clientHeight * targetZoom, el.clientHeight, targetZoom),
    })
  }
  const zoomAround = (el: HTMLDivElement, clientX: number, clientY: number, nextZoom: number) => {
    if (nextZoom <= 1) {
      reset()
      return
    }
    const rect = el.getBoundingClientRect()
    const cx = rect.left + rect.width / 2
    const cy = rect.top + rect.height / 2
    const dx = clientX - cx
    const dy = clientY - cy
    const ratio = 1 - nextZoom / zoom
    setZoom(nextZoom)
    setPan({
      x: boundPan(pan.x + dx * ratio, el.clientWidth, nextZoom),
      y: boundPan(pan.y + dy * ratio, el.clientHeight, nextZoom),
    })
  }

  const relPath = photo.rel_path || [photo.batch_name, photo.file_name].filter(Boolean).join('/')
  const fullWinPath = joinWinPath(photoRoot, relPath)
  const subtitle = [
    photo.captured_at?.replace('T', ' '), photo.width && photo.height ? photo.width + ' × ' + photo.height : '', photo.rel_path || photo.batch_name,
    !photo.rel_path && photo.file_name,
    photo.person_names.join('、'),
    `${index + 1} / ${Math.max(photos.length, total ?? photos.length)}`,
  ].filter(Boolean).join(' · ')

  return (
    <div
      ref={dialogRef}
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      aria-label="原片预览"
      className="nas-viewer outline-none"
      onClick={onClose}
    >
      <div className="reader-top" onClick={(e) => e.stopPropagation()}>
        <span className="truncate" title={subtitle}>{subtitle}</span>
        <button
          type="button"
          className="icon-control"
          title={`复制完整路径：${fullWinPath}`}
          aria-label="复制完整路径"
          onClick={async () => {
            try {
              await copyText(fullWinPath)
              onToast(`已复制路径：${fullWinPath}`)
            } catch {
              onToast('复制路径失败')
            }
          }}
        >
          <Copy size={15} />
        </button>
        {onFindSimilar && (
          <button
            type="button"
            className="control subtle"
            title="在图库中查找与本图相似的画面"
            onClick={() => onFindSimilar(photo)}
          >
            <ScanSearch size={15} /> 相似画面
          </button>
        )}
        {onToggleSelect && (
          <button
            type="button"
            className={isSelected ? 'control tinted' : 'control subtle'}
            aria-pressed={isSelected}
            onClick={() => onToggleSelect(photo.id)}
            title="勾选用于批量导出（快捷键：空格）"
          >
            <CheckSquare size={15} /> {isSelected ? '已勾选' : '勾选'}
          </button>
        )}
        <button className="control secondary" onClick={() => onReveal(photo)} title="在文件夹中定位并选中原图">
          <FolderOpen size={15} /> 定位原图
        </button>
        <button className="control primary" disabled={exportDisabled} onClick={() => onExport(photo)}>
          <Share size={15} /> 导出本张
        </button>
        <button
          className={showFaces ? 'control tinted' : 'control subtle'}
          aria-pressed={showFaces}
          onClick={() => setShowFaces((v) => !v)}
        >
          <Users size={15} /> 人物 ({displayFaceCount})
        </button>
        <button className="icon-control" onClick={onClose} aria-label="关闭预览">
          <X size={19} />
        </button>
      </div>

      <div className="nas-viewer-body" onClick={(e) => e.stopPropagation()}>
        <div className="nas-viewer-stage">
          {loadingHd && (
            <span className="nas-hd-loading" role="status">
              <Loader2 size={13} className="animate-spin" /> 正在加载高清原图…
            </span>
          )}
          {index > 0 && (
            <button
              className="step-photo"
              style={{ left: 16 }}
              onClick={() => stepTo(index - 1)}
              aria-label="上一张"
            >
              <ChevronLeft size={19} />
            </button>
          )}
          <div
            ref={zoomPhotoRef}
            className="zoom-photo"
            title={zoom === 1 ? '双击或滚轮缩放' : '拖动平移，双击或按 0 复位'}
            style={{
              width: 'min(100cqw, ' + 100 * ((photo.width > 0 && photo.height > 0 ? photo.width / photo.height : naturalRatio) || 1.5) + 'cqh)',
              aspectRatio: String((photo.width > 0 && photo.height > 0 ? photo.width / photo.height : naturalRatio) || 1.5),
              transform: 'translate(' + pan.x + 'px,' + pan.y + 'px) scale(' + zoom + ')',
              cursor: zoom > 1 ? (dragging ? 'grabbing' : 'grab') : 'zoom-in',
            }}
            onWheel={(e) => {
              const nextZoom = Math.max(1, Math.min(4, Number((zoom - Math.sign(e.deltaY) * 0.25).toFixed(2))))
              zoomAround(e.currentTarget, e.clientX, e.clientY, nextZoom)
            }}
            onDoubleClick={(e) => {
              if (zoom === 1) zoomAround(e.currentTarget, e.clientX, e.clientY, 2)
              else reset()
            }}
            onPointerDown={(e) => {
              if (zoom > 1) {
                e.currentTarget.setPointerCapture(e.pointerId)
                setDragging(true)
              }
            }}
            onPointerUp={(e) => {
              if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId)
              setDragging(false)
            }}
            onPointerCancel={() => setDragging(false)}
            onPointerMove={(e) => {
              const el = e.currentTarget
              if (!el.hasPointerCapture(e.pointerId) || zoom <= 1) return
              setPan({
                x: boundPan(pan.x + e.movementX, el.clientWidth, zoom),
                y: boundPan(pan.y + e.movementY, el.clientHeight, zoom),
              })
            }}
          >
            <img
              draggable={false}
              alt={photo.file_name}
              src={ready === photo.id ? preview(photo.id, retry) : photo.thumb_url}
              onLoad={(e) => {
                const im = e.currentTarget
                if (im.naturalWidth > 0 && im.naturalHeight > 0) {
                  setNaturalRatioState({ photoId: photo.id, ratio: im.naturalWidth / im.naturalHeight })
                }
              }}
            />
            {showFaces && fgFaces.map((f, idxFace) => {
              const statusClass = f.assignment_source === 'manual' ? 'is-manual'
                : f.assignment_source === 'auto' ? 'is-auto'
                : f.assignment_source === 'suggested' ? 'is-suggested'
                : 'is-unassigned'
              const badgeText = f.person_name || (f.suggested_person_name ? `建议:${f.suggested_person_name}` : '')
              const isActiveFace = hover === f.id || focusedFaceId === f.id
              return (
                <span
                  key={f.id}
                  className={`face-box ${statusClass}${badgeText && fgFaces.length <= 12 ? ' show-badge' : ''}`}
                  data-active={isActiveFace}
                  title={f.person_name || (f.suggested_person_name ? `建议：${f.suggested_person_name}` : (publisher ? '点击标注此人脸' : '未命名人脸'))}
                  onPointerDown={(e) => e.stopPropagation()}
                  onMouseEnter={() => setHover(f.id)}
                  onMouseLeave={() => setHover('')}
                  onClick={(e) => {
                    e.stopPropagation()
                    setShowFaces(true)
                    if (onlyPendingFaces && f.assignment_source !== 'unassigned' && f.assignment_source !== 'suggested') {
                      setOnlyPendingFaces(false)
                    }
                    setHover(f.id)
                    setFocusedFaceId(f.id)
                  }}
                  onDoubleClick={(e) => e.stopPropagation()}
                  style={{ left: f.x * 100 + '%', top: f.y * 100 + '%', width: f.w * 100 + '%', height: f.h * 100 + '%' }}
                >
                  {fgFaces.length >= 3 && <span className="face-box-num">{idxFace + 1}</span>}
                  {badgeText && <span className="face-box-badge" data-label={badgeText} aria-hidden="true" />}
                </span>
              )
            })}
            {publisher && showFaces && showBgFaces && bgFaces.map((f) => (
              <span
                key={f.id}
                className="face-box is-bg"
                data-active={hover === f.id || focusedFaceId === f.id}
                title="已隐藏路人（点击定位）"
                onPointerDown={(e) => e.stopPropagation()}
                onMouseEnter={() => setHover(f.id)}
                onMouseLeave={() => setHover('')}
                onClick={(e) => {
                  e.stopPropagation()
                  setShowFaces(true)
                  setHover(f.id)
                  setFocusedFaceId(f.id)
                }}
                onDoubleClick={(e) => e.stopPropagation()}
                style={{ left: f.x * 100 + '%', top: f.y * 100 + '%', width: f.w * 100 + '%', height: f.h * 100 + '%' }}
              />
            ))}
          </div>
          {zoom > 1 && <button className="zoom-reset" onClick={reset}>{zoom}× · 复位</button>}
          {(index < photos.length - 1 || hasMore) && (
            <button
              className="step-photo"
              style={{ right: 16 }}
              disabled={advancing}
              onClick={() => void stepNext()}
              aria-label="下一张"
            >
              <ChevronRight size={19} />
            </button>
          )}
          {offline && (
            <p className="nas-offline-banner">
              原片暂时不可用，正在显示索引缩略图。{navigator.onLine ? '请检查 NAS 连接或更新索引。' : '本机网络已断开。'}
              <button className="underline" onClick={() => { setOffline(false); setRetry((n) => n + 1) }}>重试</button>
            </p>
          )}
        </div>

        {showFaces && (
          <aside className="nas-face-pane" aria-label={publisher ? '本图人物标注' : '本图人物名单'}>
            <div className="nas-face-pane-head">
              <div>
                <h3>本图人物</h3>
                <span>{photo.scanned ? `${displayFaceCount} 张人脸` : '待后台识别'}</span>
              </div>
              {publisher && photo.scanned && (
                <button
                  type="button"
                  className={showBgFaces ? 'nas-bg-toggle active' : 'nas-bg-toggle'}
                  aria-pressed={showBgFaces}
                  disabled={loadingBg}
                  onClick={() => setShowBgFaces((v) => !v)}
                >
                  {loadingBg ? '加载中…' : '显示路人'}
                </button>
              )}
            </div>
            {publisher && fgFaces.length >= 3 && pendingFgCount > 0 && (
              <div className="mode-segment mb-3 w-full">
                <button
                  type="button"
                  className="flex-1"
                  aria-pressed={!effectiveOnlyPending}
                  onClick={() => setOnlyPendingFaces(false)}
                >
                  全部 ({fgFaces.length})
                </button>
                <button
                  type="button"
                  className="flex-1"
                  aria-pressed={effectiveOnlyPending}
                  onClick={() => setOnlyPendingFaces(true)}
                >
                  仅看待处理 ({pendingFgCount})
                </button>
              </div>
            )}
            {publisher && readOnly && <p className="text-xs text-gray-500 mb-2">后台写入任务完成后可修改人物。</p>}
            {!photo.scanned ? (
              <p className="text-xs text-gray-500 leading-relaxed">
                照片已导入，后台人脸识别完成后会自动显示人脸列表。
              </p>
            ) : loadingBg && fgFaces.length === 0 ? (
              <p className="text-xs text-gray-500 leading-relaxed flex items-center gap-1.5">
                <Loader2 size={13} className="animate-spin" /> 正在加载本图人脸…
              </p>
            ) : fgFaces.length === 0 && bgFaces.length === 0 ? (
              <p className="text-xs text-gray-500 leading-relaxed">
                {publisher
                  ? (showBgFaces ? '未检测到任何人脸。' : '未检测到前景人物。可点右上角「显示路人」检查是否误过滤。')
                  : '本图暂无已识别的前景人物。'}
              </p>
            ) : (
              <div className="space-y-3">
                {visibleFgFaces.map((f) => {
                  const faceNumber = fgFaces.findIndex((x) => x.id === f.id) + 1
                  const val = nameInputs[f.id] ?? ''
                  const label = f.person_name || (f.suggested_person_name ? `建议：${f.suggested_person_name}` : '未命名')
                  return (
                    <div
                      key={f.id}
                      ref={(el) => { faceCardRefs.current[f.id] = el }}
                      className="nas-face-card"
                      data-active={hover === f.id || focusedFaceId === f.id}
                      onMouseEnter={() => setHover(f.id)}
                      onMouseLeave={() => setHover('')}
                      onClick={() => {
                        setFocusedFaceId(f.id)
                        panToFace(f)
                      }}
                    >
                      <div className="flex items-center gap-2.5">
                        <div className="relative shrink-0">
                          <AvatarImg
                            src={f.crop_url}
                            name={f.person_name || f.suggested_person_name || ''}
                            retryKey={retry}
                            className="w-12 h-12 rounded-full object-cover shrink-0 bg-gray-100"
                            fallbackClassName="w-12 h-12 rounded-full shrink-0 text-base"
                          />
                          {fgFaces.length >= 3 && (
                            <span className="absolute -top-1 -left-1 px-1 min-w-[16px] h-4 rounded-full bg-gray-800/85 text-white text-[10px] leading-4 text-center">
                              {faceNumber}
                            </span>
                          )}
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="text-sm font-medium text-gray-900 truncate">
                            {!publisher && f.person_id && onSelectPerson ? (
                              <button
                                type="button"
                                className="text-blue-700 hover:underline truncate max-w-full text-left"
                                onClick={(e) => { e.stopPropagation(); onSelectPerson(f.person_id!) }}
                              >
                                {label}
                              </button>
                            ) : label}
                          </div>
                          <div className="text-xs text-gray-500">
                            {f.assignment_source === 'manual' ? '已确认'
                              : f.assignment_source === 'auto' ? `自动归类 ${Math.round(f.confidence * 100)}%`
                              : f.assignment_source === 'suggested' ? `待确认 ${Math.round(f.confidence * 100)}%`
                              : '未归类'}
                          </div>
                        </div>
                        {publisher && (f.person_id || f.suggested_person_id) && (
                          <button
                            disabled={!canEditFaces || !!busyFace}
                            onClick={(e) => { e.stopPropagation(); void rejectFace(f) }}
                            title="剔除误判"
                            className="icon-control"
                            aria-label="剔除误判"
                          >
                            <UserX size={15} />
                          </button>
                        )}
                      </div>
                      {publisher && (
                        <>
                          <div className="c-tools" onClick={(e) => e.stopPropagation()}>
                            {f.suggested_person_name && <button disabled={!canEditFaces || !!busyFace} onClick={() => void assignFace(f, true)}>确认建议</button>}
                            <button disabled={!canEditFaces || !!busyFace} onClick={() => void background(f)}>标为路人</button>
                          </div>
                          <div className="flex gap-1.5 mt-2" onClick={(e) => e.stopPropagation()}>
                            <PersonCombobox
                              persons={persons}
                              inputRef={(el) => { faceInputRefs.current[f.id] = el }}
                              disabled={!canEditFaces || !!busyFace}
                              value={val}
                              onChange={(nextVal) => setNameInputs((prev) => ({ ...prev, [f.id]: nextVal }))}
                              onSubmitEnter={(submittedName) => void assignFace(f, false, submittedName)}
                              placeholder={f.person_name ? '修改姓名…' : '输入或选择姓名…'}
                              className="px-2.5 py-1 text-xs border border-gray-200 rounded-lg bg-white"
                            />
                            <button
                              disabled={!canEditFaces || !!busyFace || !val.trim()}
                              onClick={() => void assignFace(f)}
                              className="px-2.5 py-1 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-medium flex items-center gap-1 shrink-0"
                            >
                              <Check size={12} /> 保存
                            </button>
                          </div>
                        </>
                      )}
                    </div>
                  )
                })}
                {publisher && showBgFaces && bgFaces.length > 0 && (
                  <div className="pt-2 border-t border-gray-200 space-y-2">
                    <div className="text-xs font-medium text-amber-800">已隐藏路人 ({bgFaces.length})</div>
                    {bgFaces.map((f) => (
                      <div
                        key={f.id}
                        ref={(el) => { faceCardRefs.current[f.id] = el }}
                        className="nas-face-card flex items-center gap-2.5"
                        data-active={hover === f.id || focusedFaceId === f.id}
                        onMouseEnter={() => setHover(f.id)}
                        onMouseLeave={() => setHover('')}
                        onClick={() => { setFocusedFaceId(f.id); panToFace(f) }}
                      >
                        <AvatarImg
                          src={f.crop_url}
                          retryKey={retry}
                          className="w-10 h-10 rounded-full object-cover shrink-0 bg-gray-100 opacity-80"
                          fallbackClassName="w-10 h-10 rounded-full shrink-0 text-xs"
                        />
                        <div className="min-w-0 flex-1 text-xs text-gray-600">路人人脸</div>
                        <button
                          type="button"
                          disabled={!canEditFaces || !!busyFace}
                          onClick={(e) => { e.stopPropagation(); void background(f) }}
                          className="px-2.5 py-1 rounded-lg bg-blue-50 hover:bg-blue-100 text-blue-700 text-xs font-medium shrink-0"
                        >
                          恢复前景
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </aside>
        )}
      </div>
    </div>
  )
}

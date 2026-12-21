import React, { useEffect, useRef, useState } from 'react'
import { Check, CheckSquare, ChevronLeft, ChevronRight, Copy, FolderOpen, Loader2, Share, Users, UserX, X } from 'lucide-react'
import { api } from '../api'
import type { FaceBox, PersonOut, PhotoSummary } from '../types'

interface NasPhotoViewerProps {
  photos: PhotoSummary[]
  index: number
  total?: number
  hasMore?: boolean
  onLoadMore?: () => Promise<void>
  publisher: boolean
  readOnly: boolean
  persons: PersonOut[]
  suspended: boolean
  isSelected?: boolean
  onToggleSelect?: (photoId: string) => void
  onChangeIndex: (idx: number) => void
  onClose: () => void
  onReveal: (photo: PhotoSummary) => void
  onExport: (photo: PhotoSummary) => void
  onPhotoUpdated: (photo: PhotoSummary) => void
  onRefreshPeople: () => Promise<void>
  onToast: (msg: string, action?: { label: string; onClick: () => void | Promise<void> }) => void
}

export const NasPhotoViewer: React.FC<NasPhotoViewerProps> = ({
  photos,
  index,
  total,
  hasMore = false,
  onLoadMore,
  publisher,
  readOnly,
  persons,
  suspended,
  isSelected = false,
  onToggleSelect,
  onChangeIndex,
  onClose,
  onReveal,
  onExport,
  onPhotoUpdated,
  onRefreshPeople,
  onToast,
}) => {
  const photo = photos[index]
  const dialogRef = useRef<HTMLDivElement>(null)
  const [offline, setOffline] = useState(false)
  const [showFaces, setShowFaces] = useState(publisher)
  const [showBgFaces, setShowBgFaces] = useState(false)
  const [bgLoadedFaces, setBgLoadedFaces] = useState<FaceBox[] | null>(null)
  const [loadingBg, setLoadingBg] = useState(false)
  const [nameInputs, setNameInputs] = useState<Record<string, string>>({})
  const [busyFace, setBusyFace] = useState('')
  const [focusedFaceId, setFocusedFaceId] = useState('')
  const faceCardRefs = useRef<Record<string, HTMLDivElement | null>>({})
  const faceInputRefs = useRef<Record<string, HTMLInputElement | null>>({})

  const [zoom, setZoom] = useState(1)
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const [dragging, setDragging] = useState(false)
  const [hover, setHover] = useState('')
  const [ready, setReady] = useState('')
  const [retry, setRetry] = useState(0)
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
    setBgLoadedFaces(null)
  }, [photo?.id])

  useEffect(() => {
    if (!photo || !publisher || !showBgFaces) {
      setBgLoadedFaces(null)
      setLoadingBg(false)
      return
    }
    let cancelled = false
    setLoadingBg(true)
    api.getPhoto(photo.id, true)
      .then((res) => {
        if (!cancelled) setBgLoadedFaces(res.faces ?? [])
      })
      .catch((e: any) => {
        if (!cancelled) onToast(e.message || '加载路人人脸失败')
      })
      .finally(() => {
        if (!cancelled) setLoadingBg(false)
      })
    return () => { cancelled = true }
  }, [photo?.id, publisher, showBgFaces, onToast])

  useEffect(() => {
    if (!photo) return
    const img = new Image()
    img.onload = () => setReady(photo.id)
    img.onerror = () => { setReady(''); setOffline(true) }
    img.src = preview(photo.id, retry)
    return () => {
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
  }, [focusedFaceId, showFaces])

  const [advancing, setAdvancing] = useState(false)
  const stepNext = React.useCallback(async () => {
    if (index < photos.length - 1) {
      onChangeIndex(index + 1)
      return
    }
    if (!hasMore || !onLoadMore || advancing) return
    setAdvancing(true)
    const prevLen = photos.length
    try {
      await onLoadMore()
      // Effect below advances automatically once photos.length grows
      pendingStepRef.current = prevLen
    } catch (e: any) {
      onToast(e.message || '加载下一页失败')
    } finally {
      setAdvancing(false)
    }
  }, [index, photos.length, hasMore, onLoadMore, advancing, onChangeIndex, onToast])
  const pendingStepRef = React.useRef<number | null>(null)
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
      const target = e.target as HTMLElement | null
      const tag = target?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target?.isContentEditable) return
      if (e.key === 'Escape') {
        onClose()
      } else if (e.key === 'ArrowLeft' && index > 0) {
        onChangeIndex(index - 1)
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
  }, [suspended, index, photos.length, hasMore, stepNext, onChangeIndex, onClose, onToggleSelect, photo])

  if (!photo) return null

  const refreshCurrent = async () => {
    const updated = await api.getPhoto(photo.id, showBgFaces)
    if (showBgFaces) {
      setBgLoadedFaces(updated.faces ?? [])
      onPhotoUpdated({ ...updated, faces: (updated.faces ?? []).filter((f) => !f.is_background) })
    } else {
      setBgLoadedFaces(null)
      onPhotoUpdated(updated)
    }
    await onRefreshPeople()
  }

  const background = async (id: string, restoring = false) => {
    if (busyFace || readOnly) return
    setBusyFace(id)
    try {
      await api.toggleFaceBackground(id, true)
      await refreshCurrent()
      if (restoring) {
        onToast('已恢复为前景人脸')
      } else {
        onToast('已将该人脸标为路人', {
          label: '撤销',
          onClick: async () => {
            await api.toggleFaceBackground(id, true)
            await refreshCurrent()
            onToast('已撤销路人标记')
          },
        })
      }
    } catch (e: any) {
      onToast(e.message)
    } finally {
      setBusyFace('')
    }
  }

  const assignFace = async (face: FaceBox, suggestion = false) => {
    if (busyFace || readOnly) return
    const name = suggestion ? face.suggested_person_name : (nameInputs[face.id] ?? face.person_name ?? face.suggested_person_name ?? '').trim()
    if (!name) return onToast('请输入或选择姓名')
    setBusyFace(face.id)
    try {
      await api.assignFace(face.id, { ...(suggestion && face.suggested_person_id ? { person_id: face.suggested_person_id } : { person_name: name }), async_retrain: true })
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

  const allFaces = showBgFaces && bgLoadedFaces ? bgLoadedFaces : (photo.faces ?? [])
  const fgFaces = allFaces.filter((f) => !f.is_background)
  const bgFaces = showBgFaces ? allFaces.filter((f) => f.is_background) : []
  const loadingHd = ready !== photo.id && !offline

  const boundPan = (v: number, size: number, z: number) => Math.max(-size * (z - 1) / 2, Math.min(v, size * (z - 1) / 2))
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
          title={`复制相对路径：${relPath}`}
          aria-label="复制相对路径"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(relPath)
              onToast(`已复制路径：${relPath}`)
            } catch {
              onToast('复制路径失败')
            }
          }}
        >
          <Copy size={15} />
        </button>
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
              onClick={() => onChangeIndex(index - 1)}
              aria-label="上一张"
            >
              <ChevronLeft size={19} />
            </button>
          )}
          <div
            className="zoom-photo"
            title={zoom === 1 ? '双击或滚轮缩放' : '拖动平移，双击或按 0 复位'}
            style={{
              width: 'min(100cqw, ' + 100 * (photo.width / photo.height || 1.5) + 'cqh)',
              aspectRatio: String(photo.width / photo.height || 1.5),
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
            <img draggable={false} alt={photo.file_name} src={ready === photo.id ? preview(photo.id, retry) : photo.thumb_url} />
            {publisher && showFaces && fgFaces.map((f) => (
              <span
                key={f.id}
                className="face-box"
                data-active={hover === f.id || focusedFaceId === f.id}
                title={f.person_name || (f.suggested_person_name ? `建议：${f.suggested_person_name}` : '点击标注此人脸')}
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
            {publisher && showFaces && showBgFaces && bgFaces.map((f) => (
              <span
                key={f.id}
                className="face-box is-bg"
                data-active={hover === f.id || focusedFaceId === f.id}
                title="已隐藏路人（点击定位）"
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

        {publisher && showFaces && (
          <aside className="nas-face-pane" aria-label="本图人物标注">
            <div className="nas-face-pane-head">
              <div>
                <h3>本图人物</h3>
                <span>{photo.scanned ? `${fgFaces.length} 张人脸` : '待后台识别'}</span>
              </div>
              {photo.scanned && (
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
            {readOnly && <p className="text-xs text-gray-500 mb-2">后台写入任务完成后可修改人物。</p>}
            {!photo.scanned ? (
              <p className="text-xs text-gray-500 leading-relaxed">
                照片已导入，后台人脸识别完成后会自动显示人脸列表。
              </p>
            ) : fgFaces.length === 0 && bgFaces.length === 0 ? (
              <p className="text-xs text-gray-500 leading-relaxed">
                {showBgFaces ? '未检测到任何人脸。' : '未检测到前景人物。可点右上角「显示路人」检查是否误过滤。'}
              </p>
            ) : (
              <div className="space-y-3">
                {fgFaces.map((f) => {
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
                    >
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
                      <div className="c-tools">
                        {f.suggested_person_name && <button disabled={readOnly || !!busyFace} onClick={() => assignFace(f, true)}>确认建议</button>}
                        <button disabled={readOnly || !!busyFace} onClick={() => background(f.id)}>标为路人</button>
                      </div>
                      <div className="flex gap-1.5 mt-2">
                        <input
                          ref={(el) => { faceInputRefs.current[f.id] = el }}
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
                {showBgFaces && bgFaces.length > 0 && (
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
                      >
                        {f.crop_url ? (
                          <img src={f.crop_url} alt="" className="w-10 h-10 rounded-full object-cover shrink-0 bg-gray-100 opacity-80" />
                        ) : (
                          <div className="w-10 h-10 rounded-full bg-gray-100 shrink-0" />
                        )}
                        <div className="min-w-0 flex-1 text-xs text-gray-600">路人人脸</div>
                        <button
                          type="button"
                          disabled={readOnly || !!busyFace}
                          onClick={() => void background(f.id, true)}
                          className="px-2.5 py-1 rounded-lg bg-blue-50 hover:bg-blue-100 text-blue-700 text-xs font-medium shrink-0"
                        >
                          恢复前景
                        </button>
                      </div>
                    ))}
                  </div>
                )}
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

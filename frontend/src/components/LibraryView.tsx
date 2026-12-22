import React, { useEffect, useState } from 'react'
import { Calendar, CheckSquare, FolderOpen, FolderPlus, Loader2, Sparkles, X } from 'lucide-react'
import { api } from '../api'
import { FolderExplorer } from './FolderExplorer'
import { EmptyAlbum, PhotoGrid } from './PhotoGrid'
import type { PersonOut, PhotoSummary, TimelineYear } from '../types'
import type { FolderTreeData } from '../utils/folderTree'

interface LibraryViewProps {
  active?: boolean
  revision?: number
  filters: {
    sortOrder:'desc'|'asc'; setSortOrder:(v:'desc'|'asc')=>void
    dateFrom:string; dateTo:string; setDateFrom:(v:string)=>void; setDateTo:(v:string)=>void
    onlyRaw:boolean; setOnlyRaw:(v:boolean)=>void
    personMode:'all'|'any'; setPersonMode:(v:'all'|'any')=>void
  }
  selectionKey:string
  searchQuery?: string
  canClear:boolean
  selectedIds?: string[]
  onSelectionChange?: (ids: string[]) => void
  onExportIds:(ids:string[])=>void
  scrollTopRef?: React.MutableRefObject<number>
  reader: boolean
  publisher: boolean
  total: number
  hasMore: boolean
  loadingPhotos?: boolean
  loadingMore: boolean
  onMore: () => void
  photos: PhotoSummary[]
  hasPhotos: boolean
  banner?: React.ReactNode
  activeFolder: string
  folderTree: FolderTreeData
  hasCrossFilter: boolean
  includeSubfolders: boolean
  effectiveDirectOnly: boolean
  onSetIncludeSubfolders: (v: boolean) => void
  onSelectFolder: (path: string) => void
  onScanFolder: (path: string) => void
  onExportFolder: (path: string) => void
  selectedPersons?: PersonOut[]
  selectedRoleTag?: string
  pendingAnalysisCount?: number
  jobBusy?: boolean
  onClearPersons?: () => void
  onRemovePerson?: (id: string) => void
  onClearRoleTag?: () => void
  onClearSearch?: () => void
  onClearFolder?: () => void
  onClearAllFilters?: () => void
  onAnalyzePending?: () => void
  onReveal?: (photo: PhotoSummary) => void
  onOpenReview: (index: number) => void
  onOpenImport: () => void
}

function monthRange(ym: string): [string, string] {
  const [y, m] = ym.split('-').map(Number)
  const lastDay = new Date(y, m, 0).getDate()
  return [`${ym}-01`, `${ym}-${String(lastDay).padStart(2, '0')}`]
}

export const LibraryView: React.FC<LibraryViewProps> = ({
  active = true,
  revision = 0,
  filters:f,selectionKey,searchQuery='',canClear,selectedIds,onSelectionChange,onExportIds,scrollTopRef,reader,
  publisher,
  total,
  hasMore,
  loadingPhotos = false,
  loadingMore,
  onMore,
  photos,
  hasPhotos,
  banner,
  activeFolder,
  folderTree,
  hasCrossFilter,
  includeSubfolders,
  effectiveDirectOnly,
  onSetIncludeSubfolders,
  onSelectFolder,
  onScanFolder,
  onExportFolder,
  selectedPersons = [],
  selectedRoleTag = '',
  pendingAnalysisCount = 0,
  jobBusy = false,
  onClearPersons,
  onRemovePerson,
  onClearRoleTag,
  onClearSearch,
  onClearFolder,
  onClearAllFilters,
  onAnalyzePending,
  onReveal,
  onOpenReview,
  onOpenImport,
}) => {
  const [fillCrop, setFillCrop] = useState(() => {
    try { return localStorage.getItem('npc_grid_fill_crop') === '1' } catch { return false }
  })
  const [denseGrid, setDenseGrid] = useState(() => {
    try { return localStorage.getItem('npc_grid_dense') === '1' } catch { return false }
  })
  const toggleFillCrop = () => setFillCrop((v) => {
    const next = !v
    try { localStorage.setItem('npc_grid_fill_crop', next ? '1' : '0') } catch {}
    return next
  })
  const toggleDenseGrid = () => setDenseGrid((v) => {
    const next = !v
    try { localStorage.setItem('npc_grid_dense', next ? '1' : '0') } catch {}
    return next
  })
  const [localSelected, setLocalSelected] = React.useState(new Set<string>())
  const selected = React.useMemo(
    () => (selectedIds !== undefined ? new Set(selectedIds) : localSelected),
    [selectedIds, localSelected],
  )
  const [selectMode, setSelectMode] = useState(false)
  const [timeline, setTimeline] = useState<TimelineYear[]>([])
  const [expandedYear, setExpandedYear] = useState('')
  const anchor = React.useRef('')
  const anchorSelected = React.useRef(true)
  const scrollRef = React.useRef<HTMLElement>(null)
  const prevSelectionKey = React.useRef(selectionKey)

  const updateSelected = React.useCallback((next: Set<string>) => {
    if (selectedIds === undefined) setLocalSelected(next)
    onSelectionChange?.([...next])
  }, [selectedIds, onSelectionChange])

  const clear = React.useCallback(() => {
    anchor.current = ''
    anchorSelected.current = true
    updateSelected(new Set())
  }, [updateSelected])

  React.useLayoutEffect(() => {
    if (prevSelectionKey.current !== selectionKey) {
      prevSelectionKey.current = selectionKey
      clear()
      setSelectMode(false)
    }
  }, [selectionKey, clear])

  const selectedPersonIdsKey = selectedPersons.map(p => p.id).join(',')
  const prevActiveRef = React.useRef(active)

  React.useLayoutEffect(() => {
    const wasActive = prevActiveRef.current
    prevActiveRef.current = active
    const el = scrollRef.current
    if (!el || banner || !active) return
    if ((!wasActive || scrollTopRef?.current) && scrollTopRef && scrollTopRef.current > 0) {
      el.scrollTop = scrollTopRef.current
      el.dispatchEvent(new Event('scroll'))
    }
  }, [active, banner, scrollTopRef])

  useEffect(() => {
    const el = scrollRef.current
    if (!el || banner || !active) return
    const handleScroll = () => {
      if (!active || el.clientHeight === 0) return
      if (scrollTopRef) scrollTopRef.current = el.scrollTop
      if (
        el.scrollTop > 20
        && !loadingMore
        && !loadingPhotos
        && hasMore
        && el.scrollHeight - el.scrollTop - el.clientHeight < 500
      ) {
        onMore()
      }
    }
    el.addEventListener('scroll', handleScroll, { passive: true })
    return () => el.removeEventListener('scroll', handleScroll)
  }, [active, banner, activeFolder, selectedRoleTag, selectedPersonIdsKey, loadingMore, loadingPhotos, hasMore, onMore, scrollTopRef])

  useEffect(() => {
    if (banner || !hasPhotos) { setTimeline([]); return }
    const ctrl = new AbortController()
    const personIdList = selectedPersonIdsKey ? selectedPersonIdsKey.split(',') : []
    api.getTimeline(activeFolder, personIdList, f.personMode, ctrl.signal, selectedRoleTag, searchQuery, f.onlyRaw, effectiveDirectOnly)
      .then(res => {
        if (ctrl.signal.aborted) return
        setTimeline(res.years)
        if (res.years.length === 1 && res.years[0].months.length > 1) {
          setExpandedYear(res.years[0].year)
        } else {
          setExpandedYear(prev => (res.years.some(y => y.year === prev) ? prev : ''))
        }
      })
      .catch(() => {})
    return () => ctrl.abort()
  }, [banner, hasPhotos, activeFolder, effectiveDirectOnly, selectedPersonIdsKey, selectedRoleTag, f.personMode, searchQuery, f.onlyRaw, revision])

  React.useEffect(() => {
    if (!canClear || (!selected.size && !selectMode)) return
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !document.querySelector('dialog[open]')) {
        clear()
        setSelectMode(false)
      }
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [canClear, selected.size, selectMode, clear])

  const pick = (index: number, range: boolean) => {
    const next = new Set(selected)
    const id = photos[index].id
    const start = range ? photos.findIndex(p => p.id === anchor.current) : -1
    if (start >= 0) {
      const slice = photos.slice(Math.min(start, index), Math.max(start, index) + 1)
      const shouldAdd = anchorSelected.current && !(next.has(id) && slice.every(p => next.has(p.id)))
      slice.forEach(p => {
        if (shouldAdd) next.add(p.id)
        else next.delete(p.id)
      })
      anchor.current = id
      anchorSelected.current = shouldAdd
    } else {
      const adding = !next.has(id)
      if (adding) next.add(id)
      else next.delete(id)
      anchor.current = id
      anchorSelected.current = adding
    }
    updateSelected(next)
  }

  if (!banner && !hasPhotos && !photos.length && !loadingPhotos) {
    return (
      <EmptyAlbum
        title={reader ? '同步 NAS 人物索引' : '建立 NAS 人物索引'}
        hint={
          reader
            ? '连接 NAS 后同步索引，即可按姓名查找照片。'
            : '扫描共享目录，先极速导入预览，再后台自动识别人物。原片留在 NAS。'
        }
      >
        {!reader && (
          <button className="control primary" disabled={jobBusy} onClick={onOpenImport}>
            <FolderPlus size={16} />扫描 NAS 图库
          </button>
        )}
      </EmptyAlbum>
    )
  }

  const roleLabel = selectedRoleTag === '__uncategorized__' ? '未分类' : selectedRoleTag
  const heading = selectedRoleTag
    ? `分类：${roleLabel}` + (activeFolder ? ` · ${activeFolder}` : '')
    : selectedPersons.length > 0
      ? (selectedPersons.length > 4 ? selectedPersons.length + ' 位人物' : selectedPersons.map((p) => p.name).join(f.personMode === 'any' ? ' 或 ' : ' + ')) + (activeFolder ? ` · ${activeFolder}` : '')
      : (activeFolder || '所有照片')

  const hasExtraFilters = Boolean(f.dateFrom || f.dateTo || f.onlyRaw)
  const hasAnyFilter = Boolean(activeFolder || selectedPersons.length > 0 || selectedRoleTag || searchQuery.trim() || hasExtraFilters)
  const showTimeline = !banner && timeline.length >= 1 && (timeline.length > 1 || timeline[0].months.length > 1)
  const activeYearObj = timeline.find(y => y.year === expandedYear)
  const activeFolderNode = activeFolder ? folderTree.nodes.get(activeFolder.toLowerCase()) : undefined
  const subfolders = activeFolder ? (activeFolderNode?.children ?? []) : folderTree.roots
  const activeFolderTotalCount = activeFolderNode?.count ?? 0
  const showExplorer = !banner && folderTree.nodes.size > 0 && (Boolean(activeFolder) || !hasCrossFilter)

  return (
    <main ref={scrollRef} className={selected.size ? 'album-scroll pb-24' : 'album-scroll'} key={banner ? "visual" : JSON.stringify([activeFolder, selectedRoleTag, selectedPersonIdsKey])}>
      {banner ?? <div className="page-heading">
        <div className="min-w-0">
          <h1 title={heading}>{heading}</h1>
          <div className="page-meta">
            {effectiveDirectOnly && activeFolderTotalCount > total ? (
              <span>{total.toLocaleString()} 张直属照片（含子目录共 {activeFolderTotalCount.toLocaleString()} 张）</span>
            ) : (
              <span>{total.toLocaleString()} 张照片</span>
            )}
            <span>{reader ? 'NAS 工作站（只读）' : 'NAS 工作站'}</span>
            {publisher && pendingAnalysisCount > 0 && (
              <span className="text-blue-700">待后台识别 {pendingAnalysisCount} 张</span>
            )}
          </div>
        </div>
        <div className="page-actions">
          {(selectedPersons.length > 0 || selectedRoleTag) && hasExtraFilters && (
            <button
              className="control subtle text-amber-800"
              onClick={() => { f.setDateFrom(''); f.setDateTo(''); f.setOnlyRaw(false); setExpandedYear('') }}
            >
              <X size={14} /> 清除附加日期/RAW筛选
            </button>
          )}
          {selectedRoleTag && onClearRoleTag && (
            <button className="control subtle" onClick={onClearRoleTag}>
              <X size={14} /> 清除分类筛选
            </button>
          )}
          {selectedPersons.length > 0 && onClearPersons && (
            <button className="control subtle" onClick={onClearPersons}>
              <X size={14} /> 清除人物筛选
            </button>
          )}
          {publisher && pendingAnalysisCount > 0 && !jobBusy && onAnalyzePending && (
            <button className="control tinted" onClick={onAnalyzePending}>
              <Sparkles size={15} /> 继续后台识别 ({pendingAnalysisCount})
            </button>
          )}
        </div>
      </div>}

      {!banner && <div className="c-tools">
        {selectedRoleTag && (
          <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-blue-50 text-blue-700 border border-blue-200 font-medium">
            分类：{roleLabel}
            {onClearRoleTag && (
              <button
                type="button"
                aria-label="清除分类筛选"
                title="清除分类筛选"
                onClick={onClearRoleTag}
                className="!p-0 !bg-transparent !text-blue-700 hover:!text-blue-900 inline-flex items-center"
              >
                <X size={13} />
              </button>
            )}
          </span>
        )}
        <button onClick={()=>f.setSortOrder(f.sortOrder==='desc'?'asc':'desc')}>{f.sortOrder==='desc'?'最新拍摄':'最早拍摄'}</button>
        <input aria-label="起始日期" type="date" max={f.dateTo} value={f.dateFrom} onChange={e=>f.setDateFrom(e.target.value)}/>至
        <input aria-label="结束日期" type="date" min={f.dateFrom} value={f.dateTo} onChange={e=>f.setDateTo(e.target.value)}/>
        {(f.dateFrom||f.dateTo)&&<button onClick={()=>{f.setDateFrom('');f.setDateTo('');setExpandedYear('')}}>清除日期</button>}
        <button aria-pressed={f.onlyRaw} onClick={()=>f.setOnlyRaw(!f.onlyRaw)}>仅 RAW</button>
        {selectedPersons.length>1 && (
          <div className="mode-segment" role="group" aria-label="多人物筛选模式">
            <button type="button" aria-pressed={f.personMode==='all'} onClick={()=>f.setPersonMode('all')}>合照(同时出现)</button>
            <button type="button" aria-pressed={f.personMode==='any'} onClick={()=>f.setPersonMode('any')}>任一人物</button>
          </div>
        )}
        <button
          type="button"
          aria-pressed={selectMode}
          onClick={() => setSelectMode(v => !v)}
          title="开启后点击照片即可直接勾选；平时也可按住 Ctrl 点击勾选"
          className="inline-flex items-center gap-1"
        >
          <CheckSquare size={13} /> 批量选择
        </button>
        <button
          type="button"
          aria-pressed={fillCrop}
          onClick={toggleFillCrop}
          title={fillCrop ? '当前铺满网格（偏上保头顶），点击切换为完整比例' : '当前完整比例，点击切换为铺满网格（竖图偏上构图）'}
        >
          {fillCrop ? '铺满网格' : '完整比例'}
        </button>
        <button
          type="button"
          aria-pressed={denseGrid}
          onClick={toggleDenseGrid}
          title="切换网格紧凑度"
        >
          {denseGrid ? '紧凑网格' : '标准网格'}
        </button>
      </div>}

      {!banner && (searchQuery.trim() || selectedPersons.length > 0 || selectedRoleTag || activeFolder) && (
        <div className="filter-chips" aria-label="当前生效筛选">
          {searchQuery.trim() && (
            <span className="filter-chip">
              搜索：{searchQuery.trim()}
              {onClearSearch && <button type="button" aria-label="清除搜索词" onClick={onClearSearch}><X size={12} /></button>}
            </span>
          )}
          {activeFolder && (
            <span className="filter-chip">
              目录：{activeFolder}
              {onClearFolder && <button type="button" aria-label="清除目录筛选" onClick={onClearFolder}><X size={12} /></button>}
            </span>
          )}
          {selectedRoleTag && (
            <span className="filter-chip">
              分类：{roleLabel}
              {onClearRoleTag && <button type="button" aria-label="清除分类筛选" onClick={onClearRoleTag}><X size={12} /></button>}
            </span>
          )}
          {selectedPersons.map((p) => (
            <span key={p.id} className="filter-chip">
              {p.name}
              {onRemovePerson && <button type="button" aria-label={`移除人物 ${p.name}`} onClick={() => onRemovePerson(p.id)}><X size={12} /></button>}
            </span>
          ))}
          {hasAnyFilter && onClearAllFilters && (
            <button type="button" className="text-xs text-gray-500 hover:text-blue-700 underline ml-1" onClick={() => { setExpandedYear(''); onClearAllFilters() }}>
              清空全部筛选
            </button>
          )}
        </div>
      )}

      {showTimeline && (
        <div className="pb-3 space-y-1.5 text-xs">
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="text-gray-500 flex items-center gap-1"><Calendar size={12} /> 时间轴：</span>
            <button
              type="button"
              className={`px-2 py-0.5 rounded-full border ${!f.dateFrom && !f.dateTo ? 'bg-blue-600 text-white border-blue-600' : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'}`}
              onClick={() => { f.setDateFrom(''); f.setDateTo(''); setExpandedYear('') }}
            >
              全部
            </button>
            {timeline.map((yr) => {
              const isYearActive = f.dateFrom.startsWith(yr.year) && f.dateTo.startsWith(yr.year)
              return (
                <button
                  key={yr.year}
                  type="button"
                  className={`px-2 py-0.5 rounded-full border ${isYearActive ? 'bg-blue-600 text-white border-blue-600' : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50'}`}
                  onClick={() => {
                    if (isYearActive) {
                      f.setDateFrom('')
                      f.setDateTo('')
                      setExpandedYear('')
                    } else {
                      setExpandedYear(yr.year)
                      f.setDateFrom(`${yr.year}-01-01`)
                      f.setDateTo(`${yr.year}-12-31`)
                    }
                  }}
                >
                  {yr.year}年 ({yr.count.toLocaleString()})
                </button>
              )
            })}
          </div>
          {activeYearObj && activeYearObj.months.length > 0 && (
            <div className="flex items-center gap-1.5 flex-wrap pl-14">
              {activeYearObj.months.map((m) => {
                const [from, to] = monthRange(m.ym)
                const active = f.dateFrom === from && f.dateTo === to
                return (
                  <button
                    key={m.ym}
                    type="button"
                    className={`px-2 py-0.5 rounded-full border ${active ? 'bg-blue-100 text-blue-800 border-blue-300 font-medium' : 'bg-gray-50 text-gray-600 border-gray-200 hover:bg-gray-100'}`}
                    onClick={() => {
                      if (active) {
                        f.setDateFrom('')
                        f.setDateTo('')
                      } else {
                        f.setDateFrom(from)
                        f.setDateTo(to)
                      }
                    }}
                  >
                    {m.month}月 ({m.count})
                  </button>
                )
              })}
            </div>
          )}
        </div>
      )}

      {showExplorer && (
        <FolderExplorer
          active={active}
          revision={revision}
          folderTree={folderTree}
          activeFolder={activeFolder}
          hasCrossFilter={hasCrossFilter}
          includeSubfolders={includeSubfolders}
          onSetIncludeSubfolders={onSetIncludeSubfolders}
          publisher={publisher}
          busy={jobBusy}
          onSelectFolder={onSelectFolder}
          onScanFolder={onScanFolder}
          onExportFolder={onExportFolder}
        />
      )}

      {!!selected.size && <div className="c-tools selection-bar">
        <span>已选 {selected.size} 张</span>
        <button onClick={()=>updateSelected(new Set(photos.map(p=>p.id)))}>全选已加载</button>
        <button className="selection-primary" disabled={jobBusy} onClick={()=>onExportIds([...selected])}>导出已选</button>
        <button onClick={clear}>取消选择</button>
      </div>}
      {photos.length === 0 ? banner ? (
        <EmptyAlbum title="没有找到相似的照片" hint="可尝试更完整的参考图，或切换到全部照片。" />
      ) : loadingPhotos ? (
        <div className="people-notice" role="status">
          <Loader2 size={16} className="animate-spin mr-1.5" /> 正在加载照片…
        </div>
      ) : effectiveDirectOnly ? (
        <div className="explorer-direct-empty" role="status">
          <div className="explorer-direct-empty-text">
            <FolderOpen size={18} className="shrink-0 text-blue-600" aria-hidden />
            <span>
              当前文件夹无直属照片 · 下属 {subfolders.length} 个子文件夹共有 {activeFolderTotalCount} 张照片
            </span>
          </div>
          {activeFolderTotalCount > 0 && (
            <button
              type="button"
              className="control primary"
              onClick={() => onSetIncludeSubfolders(true)}
            >
              显示全部子目录照片 ({activeFolderTotalCount} 张)
            </button>
          )}
        </div>
      ) : (
        <EmptyAlbum
          title="没有符合条件的照片"
          hint={selectedPersons.length > 1 && f.personMode === 'all'
            ? '所选人物在当前条件下没有同框合照，可切换为「任一人物」查看他们各自的照片，或清空筛选。'
            : '尝试切换文件夹，或清除人物筛选和搜索词。'}
        >
          <div className="flex items-center gap-2 flex-wrap justify-center">
            {selectedPersons.length > 1 && f.personMode === 'all' && (
              <button type="button" className="control primary" onClick={() => f.setPersonMode('any')}>
                切换为「任一人物」查看各自照片
              </button>
            )}
            {hasAnyFilter && onClearAllFilters && (
              <button type="button" className="control secondary" onClick={() => { setExpandedYear(''); onClearAllFilters() }}>
                一键清空全部筛选
              </button>
            )}
          </div>
        </EmptyAlbum>
      ) : (
        <>
          {showExplorer && subfolders.length > 0 && !hasCrossFilter && (
            <div className="explorer-photos-heading">
              <span>
                {effectiveDirectOnly
                  ? `本层直属照片 (${total})`
                  : activeFolder
                    ? `全部照片 · 含子目录 (${total})`
                    : `全部照片 (${total})`}
              </span>
            </div>
          )}
          <PhotoGrid selected={selected} pick={pick} selectMode={selectMode} fillCrop={fillCrop} dense={denseGrid} revision={revision} photos={photos} onOpen={onOpenReview} onReveal={onReveal} />
          {hasMore && (
            <button onClick={onMore} disabled={loadingMore} className="control more">
              {loadingMore ? '加载中…' : `继续加载 · 已显示 ${photos.length} / ${Math.max(photos.length, total)} 张`}
            </button>
          )}
        </>
      )}
    </main>
  )
}

import React from 'react'
import { FolderPlus, Sparkles, X } from 'lucide-react'
import { EmptyAlbum, PhotoGrid } from './PhotoGrid'
import type { PersonOut, PhotoSummary } from '../types'

interface LibraryViewProps {
  filters: {
    sortOrder:'desc'|'asc'; setSortOrder:(v:'desc'|'asc')=>void
    dateFrom:string; dateTo:string; setDateFrom:(v:string)=>void; setDateTo:(v:string)=>void
    onlyRaw:boolean; setOnlyRaw:(v:boolean)=>void
    personMode:'all'|'any'; setPersonMode:(v:'all'|'any')=>void
  }
  selectionKey:string
  canClear:boolean
  onExportIds:(ids:string[])=>void
  reader: boolean
  publisher: boolean
  total: number
  loadingMore: boolean
  onMore: () => void
  photos: PhotoSummary[]
  hasPhotos: boolean
  banner?: React.ReactNode
  activeFolder: string
  selectedPersons?: PersonOut[]
  pendingAnalysisCount?: number
  jobBusy?: boolean
  onClearPersons?: () => void
  onAnalyzePending?: () => void
  onReveal?: (photo: PhotoSummary) => void
  onOpenReview: (index: number) => void
  onOpenImport: () => void
}

export const LibraryView: React.FC<LibraryViewProps> = ({
  filters:f,selectionKey,canClear,onExportIds,reader,
  publisher,
  total,
  loadingMore,
  onMore,
  photos,
  hasPhotos,
  banner,
  activeFolder,
  selectedPersons = [],
  pendingAnalysisCount = 0,
  jobBusy = false,
  onClearPersons,
  onAnalyzePending,
  onReveal,
  onOpenReview,
  onOpenImport,
}) => {
  const [selected,setSelected] = React.useState(new Set<string>())
  const anchor = React.useRef('')
  const clear = React.useCallback(()=>{anchor.current='';setSelected(new Set())},[])
  React.useLayoutEffect(clear,[selectionKey,clear])
  React.useEffect(()=>{
    if (!canClear || !selected.size) return
    const key=(e:KeyboardEvent)=>{if(e.key==='Escape' && !document.querySelector('dialog[open]')) clear()}
    window.addEventListener('keydown',key)
    return ()=>window.removeEventListener('keydown',key)
  },[canClear,selected,clear])
  const pick=(index:number,range:boolean)=>{
    const next=new Set(selected)
    const id=photos[index].id
    const start=range ? photos.findIndex(p=>p.id===anchor.current) : -1
    if(start>=0) photos.slice(Math.min(start,index),Math.max(start,index)+1).forEach(p=>next.add(p.id))
    else {
      if(next.has(id)) next.delete(id)
      else next.add(id)
      anchor.current=id
    }
    setSelected(next)
  }
  if (!banner && !hasPhotos && !photos.length) {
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
          <button className="control primary" onClick={onOpenImport}>
            <FolderPlus size={16} />扫描 NAS 图库
          </button>
        )}
      </EmptyAlbum>
    )
  }

  const heading = selectedPersons.length > 0
    ? selectedPersons.map((p) => p.name).join(' + ') + (activeFolder ? ` · ${activeFolder}` : '')
    : (activeFolder || '所有照片')

  return (
    <main className="album-scroll" key={banner ? "visual" : JSON.stringify([activeFolder, selectedPersons.map(p => p.id)])}>
      {banner ?? <div className="page-heading">
        <div className="min-w-0">
          <h1 title={heading}>{heading}</h1>
          <div className="page-meta">
            <span>{total.toLocaleString()} 张照片</span>
            <span>{reader ? 'NAS 工作站（只读）' : 'NAS 工作站'}</span>
            {publisher && pendingAnalysisCount > 0 && (
              <span className="text-blue-700">待后台识别 {pendingAnalysisCount} 张</span>
            )}
          </div>
        </div>
        <div className="page-actions">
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
        <button onClick={()=>f.setSortOrder(f.sortOrder==='desc'?'asc':'desc')}>{f.sortOrder==='desc'?'最新拍摄':'最早拍摄'}</button>
        <input aria-label="起始日期" type="date" max={f.dateTo} value={f.dateFrom} onChange={e=>f.setDateFrom(e.target.value)}/>至
        <input aria-label="结束日期" type="date" min={f.dateFrom} value={f.dateTo} onChange={e=>f.setDateTo(e.target.value)}/>
        {(f.dateFrom||f.dateTo)&&<button onClick={()=>{f.setDateFrom('');f.setDateTo('')}}>清除日期</button>}
        <button aria-pressed={f.onlyRaw} onClick={()=>f.setOnlyRaw(!f.onlyRaw)}>仅 RAW</button>
        {selectedPersons.length>1 && <button onClick={()=>f.setPersonMode(f.personMode==='all'?'any':'all')}>{f.personMode==='all'?'合照(全部)':'任一人物'}</button>}
      </div>}
      {!!selected.size && <div className="c-tools selection-bar">
        <span>已选 {selected.size} 张</span>
        <button onClick={()=>setSelected(new Set(photos.map(p=>p.id)))}>全选已加载</button>
        <button disabled={jobBusy} onClick={()=>onExportIds([...selected])}>导出已选</button>
        <button onClick={clear}>取消选择</button>
      </div>}
      {photos.length === 0 ? banner ? (
        <EmptyAlbum title="没有找到相似的照片" hint="可尝试更完整的参考图，或切换到全部照片。" />
      ) : (
        <EmptyAlbum title="没有符合条件的照片" hint="尝试切换文件夹，或清除人物筛选和搜索词。" />
      ) : (
        <>
          <PhotoGrid selected={selected} pick={pick} photos={photos} onOpen={onOpenReview} onReveal={onReveal} />
          {photos.length < total && (
            <button onClick={onMore} disabled={loadingMore} className="control more">
              {loadingMore ? '加载中…' : `继续加载 · 已显示 ${photos.length} / ${total} 张`}
            </button>
          )}
        </>
      )}
    </main>
  )
}

import React from 'react'
import { FolderOpen } from 'lucide-react'
import type { PhotoSummary } from '../types'

type GridProps = {
  selected:Set<string>
  pick:(i:number,range:boolean)=>void
  selectMode?: boolean
  fillCrop?: boolean
  dense?: boolean
  revision?: number
  photos: PhotoSummary[]
  onOpen: (index: number) => void
  onReveal?: (photo: PhotoSummary) => void
}

export function PhotoGrid({ selected, pick, selectMode = false, fillCrop = false, dense = false, revision = 0, photos, onOpen, onReveal }: GridProps) {
  const grid=React.useRef<HTMLDivElement>(null)
  const [brokenThumbs, setBrokenThumbs] = React.useState<Set<string>>(() => new Set())
  React.useEffect(() => {
    setBrokenThumbs((prev) => (prev.size ? new Set() : prev))
  }, [photos, revision])
  const virtual=photos.length>80
  const [windowRows,setRows]=React.useState({start:0,end:80,top:0,bottom:0})
  React.useLayoutEffect(()=>{
    if(!virtual) return
    const el=grid.current
    const root=el?.closest('.album-scroll')
    if(!el || !root) return
    let frame=0
    const update=()=>{
      frame=0
      const style=getComputedStyle(el)
      const widths=style.gridTemplateColumns.split(' ')
      const cols=widths.length
      const colW=parseFloat(widths[0])
      if(!colW || colW <= 0 || root.clientHeight <= 0) return
      const captionEl=el.querySelector<HTMLElement>('.photo-caption')
      const captionH=captionEl
        ? captionEl.getBoundingClientRect().height + (parseFloat(getComputedStyle(captionEl).marginTop) || 0)
        : (window.innerWidth >= 1700 ? 34 : 32)
      const pitch=colW*2/3+captionH+(parseFloat(style.rowGap)||0)
      if(!pitch) return
      const y=root.getBoundingClientRect().top-el.getBoundingClientRect().top
      const rows=Math.ceil(photos.length/cols)
      const first=Math.min(rows-1,Math.max(0,Math.floor(y/pitch)-4))
      const last=Math.min(rows,Math.max(first+1,Math.ceil((y+root.clientHeight)/pitch)+4))
      const next={start:first*cols,end:last*cols,top:first*pitch,bottom:(rows-last)*pitch}
      setRows(prev=>prev.start===next.start && prev.end===next.end && prev.top===next.top && prev.bottom===next.bottom ? prev : next)
    }
    const schedule=()=>{if(!frame) frame=requestAnimationFrame(update)}
    const observer=new ResizeObserver(schedule)
    observer.observe(el)
    observer.observe(root)
    root.addEventListener('scroll', schedule, { passive: true })
    root.addEventListener('npc-grid-recalc', schedule)
    update()
    return () => {
      observer.disconnect()
      root.removeEventListener('scroll', schedule)
      root.removeEventListener('npc-grid-recalc', schedule)
      cancelAnimationFrame(frame)
    }
  },[virtual,photos.length,dense])
  const {start,end,top,bottom}=windowRows
  const gridClass = ['photo-grid', selectMode ? 'select-mode' : '', dense ? 'dense' : ''].filter(Boolean).join(' ')
  return (
    <div ref={grid} className={gridClass} style={virtual?{paddingTop:top,paddingBottom:bottom,overflowAnchor:'none'}:{overflowAnchor:'none'}}>
      {(virtual?photos.slice(start,end):photos).map((photo, i) => {
        const index=virtual?start+i:i
        const people = photo.person_names.join('、')
        const status = !photo.scanned ? '待后台识别人脸' : ''
        const detail = [photo.batch_name, photo.file_name, people, status].filter(Boolean).join('\n')
        return (
          <article data-pick={selected.has(photo.id)?'P':undefined} key={photo.id} className="photo-tile">
            <div className="photo-frame">
              <button
                className="photo-open"
                type="button"
                onClick={(e) => {
                  if (e.ctrlKey || e.metaKey) {
                    e.preventDefault()
                    pick(index, false)
                  } else if (selectMode || (e.shiftKey && selected.size > 0)) {
                    e.preventDefault()
                    pick(index, e.shiftKey)
                  } else {
                    onOpen(index)
                  }
                }}
                title={detail}
              >
                {brokenThumbs.has(photo.id) ? (
                  <div className="tile-img-fallback" aria-label={photo.file_name}>缩略图暂不可用</div>
                ) : (
                  <img
                    src={photo.thumb_url}
                    alt={photo.file_name}
                    loading="lazy"
                    decoding="async"
                    className={fillCrop ? 'crop-top' : (photo.height > 0 && Math.abs(photo.width / photo.height - 1.5) > 0.08 ? 'uncropped' : '')}
                    onError={() => setBrokenThumbs((prev) => {
                      if (prev.has(photo.id)) return prev
                      const next = new Set(prev)
                      next.add(photo.id)
                      return next
                    })}
                  />
                )}
              </button>
              <button className="tile-check" role="checkbox" aria-checked={selected.has(photo.id)} aria-label={'选择 '+photo.file_name}
                onClick={e=>{e.stopPropagation();pick(index,e.shiftKey)}}>{selected.has(photo.id)?'✓':''}</button>
              {onReveal && (
                <div className="tile-actions nas-actions">
                  <button
                    type="button"
                    title="在文件夹中定位并选中原图"
                    aria-label={'定位原图 ' + photo.file_name}
                    onClick={(e) => { e.stopPropagation(); onReveal(photo) }}
                  >
                    <FolderOpen size={15} />
                  </button>
                </div>
              )}
              {photo.similarity != null && <span className="match-badge">
                {Math.round(photo.similarity * 100)}% {photo.match_label}
              </span>}
              {photo.has_raw && <div className="tile-info"><span>RAW</span></div>}
            </div>
            <div className="photo-caption" title={detail}>
              <span className="truncate">{photo.file_name}</span>
              <span className="tile-note truncate">{people}</span>
            </div>
          </article>
        )
      })}
    </div>
  )
}

export function EmptyAlbum({ title, hint, children }: { title: string; hint: string; children?: React.ReactNode }) {
  return (
    <div className="empty-album">
      <div className="empty-illustration" aria-hidden>
        <svg viewBox="0 0 136 101" fill="none">
          <rect x="13" y="26" width="89" height="64" rx="7" transform="rotate(-13 13 26)" fill="#fff" stroke="#d8dce3" />
          <rect x="18" y="29" width="80" height="53" rx="4" transform="rotate(-13 18 29)" fill="#ffe2b9" />
          <g transform="rotate(7 79 53)">
            <rect x="31" y="16" width="93" height="70" rx="7" fill="white" stroke="#d6dce5" />
            <rect x="36" y="21" width="83" height="56" rx="4" fill="#cce4ff" />
            <circle cx="94" cy="38" r="7" fill="#fffefa" />
            <path d="M36 61 64 36 Q66 34 69 37L106 77H40Q36 77 36 73Z" fill="#7fb1ee" />
            <path d="M36 69 61 59 Q70 55 78 61L88 67 100 57 Q106 52 112 56L119 60V73Q119 77 115 77H40Q36 77 36 73Z" fill="#427dd4" />
          </g>
        </svg>
      </div>
      <h2>{title}</h2>
      <p>{hint}</p>
      {children}
    </div>
  )
}

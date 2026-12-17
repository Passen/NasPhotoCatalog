import React from 'react'
import { FolderOpen } from 'lucide-react'
import type { PhotoSummary } from '../types'

type GridProps = {
  photos: PhotoSummary[]
  onOpen: (index: number) => void
  onReveal?: (photo: PhotoSummary) => void
}

export function PhotoGrid({ photos, onOpen, onReveal }: GridProps) {
  return (
    <div className="photo-grid">
      {photos.map((photo, index) => {
        const people = photo.person_names.join('、')
        const status = !photo.scanned ? '待后台识别人脸' : ''
        const detail = [photo.batch_name, photo.file_name, people, status].filter(Boolean).join('\n')
        return (
          <article key={photo.id} className="photo-tile">
            <div className="photo-frame">
              <button className="photo-open" type="button" onClick={() => onOpen(index)} title={detail}>
                <img
                  src={photo.thumb_url}
                  alt={photo.file_name}
                  loading="lazy"
                  decoding="async"
                  className={photo.height > 0 && Math.abs(photo.width / photo.height - 1.5) > 0.08 ? 'uncropped' : ''}
                />
              </button>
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

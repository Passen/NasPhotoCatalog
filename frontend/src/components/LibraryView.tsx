import React from 'react'
import { FolderPlus, Sparkles, X } from 'lucide-react'
import { EmptyAlbum, PhotoGrid } from './PhotoGrid'
import type { PersonOut, PhotoSummary } from '../types'

interface LibraryViewProps {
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
  reader,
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
            <span>{reader ? 'NAS 查阅' : 'NAS 维护'}</span>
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

      {photos.length === 0 ? banner ? (
        <EmptyAlbum title="没有找到相似的照片" hint="可尝试更完整的参考图，或切换到全部照片。" />
      ) : (
        <EmptyAlbum title="没有符合条件的照片" hint="尝试切换文件夹，或清除人物筛选和搜索词。" />
      ) : (
        <>
          <PhotoGrid photos={photos} onOpen={onOpenReview} onReveal={onReveal} />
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

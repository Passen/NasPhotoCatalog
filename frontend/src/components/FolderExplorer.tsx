import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowUp,
  ChevronDown,
  ChevronRight,
  Folder,
  FolderOpen,
  LayoutGrid,
  List,
  RefreshCw,
  Search,
  Share,
  X,
} from 'lucide-react'
import { getFolderAncestors, type Branch, type FolderTreeData } from '../utils/folderTree'

const EXPLORER_MODE_KEY = 'npc_explorer_mode'
type ExplorerViewMode = 'cards' | 'list'

export interface FolderExplorerProps {
  active?: boolean
  revision?: number
  folderTree: FolderTreeData
  activeFolder: string
  hasCrossFilter: boolean
  includeSubfolders: boolean
  onSetIncludeSubfolders: (v: boolean) => void
  publisher: boolean
  busy: boolean
  onSelectFolder: (path: string) => void
  onScanFolder: (path: string) => void
  onExportFolder: (path: string) => void
}

export const FolderExplorer = React.memo(function FolderExplorer({
  active = true,
  revision = 0,
  folderTree,
  activeFolder,
  hasCrossFilter,
  includeSubfolders,
  onSetIncludeSubfolders,
  publisher,
  busy,
  onSelectFolder,
  onScanFolder,
  onExportFolder,
}: FolderExplorerProps) {
  const [viewMode, setViewMode] = useState<ExplorerViewMode>(() => {
    try {
      return localStorage.getItem(EXPLORER_MODE_KEY) === 'list' ? 'list' : 'cards'
    } catch {
      return 'cards'
    }
  })
  const [collapsed, setCollapsed] = useState(false)
  const [subQuery, setSubQuery] = useState('')
  const [brokenCovers, setBrokenCovers] = useState<Set<string>>(() => new Set())
  const wrapRef = useRef<HTMLElement>(null)

  const updateViewMode = useCallback((mode: ExplorerViewMode) => {
    setViewMode(mode)
    try { localStorage.setItem(EXPLORER_MODE_KEY, mode) } catch { /* ignore */ }
  }, [])

  useEffect(() => {
    setSubQuery('')
    setCollapsed(false)
  }, [activeFolder])

  useEffect(() => {
    setBrokenCovers((prev) => (prev.size ? new Set() : prev))
  }, [folderTree, revision])

  const activeNode = activeFolder ? folderTree.nodes.get(activeFolder.toLowerCase()) : undefined
  const ancestors = useMemo(
    () => getFolderAncestors(folderTree, activeFolder),
    [folderTree, activeFolder],
  )
  const subfolders: Branch[] = activeFolder ? (activeNode?.children ?? []) : folderTree.roots
  const parentPath = activeNode?.parent?.path ?? ''

  const activeFolderTotalCount = activeNode?.count ?? 0
  const directPhotoCount = useMemo(() => {
    if (!activeNode) return 0
    if (typeof activeNode.direct_count === 'number') return activeNode.direct_count
    const childSum = activeNode.children.reduce((sum, c) => sum + c.count, 0)
    return Math.max(0, activeNode.count - childSum)
  }, [activeNode])

  const showSubfolderSection = subfolders.length > 0 && !hasCrossFilter
  const showScopeSwitch = Boolean(activeFolder && subfolders.length > 0 && !hasCrossFilter)
  const showSubfilter = subfolders.length > 24

  useEffect(() => {
    if (!showSubfilter && subQuery) setSubQuery('')
  }, [showSubfilter, subQuery])

  const trimmedQuery = showSubfilter ? subQuery.trim().toLowerCase() : ''
  const filteredSubfolders = useMemo(() => {
    if (!trimmedQuery) return subfolders
    return subfolders.filter(
      (node) => node.label.toLowerCase().includes(trimmedQuery) || node.path.toLowerCase().includes(trimmedQuery),
    )
  }, [subfolders, trimmedQuery])

  const hasFolders = folderTree.nodes.size > 0
  useEffect(() => {
    const el = wrapRef.current
    if (!el) return
    const root = el.closest('.album-scroll')
    if (!root) return
    const notify = () => root.dispatchEvent(new Event('npc-grid-recalc'))
    let prevHeight = el.getBoundingClientRect().height
    const observer = new ResizeObserver(() => {
      const nextHeight = el.getBoundingClientRect().height
      if (Math.abs(nextHeight - prevHeight) > 0.5) {
        prevHeight = nextHeight
        notify()
      }
    })
    observer.observe(el)
    return () => {
      observer.disconnect()
      notify()
    }
  }, [hasFolders])

  const markCoverBroken = useCallback((path: string) => {
    setBrokenCovers((prev) => {
      if (prev.has(path)) return prev
      const next = new Set(prev)
      next.add(path)
      return next
    })
  }, [])

  useEffect(() => {
    if (!active || !activeFolder) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (!e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.key !== 'ArrowUp') return
      if (document.querySelector('dialog[open]')) return
      if (document.querySelector('.nas-viewer')) return
      if (e.target instanceof Element && e.target.closest('input,textarea,select,[contenteditable=true]')) return
      e.preventDefault()
      onSelectFolder(parentPath)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [active, activeFolder, parentPath, onSelectFolder])

  if (!hasFolders) return null

  return (
    <section ref={wrapRef} className="explorer-wrap" aria-label="文件夹浏览">
      <div className="explorer-bar">
        <div className="explorer-nav">
          {activeFolder && (
            <button
              type="button"
              className="explorer-up-btn"
              aria-label="返回上一级"
              title="返回上一级 (Alt+↑)"
              onClick={() => onSelectFolder(parentPath)}
            >
              <ArrowUp size={15} />
              <span>返回上一级</span>
            </button>
          )}
          <nav aria-label="文件夹路径" className="explorer-crumbs">
            <button
              type="button"
              className={!activeFolder ? 'explorer-crumb current' : 'explorer-crumb'}
              aria-current={!activeFolder ? 'location' : undefined}
              onClick={() => { if (activeFolder) onSelectFolder('') }}
            >
              <FolderOpen size={14} />
              <span>全部文件夹</span>
            </button>
            {ancestors.length > 0 ? ancestors.map((seg, idx) => {
              const isLast = idx === ancestors.length - 1
              return (
                <React.Fragment key={seg.path}>
                  <ChevronRight size={13} className="explorer-crumb-sep" aria-hidden />
                  <button
                    type="button"
                    className={isLast ? 'explorer-crumb current' : 'explorer-crumb'}
                    aria-current={isLast ? 'location' : undefined}
                    title={seg.path}
                    onClick={() => { if (!isLast) onSelectFolder(seg.path) }}
                  >
                    <span>{seg.label}</span>
                  </button>
                </React.Fragment>
              )
            }) : activeFolder ? (
              <>
                <ChevronRight size={13} className="explorer-crumb-sep" aria-hidden />
                <span className="explorer-crumb current" aria-current="location" title={activeFolder}>
                  <span>{activeFolder}</span>
                </span>
              </>
            ) : null}
          </nav>
        </div>

        {(showScopeSwitch || showSubfolderSection) && (
          <div className="explorer-controls">
            {showScopeSwitch && (
              <div className="mode-segment explorer-scope-segment" role="group" aria-label="照片显示范围">
                <button
                  type="button"
                  aria-pressed={!includeSubfolders}
                  onClick={() => onSetIncludeSubfolders(false)}
                >
                  仅看本层 ({directPhotoCount})
                </button>
                <button
                  type="button"
                  aria-pressed={includeSubfolders}
                  onClick={() => onSetIncludeSubfolders(true)}
                >
                  含子目录 ({activeFolderTotalCount})
                </button>
              </div>
            )}
            {showSubfolderSection && (
              <>
                <div className="mode-segment explorer-view-segment" role="group" aria-label="子文件夹视图模式">
                  <button
                    type="button"
                    aria-pressed={viewMode === 'cards'}
                    aria-label="封面卡片"
                    title="封面卡片视图"
                    onClick={() => updateViewMode('cards')}
                  >
                    <LayoutGrid size={13} />
                    <span>封面卡片</span>
                  </button>
                  <button
                    type="button"
                    aria-pressed={viewMode === 'list'}
                    aria-label="紧凑列表"
                    title="紧凑列表视图"
                    onClick={() => updateViewMode('list')}
                  >
                    <List size={13} />
                    <span>紧凑列表</span>
                  </button>
                </div>
                <button
                  type="button"
                  className="explorer-collapse-btn"
                  aria-expanded={!collapsed}
                  aria-label={collapsed ? '展开子文件夹' : '收起子文件夹'}
                  onClick={() => setCollapsed((v) => !v)}
                >
                  {collapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                  <span>子文件夹 ({subfolders.length})</span>
                </button>
              </>
            )}
          </div>
        )}
      </div>

      {showSubfolderSection && !collapsed && (
        <div className="explorer-body">
          {showSubfilter && (
            <div className="explorer-subfilter">
              <Search size={14} className="explorer-subfilter-icon" aria-hidden />
              <input
                type="search"
                aria-label="筛选当前层子文件夹"
                placeholder={`筛选当前层 ${subfolders.length} 个子文件夹...`}
                value={subQuery}
                onChange={(e) => setSubQuery(e.target.value)}
              />
              {subQuery && (
                <button
                  type="button"
                  className="explorer-subfilter-clear"
                  aria-label="清空子文件夹筛选"
                  onClick={() => setSubQuery('')}
                >
                  <X size={13} />
                </button>
              )}
              {trimmedQuery && (
                <span className="explorer-subfilter-count">
                  匹配 {filteredSubfolders.length} / {subfolders.length}
                </span>
              )}
            </div>
          )}

          {filteredSubfolders.length === 0 ? (
            <div className="explorer-subfilter-empty">
              当前层没有匹配「{subQuery.trim()}」的子文件夹
            </div>
          ) : viewMode === 'cards' ? (
            <div className="explorer-grid">
              {filteredSubfolders.map((node) => {
                const hasCover = Boolean(node.cover_thumb_url) && !brokenCovers.has(node.path)
                return (
                  <div key={node.path} className="explorer-card">
                    <button
                      type="button"
                      className="explorer-card-main"
                      aria-label={'打开文件夹 ' + node.path}
                      title={node.path}
                      onClick={() => onSelectFolder(node.path)}
                    >
                      <div className="explorer-cover">
                        {hasCover ? (
                          <img
                            src={node.cover_thumb_url}
                            alt=""
                            loading="lazy"
                            decoding="async"
                            onError={() => markCoverBroken(node.path)}
                          />
                        ) : (
                          <div className="explorer-cover-fallback" aria-hidden>
                            <Folder size={34} />
                          </div>
                        )}
                        {node.children.length > 0 && (
                          <span className="explorer-badge-sub">{node.children.length} 个子文件夹</span>
                        )}
                        <span className="explorer-badge-count">{node.count} 张</span>
                      </div>
                      <div className="explorer-card-body">
                        <span className="explorer-card-title" title={node.path}>{node.label}</span>
                      </div>
                    </button>
                    <div className="explorer-card-actions">
                      <button
                        type="button"
                        title="导出此文件夹"
                        aria-label={'导出文件夹 ' + node.path}
                        disabled={busy}
                        onClick={() => onExportFolder(node.path)}
                      >
                        <Share size={13} />
                      </button>
                      {publisher && (
                        <button
                          type="button"
                          title="刷新扫描"
                          aria-label={'刷新扫描此文件夹 ' + node.path}
                          disabled={busy}
                          onClick={() => onScanFolder(node.path)}
                        >
                          <RefreshCw size={13} />
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          ) : (
            <div className="explorer-list">
              {filteredSubfolders.map((node) => {
                const hasCover = Boolean(node.cover_thumb_url) && !brokenCovers.has(node.path)
                return (
                  <div key={node.path} className="explorer-row">
                    <button
                      type="button"
                      className="explorer-row-main"
                      aria-label={'打开文件夹 ' + node.path}
                      title={node.path}
                      onClick={() => onSelectFolder(node.path)}
                    >
                      <span className="explorer-row-thumb" aria-hidden>
                        {hasCover ? (
                          <img
                            src={node.cover_thumb_url}
                            alt=""
                            loading="lazy"
                            decoding="async"
                            onError={() => markCoverBroken(node.path)}
                          />
                        ) : (
                          <Folder size={15} />
                        )}
                      </span>
                      <span className="explorer-row-name" title={node.path}>{node.label}</span>
                      {node.children.length > 0 && (
                        <span className="explorer-row-sub">{node.children.length} 个子目录</span>
                      )}
                      <span className="explorer-row-count">{node.count} 张</span>
                    </button>
                    <div className="explorer-row-actions">
                      <button
                        type="button"
                        title="导出此文件夹"
                        aria-label={'导出文件夹 ' + node.path}
                        disabled={busy}
                        onClick={() => onExportFolder(node.path)}
                      >
                        <Share size={13} />
                        <span>导出</span>
                      </button>
                      {publisher && (
                        <button
                          type="button"
                          title="刷新扫描"
                          aria-label={'刷新扫描此文件夹 ' + node.path}
                          disabled={busy}
                          onClick={() => onScanFolder(node.path)}
                        >
                          <RefreshCw size={13} />
                          <span>扫描</span>
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </section>
  )
})

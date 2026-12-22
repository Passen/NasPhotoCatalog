import React, { useEffect, useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Folder, FolderOpen, RefreshCw, X } from 'lucide-react'
import type { FolderInfo } from '../types'
import { buildFolderTree, type Branch, type FolderTreeData } from '../utils/folderTree'

type Props = {
  folders: FolderInfo[]
  tree?: FolderTreeData
  active: string
  query: string
  publisher: boolean
  busy: boolean
  select: (path: string) => void
  scan: (path: string) => void
  remove: (path: string) => void
}

export const FolderTree = React.memo(function FolderTree({ folders, tree: providedTree, active, query, publisher, busy, select, scan, remove }: Props) {
  const builtTree = useMemo(() => (providedTree ? null : buildFolderTree(folders)), [providedTree, folders])
  const tree = providedTree ?? builtTree!
  const [manual, setManual] = useState<Set<string>>(new Set())
  const activeLower = active.toLowerCase()
  const prevActiveRef = React.useRef('')
  useEffect(() => {
    if (tree.nodes.size === 0) return
    if (activeLower === prevActiveRef.current) return
    prevActiveRef.current = activeLower
    if (!activeLower) return
    const node = tree.nodes.get(activeLower)
    if (!node?.parent) return
    setManual((prev) => {
      const next = new Set(prev)
      let changed = false
      for (let p = node.parent; p; p = p.parent) {
        if (!next.has(p.path)) {
          next.add(p.path)
          changed = true
        }
      }
      return changed ? next : prev
    })
  }, [active, tree])
  const rawTerm = query.trim().toLowerCase()
  const [term, setTerm] = useState(rawTerm)
  useEffect(() => {
    if (!rawTerm) {
      setTerm('')
      return
    }
    const timer = window.setTimeout(() => setTerm(rawTerm), 180)
    return () => window.clearTimeout(timer)
  }, [rawTerm])
  const [changes, setChanges] = useState({ term: '', toggled: new Set<string>() })
  useEffect(() => { setChanges({ term, toggled: new Set() }) }, [term])
  const { visible, expanded, truncated } = useMemo(() => {
    const visible = new Set<string>()
    const expanded = new Set<string>()
    let truncated = false
    if (term) {
      let matched = 0
      for (const node of tree.nodes.values()) {
        if (!node.path.toLowerCase().includes(term)) continue
        if (matched >= 300) {
          truncated = true
          break
        }
        matched++
        visible.add(node.path)
        for (let p = node.parent; p; p = p.parent) {
          visible.add(p.path)
          expanded.add(p.path)
        }
      }
    }
    return { visible, expanded, truncated }
  }, [tree, term])

  function toggle(path: string) {
    const next = new Set(term ? changes.term === term ? changes.toggled : [] : manual)
    if (!next.delete(path)) next.add(path)
    if (term) setChanges({ term, toggled: next })
    else setManual(next)
  }

  function render(nodes: Branch[], depth: number): React.ReactNode {
    return nodes.map(({ path, label, count, children }) => {
      if (term && !visible.has(path)) return null
      const open = term
        ? expanded.has(path) !== (changes.term === term && changes.toggled.has(path))
        : manual.has(path)
      const isActive = Boolean(activeLower) && activeLower === path.toLowerCase()
      const Icon = open || isActive ? FolderOpen : Folder
      const Chevron = open ? ChevronDown : ChevronRight
      return (
        <li key={path}>
          <div className="source-row" style={{ paddingLeft: Math.min(depth, 4) * 12 }}>
            {children.length > 0 ? (
              <button className="tree-toggle" aria-expanded={open}
                aria-label={(open ? '收起文件夹 ' : '展开文件夹 ') + path}
                onClick={() => toggle(path)}><Chevron /></button>
            ) : <i className="tree-gap" aria-hidden />}
            <button className="tree-name" title={path} aria-label={'查看目录 ' + path}
              aria-pressed={isActive} onClick={() => select(path)}
              onDoubleClick={() => children.length && toggle(path)}>
              <Icon /><span>{label}</span><small>{count}</small>
            </button>
            {publisher && (
              <div className="scope-actions">
                <button title="刷新扫描" aria-label={'刷新扫描 ' + path} disabled={busy} onClick={() => scan(path)}>
                  <RefreshCw />
                </button>
                <button title="移出图库，保留原片" aria-label={'移出图库 ' + path} disabled={busy} onClick={() => remove(path)}>
                  <X />
                </button>
              </div>
            )}
          </div>
          {open && children.length > 0 && <ul>{render(children, depth + 1)}</ul>}
        </li>
      )
    })
  }

  return term && !visible.size
    ? <p>未找到文件夹</p>
    : (
      <>
        <ul className="folder-tree">{render(tree.roots, 0)}</ul>
        {truncated && <p className="text-xs">仅展示前 300 个匹配目录，请输入更精确关键词</p>}
      </>
    )
})

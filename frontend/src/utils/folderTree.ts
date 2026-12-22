import type { FolderInfo } from '../types'

export type Branch = FolderInfo & {
  label: string
  children: Branch[]
  parent?: Branch
}

export type FolderTreeData = {
  roots: Branch[]
  nodes: Map<string, Branch>
}

const names = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' })
const YEAR_RE = /^(19|20)\d{2}$/

export function compareBranch(a: Branch, b: Branch): number {
  const ay = YEAR_RE.test(a.label)
  const by = YEAR_RE.test(b.label)
  if (ay && by) return Number(b.label) - Number(a.label)
  if (ay !== by) return ay ? -1 : 1
  return names.compare(a.label, b.label) || a.path.localeCompare(b.path)
}

export function buildFolderTree(folders: FolderInfo[]): FolderTreeData {
  const roots: Branch[] = []
  const nodes = new Map<string, Branch>()
  for (const folder of folders) {
    nodes.set(folder.path.toLowerCase(), { ...folder, label: folder.path, children: [] })
  }
  for (const node of nodes.values()) {
    let end = node.path.lastIndexOf('/')
    while (end > 0) {
      const parent = nodes.get(node.path.slice(0, end).toLowerCase())
      if (parent) {
        node.parent = parent
        node.label = node.path.slice(end + 1)
        parent.children.push(node)
        break
      }
      end = node.path.lastIndexOf('/', end - 1)
    }
    if (!node.parent) roots.push(node)
  }
  for (const node of nodes.values()) node.children.sort(compareBranch)
  return { roots: roots.sort(compareBranch), nodes }
}

export function getFolderAncestors(tree: FolderTreeData, activePath: string): Branch[] {
  if (!activePath) return []
  const node = tree.nodes.get(activePath.toLowerCase())
  if (!node) return []
  const chain: Branch[] = []
  for (let cur: Branch | undefined = node; cur; cur = cur.parent) {
    chain.push(cur)
  }
  chain.reverse()
  return chain
}

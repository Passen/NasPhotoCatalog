import React, { useDeferredValue, useEffect, useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Folder, FolderInput, FolderOpen, Images, Pencil } from 'lucide-react'
import { api } from '../api'
import type { PersonOut } from '../types'
import { Sheet } from './Modals'
import { AvatarImg } from './AvatarImg'
import { matchPersonText } from '../utils/pinyin'

const uncategorized = '未分类'
const category = (p: PersonOut) => p.role_tag?.trim() || uncategorized
const toRoleParam = (tag: string) => (tag === uncategorized ? '__uncategorized__' : tag)
const sortNames = new Intl.Collator('zh-CN', { numeric: true })
type Props = {
  people: PersonOut[]
  selected: string[]
  selectedRoleTag?: string
  retryKey?: number | string
  editable: boolean
  readOnly: boolean
  select: (id: string) => void
  selectCategory: (roleTag: string) => void
  onCategoryRenamed?: (oldTag: string, newTag: string) => void
  updated: () => Promise<void>
  notify: (message: string) => void
}

export const PersonFolders = React.memo(function PersonFolders({
  people, selected, selectedRoleTag = '', retryKey, editable, readOnly, select, selectCategory, onCategoryRenamed, updated, notify,
}: Props) {
  const [query, search] = useState('')
  const term = useDeferredValue(query.trim().toLowerCase())
  const [collapsed, setCollapsed] = useState(new Set<string>())
  const [movingId, setMovingId] = useState('')
  const [destination, setDestination] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [draggingId, setDraggingId] = useState('')
  const [target, setTarget] = useState('')
  const [renamingTag, setRenamingTag] = useState('')
  const [renameValue, setRenameValue] = useState('')
  const [renameError, setRenameError] = useState('')
  const moving = useMemo(() => (movingId ? people.find(p => p.id === movingId) : undefined), [movingId, people])
  const dragging = useMemo(() => (draggingId ? people.find(p => p.id === draggingId) : undefined), [draggingId, people])
  useEffect(() => {
    if (movingId && !moving) setMovingId('')
  }, [movingId, moving])
  const selectedIds = useMemo(() => new Set(selected), [selected])
  const groups = useMemo(() => {
    const map = new Map<string, PersonOut[]>([[uncategorized, []]])
    for (const p of people) {
      const tag = category(p)
      if (!map.has(tag)) map.set(tag, [])
      map.get(tag)!.push(p)
    }
    return Array.from(map.entries()).sort(([a], [b]) =>
      a === uncategorized ? 1 : b === uncategorized ? -1 : sortNames.compare(a, b))
  }, [people])

  async function move(p: PersonOut, value: string, fromDialog = false) {
    const tag = value.trim() || uncategorized
    if (!editable || saving || tag === category(p)) return
    setSaving(true)
    setError('')
    try {
      await api.updatePerson(p.id, { role_tag: tag === uncategorized ? '' : tag, expected_role_tag: p.role_tag || '' })
      setMovingId('')
      setCollapsed(was => { const next = new Set(was); next.delete(tag); return next })
      notify('已将「' + p.name + '」移至「' + tag + '」')
      try { await updated() } catch { notify('分类已保存，刷新列表失败，请检查本机服务') }
    } catch (e: any) {
      if (fromDialog) setError(e.message)
      else notify(e.message)
      if (e.status === 409) await updated().catch(() => {})
    } finally { setSaving(false) }
  }

  if (!people.length) return <div className="rail-list"><p>
    {readOnly ? '同步后可按姓名查找。' : '在「人物」中为照片里的人命名。'}
  </p></div>

  const renameTargetTag = renameValue.trim() || uncategorized
  const renameTargetGroup = renamingTag && renameTargetTag !== renamingTag
    ? groups.find(([tag, members]) => tag === renameTargetTag && members.length > 0)
    : undefined
  const targetExists = Boolean(renameTargetGroup)

  const submitRenameCategory = async () => {
    const rawNext = renameValue.trim()
    const nextTag = rawNext === uncategorized ? '' : rawNext
    const displayNext = nextTag || uncategorized
    if (!editable || saving || !renamingTag || displayNext === renamingTag) return
    setSaving(true)
    setRenameError('')
    try {
      const oldTag = renamingTag
      const merging = targetExists
      const res = await api.renameCategory(oldTag, nextTag)
      setRenamingTag('')
      onCategoryRenamed?.(oldTag, nextTag)
      notify(
        merging
          ? `已将分类「${oldTag}」合并到「${displayNext}」（更新 ${res.updated} 人）`
          : `已将分类「${oldTag}」重命名为「${displayNext}」（更新 ${res.updated} 人）`,
      )
      try { await updated() } catch { notify('分类已重命名，刷新列表失败，请检查本机服务') }
    } catch (e: any) {
      setRenameError(e.message || '重命名分类失败')
    } finally {
      setSaving(false)
    }
  }

  const folders = groups.map(([tag, members]) => {
    const all = !term || matchPersonText(tag, '', term) > 0
    const matched = all ? members : members.filter(p => matchPersonText(p.name, p.role_tag, term) > 0)
    if (term && !matched.length) return null
    const opened = !!term || !collapsed.has(tag)
    const Icon = opened ? FolderOpen : Folder
    const Arrow = opened ? ChevronDown : ChevronRight
    const activeCount = members.filter(p => selectedIds.has(p.id)).length
    const roleParam = toRoleParam(tag)
    return <li key={tag}>
      <div className={'person-folder' + (target === tag ? ' drop-target' : '')}
        onDragOver={event => {
          if (dragging && category(dragging) !== tag && editable) {
            event.preventDefault()
            event.dataTransfer.dropEffect = 'move'
            setTarget(tag)
          }
        }}
        onDragLeave={event => { if (!(event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget))) setTarget('') }}
        onDrop={event => {
          event.preventDefault()
          if (dragging) void move(dragging, tag, false)
          setDraggingId('')
          setTarget('')
        }}>
        <button className="folder-caption" type="button" disabled={!!term || !members.length}
          aria-expanded={opened} aria-label={(opened ? '收起分类 ' : '展开分类 ') + tag}
          title={tag + ' · ' + members.length + ' 人'}
          onClick={() => setCollapsed(was => {
            const next = new Set(was)
            if (!next.delete(tag)) next.add(tag)
            return next
          })}>
          <Arrow className="fold-arrow" /><Icon /><span>{tag}</span>
          <small>{activeCount ? activeCount + '/' : ''}{matched.length} 人</small>
        </button>
        {editable && tag !== uncategorized && members.length > 0 && (
          <button
            type="button"
            disabled={saving}
            className="person-move"
            title={'重命名分类「' + tag + '」'}
            aria-label={'重命名分类 ' + tag}
            onClick={() => { setRenamingTag(tag); setRenameValue(tag); setRenameError('') }}
          >
            <Pencil />
          </button>
        )}
        {matched.length > 0 && <button type="button" className="folder-pick"
          aria-pressed={selectedRoleTag === roleParam}
          title={'查看「' + tag + '」分类下全部人物的照片'}
          aria-label={'查看分类照片 ' + tag}
          onClick={() => selectCategory(roleParam)}><Images /></button>}
      </div>
      {opened && matched.map(p => (
        <div className="person-leaf" key={p.id}>
          <button className="person-row" type="button" title={p.name + ' · ' + tag} aria-pressed={selectedIds.has(p.id)}
            draggable={editable && !saving} onDragStart={event => {
              event.dataTransfer.effectAllowed = 'move'
              event.dataTransfer.setData('text/plain', p.name)
              setDraggingId(p.id)
            }}
            onDragEnd={() => { setDraggingId(''); setTarget('') }}
            onClick={() => select(p.id)}>
            <AvatarImg src={p.cover_url} name={p.name} retryKey={retryKey} inlineIcon loading="lazy" decoding="async" draggable={false} alt="" />
            <span>{p.name}</span><small>{p.photo_count}</small>
          </button>
          {editable && <button type="button" disabled={saving} className="person-move"
            aria-label={'移动分类 ' + p.name} title="移到其他分类"
            onClick={() => { setMovingId(p.id); setDestination(category(p)); setError('') }}><FolderInput /></button>}
        </div>
      ))}
    </li>
  })
  return <>
    <input className="folder-filter" type="search" placeholder="筛选人物或分类" aria-label="筛选人物"
      value={query} onChange={e => search(e.target.value)} />
    <div className="rail-list">
      {folders.some(Boolean) ? <ul className="person-folders">{folders}</ul> : <p>未找到匹配的人物或分类</p>}
    </div>
    {moving && <Sheet onClose={() => { if (!saving) setMovingId('') }}>
      <form className="folder-dialog" onSubmit={e => { e.preventDefault(); void move(moving, destination, true) }}>
        <h3 id="sheet-title">移动「{moving.name}」的分类</h3>
        <p className="mb-3 text-sm text-gray-500">当前分类为「{category(moving)}」。选择已有分类或输入新名称，照片位置不变。</p>
        <label className="block text-sm">目标分类
          <input className="mt-2 block w-full" value={destination} placeholder="留空移至未分类" autoFocus
            onFocus={e => e.target.select()} onChange={e => setDestination(e.target.value)} />
        </label>
        <div className="category-options">
          {[...new Set([...groups.map(([tag]) => tag), '学校领导'])].map(tag =>
            <button type="button" key={tag} aria-pressed={(destination.trim() || uncategorized) === tag}
              onClick={() => setDestination(tag)}>{tag}</button>)}
        </div>
        {error && <p role="alert" className="text-red-700 text-sm">{error}</p>}
        <footer className="flex gap-2 justify-end">
          <button type="button" className="control secondary" disabled={saving} onClick={() => setMovingId('')}>取消</button>
          <button className="control primary" disabled={saving || !editable || (destination.trim() || uncategorized) === category(moving)}>
            {saving ? '保存中…' : '确认移动'}
          </button>
        </footer>
      </form>
    </Sheet>}
    {renamingTag && <Sheet onClose={() => { if (!saving) setRenamingTag('') }}>
      <form className="folder-dialog" onSubmit={e => { e.preventDefault(); void submitRenameCategory() }}>
        <h3 id="sheet-title">重命名人物分类</h3>
        <p className="mb-3 text-sm text-gray-500">将「{renamingTag}」下的所有人物统一更改为新分类名称（留空则移入未分类）。</p>
        <label className="block text-sm">新分类名称
          <input className="mt-2 block w-full" value={renameValue} placeholder="例如 高三教师（留空即未分类）" autoFocus
            onFocus={e => e.target.select()} onChange={e => setRenameValue(e.target.value)} />
        </label>
        {targetExists && renameTargetGroup && (
          <p role="alert" className="text-amber-800 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2 text-xs mt-2">
            目标分类「{renameTargetTag}」已存在（现有 {renameTargetGroup[1].length} 人）。继续保存将把「{renamingTag}」下的所有人物合并进「{renameTargetTag}」。
          </p>
        )}
        {renameError && <p role="alert" className="text-red-700 text-sm mt-2">{renameError}</p>}
        <footer className="flex gap-2 justify-end">
          <button type="button" className="control secondary" disabled={saving} onClick={() => setRenamingTag('')}>取消</button>
          <button className="control primary" disabled={saving || !editable || renameTargetTag === renamingTag}>
            {saving ? '保存中…' : targetExists ? '确认合并到已有分类' : '确认重命名'}
          </button>
        </footer>
      </form>
    </Sheet>}
  </>
})

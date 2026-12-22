import React, { useMemo, useRef, useState } from 'react'
import { UserPlus } from 'lucide-react'
import { AvatarImg } from './AvatarImg'
import type { PersonOut } from '../types'
import { matchPersonText } from '../utils/pinyin'

interface PersonComboboxProps {
  persons: PersonOut[]
  value: string
  onChange: (value: string) => void
  onSelectPerson?: (person: PersonOut) => void
  onSubmitEnter?: (value: string) => void
  placeholder?: string
  ariaLabel?: string
  disabled?: boolean
  className?: string
  inputRef?: React.Ref<HTMLInputElement>
  excludePersonId?: string
  allowCreateDistinct?: boolean
  name?: string
  required?: boolean
}

export const PersonCombobox: React.FC<PersonComboboxProps> = ({
  persons,
  value,
  onChange,
  onSelectPerson,
  onSubmitEnter,
  placeholder = '输入或选择姓名（支持拼音首字母）',
  ariaLabel,
  disabled = false,
  className = '',
  inputRef,
  excludePersonId,
  allowCreateDistinct = true,
  name,
  required,
}) => {
  const [open, setOpen] = useState(false)
  const [activeIdx, setActiveIdx] = useState(-1)
  const localRef = useRef<HTMLInputElement | null>(null)
  const trimmed = value.trim()

  const setRef = (node: HTMLInputElement | null) => {
    localRef.current = node
    if (typeof inputRef === 'function') inputRef(node)
    else if (inputRef && 'current' in inputRef) (inputRef as React.MutableRefObject<HTMLInputElement | null>).current = node
  }

  const matches = useMemo(() => {
    const scored: { person: PersonOut; score: number }[] = []
    for (const p of persons) {
      if (excludePersonId && p.id === excludePersonId) continue
      const score = trimmed ? matchPersonText(p.name, p.role_tag, trimmed) : 1
      if (score > 0) scored.push({ person: p, score })
    }
    scored.sort((a, b) => b.score - a.score || b.person.photo_count - a.person.photo_count || a.person.name.localeCompare(b.person.name, 'zh-CN'))
    return scored.slice(0, 40).map((s) => s.person)
  }, [persons, excludePersonId, trimmed])

  const exactMatch = useMemo(
    () => (trimmed ? persons.find((p) => (!excludePersonId || p.id !== excludePersonId) && p.name === trimmed) : undefined),
    [persons, excludePersonId, trimmed],
  )

  const showDropdown = open && !disabled && (matches.length > 0 || Boolean(exactMatch))

  const choose = (p: PersonOut) => {
    onChange(p.name)
    onSelectPerson?.(p)
    setOpen(false)
    setActiveIdx(-1)
  }

  const startDistinctName = () => {
    const next = `${trimmed}()`
    onChange(next)
    setOpen(false)
    setActiveIdx(-1)
    requestAnimationFrame(() => {
      const el = localRef.current
      if (el) {
        el.focus()
        const pos = trimmed.length + 1
        el.setSelectionRange(pos, pos)
      }
    })
  }

  return (
    <div className="person-combobox">
      <input
        ref={setRef}
        name={name}
        required={required}
        disabled={disabled}
        value={value}
        autoComplete="off"
        placeholder={placeholder}
        aria-label={ariaLabel}
        className={className}
        onFocus={() => setOpen(true)}
        onBlur={() => {
          setOpen(false)
          setActiveIdx(-1)
        }}
        onChange={(e) => {
          onChange(e.target.value)
          setOpen(true)
          setActiveIdx(-1)
        }}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing) return
          if (e.key === 'ArrowDown') {
            if (matches.length > 0) {
              e.preventDefault()
              setOpen(true)
              setActiveIdx((i) => Math.min(matches.length - 1, i + 1))
            }
          } else if (e.key === 'ArrowUp') {
            if (matches.length > 0) {
              e.preventDefault()
              setActiveIdx((i) => Math.max(-1, i - 1))
            }
          } else if (e.key === 'Escape') {
            if (open) {
              e.stopPropagation()
              setOpen(false)
              setActiveIdx(-1)
            }
          } else if (e.key === 'Enter') {
            if (showDropdown && activeIdx >= 0 && matches[activeIdx]) {
              e.preventDefault()
              choose(matches[activeIdx])
            } else if (onSubmitEnter && trimmed) {
              e.preventDefault()
              setOpen(false)
              onSubmitEnter(trimmed)
            }
          }
        }}
      />
      {showDropdown && (
        <div className="person-combobox-menu" role="listbox" aria-label="人物候选列表">
          {exactMatch && allowCreateDistinct && (
            <div className="person-combobox-dup">
              <span>
                已有同名人物 <b>{exactMatch.name}</b>
                {exactMatch.role_tag ? `（${exactMatch.role_tag} · ${exactMatch.photo_count} 张）` : `（${exactMatch.photo_count} 张）`}
              </span>
              <button
                type="button"
                onMouseDown={(e) => { e.preventDefault(); startDistinctName() }}
              >
                <UserPlus size={12} /> 区分同名异人（加后缀）
              </button>
            </div>
          )}
          {matches.map((p, i) => (
            <button
              key={p.id}
              type="button"
              role="option"
              aria-selected={i === activeIdx}
              className={`person-combobox-item${i === activeIdx ? ' active' : ''}`}
              onMouseDown={(e) => { e.preventDefault(); choose(p) }}
            >
              <AvatarImg
                src={p.cover_url}
                name={p.name}
                className="w-6 h-6 rounded-full object-cover shrink-0"
                fallbackClassName="w-6 h-6 rounded-full text-[11px] shrink-0"
              />
              <span className="truncate font-medium text-gray-900">{p.name}</span>
              {p.role_tag && <span className="person-combobox-tag truncate">{p.role_tag}</span>}
              <small className="ml-auto text-gray-400 shrink-0">{p.photo_count} 张</small>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

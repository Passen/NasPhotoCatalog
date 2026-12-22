import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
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

interface MenuPosition {
  top?: number
  bottom?: number
  left: number
  minWidth: number
  maxWidth: number
  maxHeight: number
}

const MENU_MAX_H = 280
const MENU_GAP = 4
const VIEWPORT_PAD = 8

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
  const [menuPos, setMenuPos] = useState<MenuPosition | null>(null)
  const localRef = useRef<HTMLInputElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const optionRefs = useRef<(HTMLButtonElement | null)[]>([])
  const refocusCleanupRef = useRef<(() => void) | null>(null)
  const suppressFocusOpenRef = useRef(false)
  const trimmed = value.trim()

  const focusInputSilently = () => {
    const el = localRef.current
    if (!el || el.disabled) return
    suppressFocusOpenRef.current = true
    try {
      el.focus({ preventScroll: true })
    } finally {
      suppressFocusOpenRef.current = false
    }
  }

  useEffect(() => {
    if (disabled) {
      setOpen(false)
      setActiveIdx(-1)
    }
  }, [disabled])

  useEffect(() => () => {
    refocusCleanupRef.current?.()
    refocusCleanupRef.current = null
  }, [])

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

  const updateMenuPos = useCallback(() => {
    const el = localRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    if (rect.width === 0 && rect.height === 0) return
    const vw = window.innerWidth
    const vh = window.innerHeight
    const maxViewportW = Math.max(160, Math.min(320, vw - VIEWPORT_PAD * 2))
    const minWidth = Math.min(Math.max(rect.width, 230), maxViewportW)
    const estWidth = Math.min(Math.max(minWidth, 260), maxViewportW)
    const left = Math.max(VIEWPORT_PAD, Math.min(rect.left, vw - estWidth - VIEWPORT_PAD))
    const maxWidth = Math.max(minWidth, Math.min(320, vw - left - VIEWPORT_PAD))
    const spaceBelow = vh - rect.bottom - MENU_GAP - VIEWPORT_PAD
    const spaceAbove = rect.top - MENU_GAP - VIEWPORT_PAD
    const flipUp = (vh - rect.bottom < 290) && spaceAbove > spaceBelow
    if (flipUp) {
      setMenuPos({
        bottom: Math.max(VIEWPORT_PAD, vh - rect.top + MENU_GAP),
        left,
        minWidth,
        maxWidth,
        maxHeight: Math.max(120, Math.min(MENU_MAX_H, spaceAbove)),
      })
    } else {
      setMenuPos({
        top: rect.bottom + MENU_GAP,
        left,
        minWidth,
        maxWidth,
        maxHeight: Math.max(120, Math.min(MENU_MAX_H, spaceBelow)),
      })
    }
  }, [])

  useLayoutEffect(() => {
    if (!showDropdown) {
      setMenuPos(null)
      refocusCleanupRef.current?.()
      refocusCleanupRef.current = null
      return
    }
    updateMenuPos()
    const onScroll = (e: Event) => {
      if (menuRef.current && e.target === menuRef.current) return
      updateMenuPos()
    }
    window.addEventListener('scroll', onScroll, { capture: true, passive: true })
    window.addEventListener('resize', updateMenuPos)
    return () => {
      window.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('resize', updateMenuPos)
    }
  }, [showDropdown, updateMenuPos, matches.length, Boolean(exactMatch)])

  useEffect(() => {
    if (showDropdown && activeIdx >= 0) {
      optionRefs.current[activeIdx]?.scrollIntoView({ block: 'nearest' })
    }
  }, [showDropdown, activeIdx])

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
      if (el && !el.disabled) {
        focusInputSilently()
        const pos = trimmed.length + 1
        el.setSelectionRange(pos, pos)
      }
    })
  }

  const handleKeyDown = (e: React.KeyboardEvent, fromMenu = false) => {
    if (e.nativeEvent.isComposing) return
    if (e.key === 'ArrowDown') {
      if (matches.length > 0) {
        e.preventDefault()
        e.stopPropagation()
        e.nativeEvent.stopPropagation()
        setOpen(true)
        setActiveIdx((i) => Math.min(matches.length - 1, i + 1))
      }
    } else if (e.key === 'ArrowUp') {
      if (matches.length > 0) {
        e.preventDefault()
        e.stopPropagation()
        e.nativeEvent.stopPropagation()
        setActiveIdx((i) => Math.max(-1, i - 1))
      }
    } else if (e.key === 'Escape') {
      if (open) {
        e.preventDefault()
        e.stopPropagation()
        e.nativeEvent.stopPropagation()
        setOpen(false)
        setActiveIdx(-1)
        if (fromMenu) focusInputSilently()
      }
    } else if (e.key === 'Enter') {
      if (showDropdown && activeIdx >= 0 && matches[activeIdx]) {
        e.preventDefault()
        e.stopPropagation()
        e.nativeEvent.stopPropagation()
        choose(matches[activeIdx])
        if (fromMenu) focusInputSilently()
      } else {
        setOpen(false)
        setActiveIdx(-1)
        if (onSubmitEnter && trimmed) {
          e.preventDefault()
          e.stopPropagation()
          e.nativeEvent.stopPropagation()
          onSubmitEnter(trimmed)
        } else if (fromMenu) {
          e.preventDefault()
          e.stopPropagation()
          e.nativeEvent.stopPropagation()
          focusInputSilently()
        }
      }
    } else if (fromMenu && e.key !== 'Tab') {
      e.stopPropagation()
      e.nativeEvent.stopPropagation()
    }
  }

  const portalTarget = (localRef.current?.closest('dialog[open]') as HTMLElement | null)
    ?? (typeof document !== 'undefined' ? document.body : null)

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
        onFocus={() => {
          if (suppressFocusOpenRef.current) return
          setOpen(true)
        }}
        onBlur={(e) => {
          const related = e.relatedTarget as Node | null
          if (related && menuRef.current?.contains(related)) return
          setOpen(false)
          setActiveIdx(-1)
        }}
        onChange={(e) => {
          onChange(e.target.value)
          setOpen(true)
          setActiveIdx(-1)
        }}
        onKeyDown={(e) => handleKeyDown(e, false)}
      />
      {showDropdown && menuPos && portalTarget && createPortal(
        <div
          ref={menuRef}
          tabIndex={-1}
          className="person-combobox-menu"
          role="listbox"
          aria-label="人物候选列表"
          style={{
            top: menuPos.top,
            bottom: menuPos.bottom,
            left: menuPos.left,
            minWidth: menuPos.minWidth,
            maxWidth: menuPos.maxWidth,
            maxHeight: menuPos.maxHeight,
          }}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => handleKeyDown(e, true)}
          onMouseDown={(e) => {
            if (e.target !== e.currentTarget) {
              e.preventDefault()
              return
            }
            refocusCleanupRef.current?.()
            let rafId = 0
            const restore = () => {
              window.removeEventListener('mouseup', restore, true)
              window.removeEventListener('pointerup', restore, true)
              rafId = requestAnimationFrame(() => {
                rafId = 0
                refocusCleanupRef.current = null
                if (document.activeElement === menuRef.current && localRef.current && !localRef.current.disabled) {
                  localRef.current.focus({ preventScroll: true })
                }
              })
            }
            window.addEventListener('mouseup', restore, true)
            window.addEventListener('pointerup', restore, true)
            refocusCleanupRef.current = () => {
              window.removeEventListener('mouseup', restore, true)
              window.removeEventListener('pointerup', restore, true)
              if (rafId) cancelAnimationFrame(rafId)
            }
          }}
          onBlur={(e) => {
            const related = e.relatedTarget as Node | null
            if (related && (related === localRef.current || menuRef.current?.contains(related))) return
            setOpen(false)
            setActiveIdx(-1)
          }}
        >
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
              ref={(el) => { optionRefs.current[i] = el }}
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
        </div>,
        portalTarget,
      )}
    </div>
  )
}

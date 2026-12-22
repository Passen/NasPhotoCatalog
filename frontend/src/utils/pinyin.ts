// Zero-dependency Mandarin pinyin initial matching using native zh-CN collation.

const zhCollator = new Intl.Collator('zh-CN', { sensitivity: 'base' })

const BOUNDARIES: readonly [string, string][] = [
  ['a', '阿'],
  ['b', '芭'],
  ['c', '擦'],
  ['d', '搭'],
  ['e', '蛾'],
  ['f', '发'],
  ['g', '噶'],
  ['h', '哈'],
  ['j', '击'],
  ['k', '喀'],
  ['l', '垃'],
  ['m', '妈'],
  ['n', '拿'],
  ['o', '哦'],
  ['p', '啪'],
  ['q', '期'],
  ['r', '然'],
  ['s', '撒'],
  ['t', '塌'],
  ['w', '挖'],
  ['x', '昔'],
  ['y', '压'],
  ['z', '匝'],
]

const SURNAME_OVERRIDES: Record<string, string> = {
  曾: 'z',
  单: 's',
  查: 'z',
  仇: 'q',
  解: 'x',
  区: 'o',
  任: 'r',
  乐: 'y',
  盖: 'g',
  朴: 'p',
  褚: 'c',
  沈: 's',
  俞: 'y',
  贾: 'j',
  翟: 'z',
  缪: 'm',
  纪: 'j',
  华: 'h',
  折: 's',
  重: 'c',
  长: 'c',
  藏: 'z',
}

const charInitialCache = new Map<string, string>()

export function charPinyinInitial(ch: string, isFirst = false): string {
  if (!ch) return ''
  const code = ch.charCodeAt(0)
  if (code < 128) return ch.toLowerCase()
  if (isFirst && SURNAME_OVERRIDES[ch]) return SURNAME_OVERRIDES[ch]
  const cached = charInitialCache.get(ch)
  if (cached !== undefined) return cached
  let out = ''
  if (code >= 0x4e00 && code <= 0x9fff) {
    let lo = 0
    let hi = BOUNDARIES.length - 1
    let idx = -1
    while (lo <= hi) {
      const mid = (lo + hi) >> 1
      if (zhCollator.compare(ch, BOUNDARIES[mid][1]) >= 0) {
        idx = mid
        lo = mid + 1
      } else {
        hi = mid - 1
      }
    }
    if (idx >= 0) out = BOUNDARIES[idx][0]
  }
  charInitialCache.set(ch, out)
  return out
}

const textInitialCache = new Map<string, string>()

export function getPinyinInitials(text: string): string {
  if (!text) return ''
  const cached = textInitialCache.get(text)
  if (cached !== undefined) return cached
  let res = ''
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (/\s/.test(ch)) continue
    res += charPinyinInitial(ch, i === 0)
  }
  if (textInitialCache.size > 4096) textInitialCache.clear()
  textInitialCache.set(text, res)
  return res
}

export function matchPersonText(name: string, roleTag: string, rawQuery: string): number {
  const q = rawQuery.trim().toLowerCase()
  if (!q) return 1
  const nl = name.toLowerCase()
  const rl = (roleTag || '').toLowerCase()
  if (nl === q) return 100
  if (nl.startsWith(q)) return 85
  if (nl.includes(q)) return 70
  const initials = getPinyinInitials(name)
  if (initials === q) return 80
  if (initials.startsWith(q)) return 65
  if (initials.includes(q)) return 50
  if (rl && (rl.includes(q) || getPinyinInitials(roleTag).includes(q))) return 35
  if (`${nl} ${rl}`.includes(q)) return 30
  return 0
}

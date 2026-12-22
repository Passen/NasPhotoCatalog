// Zero-dependency Mandarin pinyin initial matching using native zh-CN collation.

const zhCollator = new Intl.Collator('zh-CN', { sensitivity: 'base' })

const BOUNDARIES: readonly [string, string][] = [
  ['a', '吖'],
  ['b', '八'],
  ['c', '嚓'],
  ['d', '咑'],
  ['e', '娿'],
  ['f', '发'],
  ['g', '旮'],
  ['h', '哈'],
  ['j', '丌'],
  ['k', '咔'],
  ['l', '垃'],
  ['m', '呣'],
  ['n', '拏'],
  ['o', '喔'],
  ['p', '妑'],
  ['q', '七'],
  ['r', '呥'],
  ['s', '仨'],
  ['t', '他'],
  ['w', '屲'],
  ['x', '夕'],
  ['y', '丫'],
  ['z', '帀'],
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
  if (code < 128) return /[a-zA-Z0-9]/.test(ch) ? ch.toLowerCase() : ''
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

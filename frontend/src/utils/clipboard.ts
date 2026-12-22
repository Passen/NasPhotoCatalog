export async function copyText(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return
    } catch {
      // Fallback to execCommand below for non-secure LAN contexts or embedded WebViews.
    }
  }
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.left = '-9999px'
  ta.style.top = '0'
  ta.style.opacity = '0'
  const parent = (document.querySelector('dialog[open]') as HTMLElement | null) ?? document.body
  parent.appendChild(ta)
  try {
    ta.focus()
    ta.select()
    const ok = document.execCommand('copy')
    if (!ok) throw new Error('复制失败')
  } finally {
    parent.removeChild(ta)
  }
}

export function joinWinPath(root: string, rel: string): string {
  const cleanRoot = root.trim().replace(/[\\/]+$/, '')
  const cleanRel = rel.trim().replace(/^[\\/]+/, '').replace(/\//g, '\\')
  if (!cleanRoot) return cleanRel
  if (!cleanRel) return cleanRoot
  return `${cleanRoot}\\${cleanRel}`
}

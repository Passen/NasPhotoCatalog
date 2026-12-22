import { useCallback, useEffect, useRef, useState } from 'react'
import { ImagePlus, Loader2, X } from 'lucide-react'
import { api } from '../api'
import type { PhotoSummary } from '../types'
import { Sheet } from './Modals'

type Result = Awaited<ReturnType<typeof api.similar>> & { file: File; folder: string }

export function useVisualSearch(canPaste: boolean, onResults: () => void) {
  const [result, setResult] = useState<Result | null>(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const current = useRef<AbortController | null>(null)

  const close = useCallback(() => {
    current.current?.abort()
    current.current = null
    setOpen(false)
    setError('')
    setBusy(false)
  }, [])

  const exit = useCallback(() => {
    close()
    setResult(null)
  }, [close])

  useEffect(() => () => current.current?.abort(), [])

  const run = useCallback(async (file: File, folder = '') => {
    current.current?.abort()
    const task = new AbortController()
    current.current = task
    setOpen(true)
    setBusy(true)
    setError('')
    try {
      if (file.size > 25 * 1024 * 1024) throw Error('参考图片不能超过 25 MB')
      const data = await api.similar(file, folder, task.signal)
      if (task.signal.aborted) return
      setResult({ ...data, file, folder })
      setOpen(false)
      onResults()
    } catch (err) {
      if (!task.signal.aborted) setError(err instanceof Error ? err.message : '搜索失败，请重试')
    } finally {
      if (current.current === task) setBusy(false)
    }
  }, [onResults])

  useEffect(() => {
    if (!canPaste && !open) return
    const paste = (e: ClipboardEvent) => {
      if (!open && document.querySelector('dialog[open]')) return
      if (e.target instanceof Element && e.target.closest('input,textarea,[contenteditable=true]')) return
      const file = Array.from(e.clipboardData?.files ?? []).find(f => f.type.startsWith('image/'))
      if (!file) return
      e.preventDefault()
      void run(file)
    }
    window.addEventListener('paste', paste)
    return () => window.removeEventListener('paste', paste)
  }, [canPaste, open, run])

  const update = (photo: PhotoSummary) => setResult(prev => prev && ({
    ...prev, items: prev.items.map(item => item.id === photo.id ? { ...item, ...photo } : item),
  }))

  return { result, open, busy, error, run, update, close, exit, choose: () => setOpen(true) }
}

type Search = ReturnType<typeof useVisualSearch>

export function ReferenceDialog({ search }: { search: Search }) {
  const [drag, setDrag] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  return (
    <Sheet onClose={search.close}>
      <div className="reference-sheet">
        <header className="sheet-head">
          <h2 id="sheet-title">以图搜图</h2>
          <button className="icon-control" aria-label="关闭以图搜图" onClick={search.close}><X size={18} /></button>
        </header>
        <div className="sheet-body !pt-2">
          <input ref={input} hidden type="file" accept="image/jpeg,image/png,image/webp" aria-label="选择参考图片"
            onChange={e => {
              const file = e.target.files?.[0]
              e.target.value = ''
              if (file) void search.run(file)
            }} />
          <button type="button" className={'reference-drop !mx-0 w-full' + (drag ? ' dragging' : '')}
            onDragOver={e => { e.preventDefault(); setDrag(true) }} onDragLeave={() => setDrag(false)}
            onDrop={e => {
              e.preventDefault()
              setDrag(false)
              const file = e.dataTransfer.files[0]
              if (file) void search.run(file)
            }}
            onClick={() => { if (!search.busy) input.current?.click() }}>
            {search.busy ? <>
              <Loader2 size={30} className="animate-spin" />
              <strong role="status">正在匹配相似照片…</strong>
              <span>首次搜索时会补齐本机图片索引</span>
            </> : <>
              <ImagePlus size={32} strokeWidth={1.6} />
              <strong>选择参考图片</strong>
              <span>拖放到这里，或按 Ctrl + V 粘贴图片</span>
            </>}
          </button>
          {search.error && <p role="alert">{search.error}</p>}
          <p>JPG、PNG 或 WebP · 最大 25 MB</p>
          <p>仅在本机匹配，不保存参考图。离线时也能搜索。</p>
        </div>
      </div>
    </Sheet>
  )
}

export function VisualBanner({ search, folder }: { search: Search; folder: string }) {
  const result = search.result!
  const [url, setUrl] = useState('')
  useEffect(() => {
    const src = URL.createObjectURL(result.file)
    setUrl(src)
    return () => URL.revokeObjectURL(src)
  }, [result.file])
  return (
    <div className="visual-banner">
      {url && <img src={url} alt="参考图片" />}
      <div className="visual-count" role="status">
        <h1>找到 {result.total} 张相似照片</h1>
        <span>已检索 {result.indexed_count.toLocaleString()} 张 · 耗时 {Math.round(result.elapsed_ms)} ms</span>
      </div>
      <div className="visual-scopes" role="group" aria-label="搜图范围">
        <button aria-pressed={!result.folder} onClick={() => result.folder && void search.run(result.file)}>全部照片</button>
        {folder && <button title={folder} aria-pressed={!!result.folder}
          onClick={() => !result.folder && void search.run(result.file, folder)}>仅当前文件夹</button>}
      </div>
      <button className="control subtle" onClick={search.choose}><ImagePlus size={16} />换一张图</button>
      <button className="control subtle" onClick={search.exit}><X size={15} />退出以图搜图</button>
    </div>
  )
}

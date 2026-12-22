import React, { useEffect, useState } from 'react'
import { User } from 'lucide-react'

interface AvatarImgProps {
  src?: string | null
  name?: string
  alt?: string
  className?: string
  fallbackClassName?: string
  inlineIcon?: boolean
  loading?: 'lazy' | 'eager'
  decoding?: 'async' | 'sync' | 'auto'
  fetchPriority?: 'high' | 'low' | 'auto'
  draggable?: boolean
  retryKey?: number | string
}

export const AvatarImg: React.FC<AvatarImgProps> = ({
  src,
  name = '',
  alt = '',
  className = '',
  fallbackClassName = '',
  inlineIcon = false,
  loading = 'lazy',
  decoding = 'async',
  fetchPriority,
  draggable,
  retryKey,
}) => {
  const [failedSrc, setFailedSrc] = useState<string | null>(null)
  useEffect(() => {
    setFailedSrc(null)
  }, [retryKey, src])
  const failed = Boolean(src && failedSrc === src)

  const initial = name.trim().slice(0, 1)
  if (!src || failed) {
    if (inlineIcon) {
      return <i aria-hidden>{initial || '?'}</i>
    }
    return (
      <span
        aria-hidden
        className={`avatar-fallback ${fallbackClassName || className}`}
      >
        {initial || <User size={18} />}
      </span>
    )
  }

  return (
    <img
      src={src}
      alt={alt}
      className={className}
      loading={loading}
      decoding={decoding}
      fetchPriority={fetchPriority}
      draggable={draggable}
      onError={() => setFailedSrc(src ?? null)}
    />
  )
}

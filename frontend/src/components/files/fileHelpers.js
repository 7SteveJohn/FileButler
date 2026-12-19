import { CATEGORY_HUES } from '../../lib/theme'

export { CATEGORY_HUES }

// 分类值是后端返回的中文常量，只翻译显示，筛选仍按原值传（catLabel 见 lib/i18n）
export const CATEGORIES = [
  '文档', '图片', '视频', '音频', '压缩包', '安装包', '代码', '数据', '字体', '其他',
]

export const IMG_EXTS = new Set([
  'jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'ico', 'svg', 'tif', 'tiff', 'heic', 'heif',
])

export const isImg = (it) => IMG_EXTS.has(((it && it.ext) || '').toLowerCase())

export const isContentImg = (r) =>
  r?.type === 'image' || /\.(jpe?g|png|gif|bmp|webp|heic|heif|tiff?)$/i.test(r?.file_path || '')

export const baseName = (p) => (p || '').split(/[\\/]/).pop() || ''

export function fmtSize(n) {
  if (n == null) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = n
  let i = 0
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024
    i++
  }
  return val.toFixed(1) + ' ' + units[i]
}

export function fmtClock(mtime) {
  const d = new Date((mtime || 0) * 1000)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

// 复用 Intl.DateTimeFormat 并做轻量上限缓存，避免列表每次渲染对 120+ 行重复构造本地化格式器
const _mtimeFormatter = new Intl.DateTimeFormat(undefined, {
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})
const _mtimeCache = new Map()
const _MTIME_CACHE_MAX = 2000

export function fmtMtime(mtime) {
  if (mtime == null) return '-'
  const sec = Math.floor(mtime)
  const hit = _mtimeCache.get(sec)
  if (hit !== undefined) return hit
  const text = _mtimeFormatter.format(new Date(mtime * 1000))
  if (_mtimeCache.size >= _MTIME_CACHE_MAX) _mtimeCache.clear()
  _mtimeCache.set(sec, text)
  return text
}

export function splitFileParts(it) {
  const full = baseName(it.path)
  const dot = full.lastIndexOf('.')
  if (dot > 0) return { stem: full.slice(0, dot), ext: full.slice(dot + 1) }
  return { stem: full, ext: '' }
}

export function fmtDateYmd(ts) {
  const d = ts ? new Date(ts * 1000) : new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

export function parentName(p) {
  const parts = (p || '').split(/[\\/]/).filter(Boolean)
  return parts.length >= 2 ? parts[parts.length - 2].replace(':', '') : 'root'
}

export function startOfDay(d) {
  const x = new Date(d)
  x.setHours(0, 0, 0, 0)
  return x
}

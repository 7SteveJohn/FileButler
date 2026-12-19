export const IMG_EXT = new Set([
  'jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'heic', 'heif', 'tif', 'tiff', 'ico',
])

export function isImgExt(path) {
  if (!path) return false
  return IMG_EXT.has((path.split('.').pop() || '').toLowerCase())
}

export function fmtSize(n) {
  if (n == null) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = n
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return v.toFixed(1) + ' ' + units[i]
}

export function fmtTime(ts) {
  return new Date(ts * 1000).toLocaleString()
}

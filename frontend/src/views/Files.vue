<script setup>
import { ref, computed, onUnmounted, h, onMounted, onActivated, onDeactivated } from 'vue'
import {
  NCard, NButton, NSpace, NInput, NTag, NDataTable, NEmpty, NSpin, NAlert,
  NRadioGroup, NRadioButton, NPagination, NModal, NTooltip, useMessage, NProgress, NSelect,
  NPopover, NIcon, NDropdown, NDatePicker, NAutoComplete, NInputNumber, NText, NTree,
} from 'naive-ui'
import { SearchOutline } from '@vicons/ionicons5'
import { api, on } from '../lib/bridge'
import { renderMd as renderMdCore, onMdClick as handleMdClick } from '../lib/markdown'
import { CATEGORY_HUES } from '../lib/theme'
import { useI18n } from 'vue-i18n'
import { catLabel } from '../lib/i18n'

const message = useMessage()
const { t } = useI18n()

// ---------- 状态 ----------
const query = ref('')
const category = ref(null)
const loading = ref(false)
const items = ref([])
const total = ref(0)
const totalCapped = ref(false)   // FTS 命中超过 5000：计数封顶，显示 5000+
const page = ref(1)
const pageSize = 120
const thumbBase = ref(null)
const preview = ref(null)           // {path, url, index}
const scanning = ref(null)          // {stage, i, n, detail}
const lastEvent = ref(null)
const exporting = ref(false)
const sortBy = ref('mtime')
const sortOrder = ref('desc')
const sortOptions = computed(() => [
  { label: t('files.sort.mtime'), value: 'mtime' },
  { label: t('files.sort.name'), value: 'name' },
  { label: t('files.sort.size'), value: 'size' },
  { label: t('files.sort.ext'), value: 'ext' },
  { label: t('files.sort.relevance'), value: 'relevance' },   // 仅文本 FTS 搜索有效，其余场景后端安全回退 mtime
])
const orderOptions = computed(() => [
  { label: t('files.sort.desc'), value: 'desc' },
  { label: t('files.sort.asc'), value: 'asc' },
])
// ---------- 标签 ----------
const tagOptions = ref([])      // {label, value:id}
const tagFilter = ref([])       // 筛选选中的标签 id
const tagSel = ref({})          // path -> [tag_ids]（行内编辑暂存）

async function loadTags() {
  try {
    const r = await api('list_tags')
    tagList.value = r.tags || []
    tagOptions.value = (r.tags || []).map((tg) => ({ label: tg.name, value: tg.id }))
  } catch (e) { /* 忽略 */ }
}

// ---------- 标签管理（重命名/删除，后端 API 现成） ----------
const showTagMgr = ref(false)
const tagList = ref([])         // {id, name, c}

async function deleteTag(tg) {
  if (!window.confirm(t('files.confirmMsg.delTag', { name: tg.name }))) return
  await api('delete_tag', tg.id)
  tagList.value = tagList.value.filter((x) => x.id !== tg.id)
  tagOptions.value = tagOptions.value.filter((o) => o.value !== tg.id)
  message.success(t('files.msg.tagDeleted'))
}

async function renameTag(tg) {
  const name = window.prompt(t('files.confirmMsg.newTagName'), tg.name)
  if (!name || !name.trim() || name.trim() === tg.name) return
  await api('rename_tag', tg.id, name.trim())
  loadTags()
  message.success(t('files.msg.tagRenamed'))
}

function initRowTagSel(r) {
  const names = (r.tags || '').split('|').filter(Boolean)
  tagSel.value[r.path] = tagOptions.value.filter((o) => names.includes(o.label)).map((o) => o.value)
}

function createTag(label) {
  const trimmed = (label || '').trim()
  return { label: trimmed, value: 'new:' + trimmed }
}

async function saveTags(r) {
  const raw = tagSel.value[r.path] || []
  const ids = []
  let createdAny = false
  for (const v of raw) {
    if (typeof v === 'string' && v.startsWith('new:')) {
      const name = v.slice(4).trim()
      if (name) {
        const added = await api('add_tag', name)
        if (added && added.id) { ids.push(added.id); createdAny = true }
      }
    } else if (v != null) {
      ids.push(v)
    }
  }
  if (createdAny) await loadTags()
  const ok = await api('set_file_tags', r.path, ids)
  if (ok && ok.ok !== false) {
    const names = tagOptions.value.filter((o) => ids.includes(o.value)).map((o) => o.label)
    r.tags = names.length ? names.join('|') : null
    tagSel.value[r.path] = ids
    message.success(names.length ? t('files.msg.tagSaved') : t('files.msg.tagCleared'))
    loadTags()
  } else {
    message.error(t('files.msg.saveFailed'))
  }
}

// ---------- 保存的智能筛选 ----------
const savedSearches = ref([])
const showSaveSearch = ref(false)
const saveSearchName = ref('')

async function loadSavedSearches() {
  try { savedSearches.value = (await api('list_saved_searches')).items } catch (e) { /* 忽略 */ }
}

async function saveCurrentSearch() {
  const q = query.value.trim()
  if (!q) return message.warning(t('files.msg.needQuery'))
  const name = saveSearchName.value.trim()
  if (!name) return message.warning(t('files.msg.needName'))
  const r = await api('save_search', name, q)
  if (r.ok) {
    message.success(t('files.msg.filterSaved'))
    showSaveSearch.value = false
    saveSearchName.value = ''
    loadSavedSearches()
  } else {
    message.error(r.error || t('files.msg.saveFailed'))
  }
}

function applySaved(s) {
  query.value = s.query
  currentDir.value = null
  page.value = 1
  refresh()
  searchContent()
}

async function removeSaved(s) {
  await api('delete_saved_search', s.name)
  loadSavedSearches()
}

// ---------- 收藏夹（后端 API 现成，这里接线） ----------
const favSet = ref(new Set())
const favList = ref([])

async function loadFavs() {
  try {
    favList.value = (await api('list_favorites')).items
    favSet.value = new Set(favList.value.map((x) => x.path))
  } catch (e) { /* 忽略 */ }
}

async function toggleFav(row) {
  if (favSet.value.has(row.path)) {
    await api('remove_favorite', row.path)
    favSet.value = new Set([...favSet.value].filter((p) => p !== row.path))
    favList.value = favList.value.filter((x) => x.path !== row.path)
    message.info(t('files.msg.unfav'))
  } else {
    await api('add_favorite', row.path)
    favSet.value = new Set([...favSet.value, row.path])
    favList.value = [...favList.value, { path: row.path, note: '' }]
    message.success(t('files.msg.fav'))
  }
}

function openFav(p) { api('open_path', p) }

async function editFavNote(f) {
  const v = window.prompt(t('files.confirmMsg.notePrompt'), f.note || '')
  if (v === null) return
  const note = v.trim()
  if (note === (f.note || '')) return
  const r = await api('set_favorite_note', f.path, note)
  if (r && r.ok === false) { message.error(r.error || t('files.msg.saveFailed')); return }
  f.note = note
  message.success(note ? t('files.msg.noteSaved') : t('files.msg.noteCleared'))
}

async function removeFav(p) {
  await api('remove_favorite', p)
  favList.value = favList.value.filter((x) => x.path !== p)
  favSet.value = new Set([...favSet.value].filter((x) => x !== p))
}

// ---------- 批量操作（重命名 / 删除到回收站 / 复制路径） ----------
const checkedRows = ref([])
const renameModal = ref(false)
const renameMode = ref('seq')
const renamePrefix = ref(t('files.defaultPrefix'))
const renameTpl = ref('{date}_{name}_{seq:02}')
const renameStart = ref(1)
const renameFind = ref('')
const renameReplace = ref('')
const renameRows = ref([])      // [{src, new_name}]
const renameLoading = ref(false)

const baseName = (p) => p.split(/[\\/]/).pop()

// checkedRows 绑定的是 row-key（路径字符串），不是行对象——
// 需要行对象（name/ext/category）时从这里取回
function checkedRowObjs() {
  return checkedRows.value.map((p) =>
    items.value.find((x) => x.path === p) || { path: p, name: baseName(p) })
}

// 网格视图的勾选也走同一个 checkedRows（路径数组），两种视图选择状态互通
const isChecked = (p) => checkedRows.value.includes(p)
function toggleCheck(p) {
  checkedRows.value = isChecked(p)
    ? checkedRows.value.filter((x) => x !== p)
    : [...checkedRows.value, p]
}

async function aiSuggest() {
  if (!checkedRows.value.length) return
  renameLoading.value = true
  try {
    const r = await api('ai_rename', JSON.parse(JSON.stringify(checkedRowObjs())))
    if (r.suggestions.length) {
      renameRows.value = r.suggestions
      message.success(t('files.msg.aiNames', { n: r.suggestions.length }))
    } else {
      message.warning(t('files.msg.aiEmpty'))
    }
  } catch (e) { message.error(String(e)) }
  renameLoading.value = false
}

function openRename() {
  renameMode.value = 'seq'
  genRenameRows()
  renameModal.value = true
}

// 单文件重命名（右键/F2）：传入路径字符串，预填原名
function startSingleRename(path) {
  renameMode.value = 'single'
  renameRows.value = [{ src: path, new_name: baseName(path) }]
  renameModal.value = true
}

function _splitFileParts(it) {
  const full = baseName(it.path)
  const dot = full.lastIndexOf('.')
  if (dot > 0) return { stem: full.slice(0, dot), ext: full.slice(dot + 1) }
  return { stem: full, ext: '' }
}

function _fmtDateYmd(ts) {
  const d = ts ? new Date(ts * 1000) : new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function _parentName(p) {
  const parts = (p || '').split(/[\\/]/).filter(Boolean)
  return parts.length >= 2 ? parts[parts.length - 2].replace(':', '') : 'root'
}

function genRenameRows() {
  if (renameMode.value === 'single') return  // 单文件：保持预填行，用户在输入框里改
  const sel = checkedRowObjs()
  if (renameMode.value === 'seq') {
    renameRows.value = sel.map((it, i) => {
      const { ext } = _splitFileParts(it)
      return {
        src: it.path,
        new_name: renamePrefix.value + ((renameStart.value ?? 1) + i) + (ext ? '.' + ext : ''),
      }
    })
  } else if (renameMode.value === 'tpl') {
    const tpl = (renameTpl.value || '{name}_{seq:02}').trim() || '{name}_{seq:02}'
    renameRows.value = sel.map((it, i) => {
      const { stem, ext } = _splitFileParts(it)
      const seqNum = (renameStart.value ?? 1) + i
      let out = tpl
        .replace(/\{date\}/gi, _fmtDateYmd(it.photo_time || it.mtime))
        .replace(/\{parent\}/gi, _parentName(it.path))
        .replace(/\{name\}/gi, stem)
        .replace(/\{seq:0?(\d+)\}/gi, (_, w) => String(seqNum).padStart(Math.min(8, Number(w) || 1), '0'))
        .replace(/\{seq\}/gi, String(seqNum))
      if (ext && !out.toLowerCase().endsWith('.' + ext.toLowerCase())) {
        out += '.' + ext
      }
      return { src: it.path, new_name: out }
    })
  } else if (renameMode.value === 'replace') {
    renameRows.value = sel.map((it) => {
      const full = it.name || baseName(it.path)
      return {
        src: it.path,
        new_name: renameFind.value ? full.replaceAll(renameFind.value, renameReplace.value) : full,
      }
    })
  }
}

const _ILLEGAL_NAME_RE = /[\\/:*?"<>|]/
const renameWarn = computed(() => {
  let illegal = 0
  let dup = 0
  const seen = new Set()
  for (const r of renameRows.value) {
    const nm = (r.new_name || '').trim()
    if (!nm) continue
    if (_ILLEGAL_NAME_RE.test(nm)) illegal++
    const dir = (r.src || '').replace(/[\\/][^\\/]*$/, '').toLowerCase()
    const key = dir + '/' + nm.toLowerCase()
    if (seen.has(key)) dup++
    else seen.add(key)
  }
  return { illegal, dup }
})

async function doRename() {
  if (renameWarn.value.illegal > 0) return
  const rows = renameRows.value
    .filter((r) => r.new_name && r.new_name.trim() && r.new_name.trim() !== baseName(r.src))
    .map((r) => ({ src: r.src, new_name: r.new_name.trim() }))
  if (!rows.length) return message.warning(t('files.msg.renameNone'))
  const r = await api('rename_files', JSON.parse(JSON.stringify(rows)))
  const ok = r.results.filter((x) => x.ok).length
  message.success(t('files.msg.renamed', { ok, all: r.results.length }))
  renameModal.value = false
  checkedRows.value = []
  refresh()
}

async function trashSelected(paths = null) {
  const fromChecked = !paths
  paths = paths || [...checkedRows.value]  // checkedRows 存的就是路径
  if (!paths.length) return
  const ok = window.confirm(t('files.confirmMsg.trash', { n: paths.length }))
  if (!ok) return
  const r = await api('trash_files', JSON.parse(JSON.stringify(paths)))
  const okN = r.results.filter((x) => x.ok).length
  message.success(t('files.msg.trashed', { ok: okN, all: paths.length }))
  if (fromChecked) checkedRows.value = []
  refresh()
}

// ---------- 移动到 / 复制到（paths 省略时作用于勾选行；右键菜单会显式传入） ----------
const transferring = ref(false)
async function transferFiles(mode, paths = null) {
  const fromChecked = !paths
  paths = paths || [...checkedRows.value]  // checkedRows 存的就是路径
  if (!paths.length) return
  const dest = await api('pick_folder')
  if (!dest) return
  transferring.value = true
  try {
    const r = await api('transfer_files', JSON.parse(JSON.stringify(paths)), dest, mode)
    const ok = r.results.filter((x) => x.ok).length
    const fail = r.results.length - ok
    if (fail === 0) {
      const tip = mode === 'move' ? t('files.msg.undoHint') : ''
      message.success(mode === 'move'
      ? t('files.msg.moved', { n: ok, tip })
      : t('files.msg.copied', { n: ok, tip }))
    } else {
      message.warning(t(mode === 'move' ? 'files.msg.partialMove' : 'files.msg.partialCopy', { ok, fail }))
    }
    if (fromChecked) checkedRows.value = []
    refresh()
  } catch (e) { message.error(String(e)) }
  transferring.value = false
}

async function copyPaths() {
  const text = [...checkedRows.value].join('\n')  // checkedRows 存的就是路径
  try {
    await navigator.clipboard.writeText(text)
    message.success(t('files.msg.pathCopied'))
  } catch (e) { message.error(t('files.msg.copyFailed')) }
}

// ---------- 右键菜单（右键行在勾选集合内 = 作用于全部勾选，否则作用于该行） ----------
const menuShow = ref(false)
const menuX = ref(0)
const menuY = ref(0)
const menuRow = ref(null)

// 系统 OCR 可用性（null = 未探测）。不阻塞列表渲染：探测结果回来后再刷新菜单项状态
const ocrSt = ref(null)
function loadOcrStatus() {
  api('ocr_status').then((s) => { ocrSt.value = s }).catch(() => {})
}

const menuOptions = computed(() => {
  const row = menuRow.value
  if (!row) return []
  const many = checkedRows.value.includes(row.path) && checkedRows.value.length > 1
  const n = `（${checkedRows.value.length}）`
  const tools = []
  if (isImg(row)) {
    const off = ocrSt.value && !ocrSt.value.available
    tools.push(off
      ? {
          label: t('files.menu.ocrOff'),
          key: 'ocr',
          disabled: true,
          title: `${ocrSt.value.reason}${ocrSt.value.hint ? '。' + ocrSt.value.hint : ''}`
        }
      : { label: t('files.menu.ocr'), key: 'ocr' })
  }
  tools.push({ label: t('files.menu.hash'), key: 'hash' })
  return [
    ...(many ? [] : [
      { label: t('files.menu.open'), key: 'open' },
      { label: t('files.menu.preview'), key: 'preview' },
      { label: t('files.menu.location'), key: 'location' },
      { type: 'divider', key: 'd1' },
    ]),
    { label: favSet.value.has(row.path) ? t('files.menu.unstar') : t('files.menu.star'), key: 'fav' },
    { label: t('files.menu.copyPath') + (many ? n : ''), key: 'copypath' },
    { label: t('files.menu.move') + (many ? n : ''), key: 'move' },
    { label: t('files.menu.copy') + (many ? n : ''), key: 'copy' },
    { type: 'divider', key: 'd2' },
    ...(many ? [] : [{ label: t('files.menu.rename'), key: 'rename' },
      { label: t('files.menu.tools'), key: 'tools', children: tools }]),
    { label: t('files.menu.trash') + (many ? n : ''), key: 'trash' },
  ]
})

function openMenu(e, row) {
  e.preventDefault()
  menuRow.value = row
  menuX.value = e.clientX
  menuY.value = e.clientY
  menuShow.value = true
}

function menuPaths() {
  const row = menuRow.value
  if (row && checkedRows.value.includes(row.path) && checkedRows.value.length > 1) {
    return [...checkedRows.value]
  }
  return [row.path]
}

async function onMenuSelect(key) {
  menuShow.value = false
  const row = menuRow.value
  if (!row) return
  const paths = menuPaths()
  if (key === 'open') openItem(row)
  else if (key === 'preview') isImg(row) ? openPreview(row) : previewFile(row)
  else if (key === 'location') api('open_location', row.path)
  else if (key === 'fav') toggleFav(row)
  else if (key === 'copypath') {
    try {
      await navigator.clipboard.writeText(paths.join('\n'))
      message.success(t('files.msg.pathCopied'))
    } catch (e) { message.error(t('files.msg.copyFailed')) }
  }
  else if (key === 'move') transferFiles('move', paths)
  else if (key === 'copy') transferFiles('copy', paths)
  else if (key === 'rename') startSingleRename(row.path)
  else if (key === 'ocr' || key === 'hash') openTool(key, row.path)
  else if (key === 'trash') trashSelected(paths)
}

// ---------- 工具结果弹窗（OCR / 哈希） ----------
const toolModal = ref(null)   // {title, loading, text}

function openTool(kind, path) {
  toolModal.value = {
    title: kind === 'ocr' ? t('files.menu.ocr') : t('files.menu.hash'),
    loading: true, text: '',
  }
  const call = kind === 'ocr' ? api('ocr_extract', path) : api('file_hash', path, 'sha256')
  call.then((r) => {
    toolModal.value = {
      ...toolModal.value, loading: false,
      text: r.ok ? (kind === 'ocr' ? (r.text || t('files.msg.ocrEmpty'))
        : `${r.algo.toUpperCase()}: ${r.hash}`) : t('files.msg.failed', { e: r.error }),
    }
  }).catch((e) => {
    toolModal.value = { ...toolModal.value, loading: false, text: t('files.msg.failed', { e: String(e) }) }
  })
}

async function copyToolText() {
  try {
    await navigator.clipboard.writeText(toolModal.value.text)
    message.success(t('files.msg.copied'))
  } catch (e) { message.error(t('files.msg.copyFailed')) }
}

let searchTimer = null
let offs = []
offs.push(on('lib_scan_start', () => { scanning.value = { stage: 'scan', i: 0, n: 0, detail: '' } }))
offs.push(on('lib_scan_progress', (p) => { scanning.value = p }))
offs.push(on('lib_scan_done', (p) => {
  scanning.value = null
  if (p.result && p.result.added != null) {
    message.success(t('files.msg.indexUpdated', { a: p.result.added, u: p.result.updated, r: p.result.removed, t: p.stats.files }))
  }
  refresh()
}))
offs.push(on('lib_scan_error', (e) => { scanning.value = null; message.error(String(e)) }))
offs.push(on('lib_file_event', (e) => { lastEvent.value = e }))
// 窗口从托盘恢复：隐藏期间事件被后端跳过，重新拉一次数据自愈
offs.push(on('lib_resync', () => { scanning.value = null; lastEvent.value = null; refresh() }))
onUnmounted(() => offs.forEach((f) => f()))

// ---------- 搜索 ----------
const searchHistory = ref([])
const dirTreeData = ref([])
const dirExpanded = ref(true)
const dirTreePattern = ref('')   // 目录树搜索（filterable）
const currentDir = ref(null)   // 当前目录过滤（null = 全部）
// 默认只展开 5 个盘根（避免万级节点卡 DOM）
const defaultExpandedDirs = computed(() => dirTreeData.value.map(n => n.path))

async function loadSearchHistory() {
  try { searchHistory.value = (await api('search_history')).history } catch (e) { /* 忽略 */ }
}
async function loadDirTree() {
  try { dirTreeData.value = (await api('dir_tree')).tree } catch (e) { /* 忽略 */ }
}

// 树默认折叠，没必要在进页面时就做一次全表聚合（68 万行实测 613ms）。
// 每次展开都调：后端有 120s 缓存 + 过期后台重算，命中时几乎瞬时，
// 又能拿到重扫之后的新结构（只在为空时取会导致重扫后树一直不刷新）。
function toggleDirTree() {
  dirExpanded.value = !dirExpanded.value
  if (dirExpanded.value) loadDirTree()
}
function saveHistory() {
  const q = query.value.trim()
  if (q) api('save_search_history', q)
}
const historyOptions = computed(() =>
  searchHistory.value.map((h) => ({ label: h, value: h })))
function pickHistory(v) {
  query.value = v
  page.value = 1
  refresh()
  searchContent()
}

// 目录树 → 点击过滤（path: 语法，searchContent 会对 path: 前缀做内容搜索，无需内容匹配时跳过）
function pickDir(dir) {
  currentDir.value = dir || null
  if (!dir) {
    query.value = ''
  } else {
    query.value = /\s/.test(dir) ? `path:"${dir}"` : `path:${dir}`
  }
  page.value = 1
  refresh()
  if (dir) searchContent()
}
// 每层最多渲染 60 个：C:// 下常有几百个子目录，全渲染既卡又要拖很久。
// 超出的用搜索框定位（后端已按文件数降序，重要的排在前面）。
const TREE_PAGE = 60

function treeDataFor(tree, pat = '') {
  const p = (pat || '').trim().toLowerCase()
  const walk = (list) => {
    const out = []
    for (const n of (list || []).slice(0, TREE_PAGE)) {
      const kids = walk(n.children)
      // 保留：自身命中，或子节点有命中（命中子节点时连同祖先链一起显示）
      if (!p || n.name.toLowerCase().includes(p) || kids.length) {
        out.push({ label: `${n.name}（${n.files}）`, key: n.path, children: kids })
      }
    }
    return out
  }
  return walk(tree)
}

const dirTreeShown = computed(() => treeDataFor(dirTreeData.value, dirTreePattern.value))

// 扫描进度百分比：n 还没来（0/0）时保持 0，条走 processing 动画即可
const scanPct = computed(() => scanning.value?.n
  ? Math.round(scanning.value.i / scanning.value.n * 100)
  : 0)

const scanStageText = computed(() => ({
  scan: t('files.scan.scan'), index: t('files.scan.index'),
  clean: t('files.scan.clean'), done: t('files.scan.done'),
}[scanning.value?.stage] || t('files.scan.scan')))

function onQueryInput() {
  // n-auto-complete 的清空按钮 emit 的是 null 而不是 ''（AutoComplete.handleClear
  // → doUpdateValue(null)）。不归一会让下面和模板里的 query.trim() 抛 TypeError，
  // 而渲染期抛错的后果是搜索栏之后的整片界面都不渲染——看起来就是「全没了」。
  if (query.value == null) query.value = ''
  if (!query.value.trim()) {
    currentDir.value = null
    contentResults.value = null
  }
  page.value = 1
  clearTimeout(searchTimer)
  // 120ms：Everything 式「输入即结果」——防抖过长会打断打字节奏
  searchTimer = setTimeout(() => {
    refresh()
  }, 120)
}

// 回车即走：Enter 打开第一项结果；Shift+Enter 搜内容（RAG 较慢，不混在打字流里）
function onSearchEnter(e) {
  saveHistory()
  if (e.shiftKey) {
    searchContent()
    return
  }
  if (!checkedRows.value.length && items.value.length) {
    api('open_path', items.value[0].path)
  }
}

// ---------- 视图模式（列表 / 网格 / 时间线，偏好存后端） ----------
const viewMode = ref('list')
function setViewMode(m) {
  viewMode.value = m
  if (m === 'timeline') {
    // 时间线按天分组，必须按修改时间倒序才有意义
    sortBy.value = 'mtime'
    sortOrder.value = 'desc'
    page.value = 1
    refresh()
  }
  api('set_ui_state', 'view_mode', m).catch(() => {})
}

// ---------- 时间线（区间走后端 mtime 过滤；注意这是修改时间，不是创建时间） ----------
const timeRange = ref('all')          // all | today | week | month | custom
const customRange = ref(null)         // [ms, ms]，n-date-picker daterange
const timeChips = computed(() => [
  { key: 'all', label: t('files.time.all') },
  { key: 'today', label: t('files.time.today') },
  { key: 'week', label: t('files.time.week') },
  { key: 'month', label: t('files.time.month') },
  { key: 'custom', label: t('files.time.custom') },
])

function _startOfDay(d) {
  const x = new Date(d)
  x.setHours(0, 0, 0, 0)
  return x
}

// 后端区间是左闭右开（mtime>=from AND mtime<to），to=null 表示不设上界
const mtimeRange = computed(() => {
  const now = new Date()
  if (timeRange.value === 'today') return { from: +_startOfDay(now) / 1000, to: null }
  if (timeRange.value === 'week') {
    const d = _startOfDay(now)
    d.setDate(d.getDate() - ((d.getDay() + 6) % 7))   // 周一为一周起点
    return { from: +d / 1000, to: null }
  }
  if (timeRange.value === 'month') {
    const d = _startOfDay(now)
    d.setDate(1)
    return { from: +d / 1000, to: null }
  }
  if (timeRange.value === 'custom') {
    const v = customRange.value
    if (!Array.isArray(v) || v.length !== 2 || !v[0] || !v[1]) return { from: null, to: null }
    return {
      from: +_startOfDay(v[0]) / 1000,
      to: +_startOfDay(new Date(v[1]).getTime() + 86400000) / 1000,  // 结束日整天算入内
    }
  }
  return { from: null, to: null }
})

function pickTimeRange(k) {
  timeRange.value = k
  if (k === 'custom' && !customRange.value) {
    const end = _startOfDay(new Date())
    customRange.value = [+new Date(+end - 6 * 86400000), +end]   // 首次给「近 7 天」
  }
  page.value = 1
  refresh()
}

const weekNames = computed(() => t('files.week').split(','))
function fmtClock(mtime) {
  const d = new Date((mtime || 0) * 1000)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

function onCustomRange(v) {
  customRange.value = v
  page.value = 1
  refresh()
}

function dayLabel(d) {
  const s = _startOfDay(d)
  const diff = Math.round((+(_startOfDay(new Date())) - +s) / 86400000)
  const date = t('files.dayMd', { m: s.getMonth() + 1, d: s.getDate() })
  const w = weekNames.value[s.getDay()] || ''
  if (diff === 0) return t('files.dayToday', { date, w })
  if (diff === 1) return t('files.dayYesterday', { date, w })
  if (diff > 1 && diff <= 7) return t('files.dayAgo', { n: diff, date, w })
  return t('files.dayYear', { y: s.getFullYear(), date, w })
}

// 按本地日期分组（时间线视图用；图片优先用 EXIF photo_time）
const groupedByDay = computed(() => {
  const out = []
  const map = new Map()
  for (const it of items.value) {
    const d = new Date(((it.photo_time || it.mtime) || 0) * 1000)
    const key = `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`
    if (!map.has(key)) {
      const g = { key, label: dayLabel(d), items: [] }
      map.set(key, g)
      out.push(g)
    }
    map.get(key).items.push(it)
  }
  return out
})

// ---------- 键盘速查 ----------
const showKeys = ref(false)

async function exportCsv() {
  exporting.value = true
  try {
    const r = await api('export_csv', query.value || null, category.value, sortBy.value, sortOrder.value)
    if (!r.count) { message.warning(t('files.msg.exportNone')); return }
    const blob = new Blob([r.csv], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `文件清单-${new Date().toISOString().slice(0, 10)}.csv`
    a.click()
    URL.revokeObjectURL(url)
    message.success(t('files.msg.exported', { n: r.count }))
  } catch (e) { message.error(t('files.msg.exportFailed', { e })) }
  exporting.value = false
}

let refreshSeq = 0
async function refresh() {
  const seq = ++refreshSeq
  loading.value = true
  try {
    if (!thumbBase.value) {
      // 只要缩略图服务地址——get_status 里 Ollama 探测 + 83 万行统计太重，
      // 不能作为列表页每次进入的前置依赖
      const tb = await api('thumb_base')
      thumbBase.value = tb.base
    }
    let r = await api('browse_files', query.value || null, category.value, null,
      (page.value - 1) * pageSize, pageSize, sortBy.value, sortOrder.value,
      tagFilter.value.length ? tagFilter.value : null,
      mtimeRange.value.from, mtimeRange.value.to)
    if (seq !== refreshSeq) return
    // 页码越界自愈（如在末页删除文件或筛选缩小后当前页为空）：自动退回最后一页重取
    if (!r.items.length && r.total > 0 && page.value > 1) {
      page.value = Math.max(1, Math.ceil(r.total / pageSize))
      r = await api('browse_files', query.value || null, category.value, null,
        (page.value - 1) * pageSize, pageSize, sortBy.value, sortOrder.value,
        tagFilter.value.length ? tagFilter.value : null,
        mtimeRange.value.from, mtimeRange.value.to)
      if (seq !== refreshSeq) return
    }
    items.value = r.items
    total.value = r.total
    totalCapped.value = !!r.total_capped
  } catch (e) {
    if (seq !== refreshSeq) return
    // SQLite 错误（IntegrityError 等）通常是临时状态，只 console 不打扰用户
    console.error('refresh failed:', e)
    message.warning(t('files.msg.listFail'))
  }
  if (seq === refreshSeq) loading.value = false
}

function pickCategory(c) {
  category.value = category.value === c ? null : c
  page.value = 1
  refresh()
}

const CATEGORIES = ['文档', '图片', '视频', '音频', '压缩包', '安装包', '代码', '数据', '字体', '其他']
// 分类值是后端返回的中文常量，只翻译显示，筛选仍按原值传（catLabel 见 lib/i18n）

const isImg = (it) => ['jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'ico', 'svg', 'tif', 'tiff', 'heic', 'heif'].includes((it.ext || '').toLowerCase())
// 缩略图容错：Pillow 不解 SVG，且破损图 / 监控根外的 SendTo 文件 /thumb 会回 403/404，
// 失败路径记入 brokenThumbs 自动回退彩色扩展名徽章，杜绝界面出现碎图图标
const brokenThumbs = ref(new Set())
const canThumb = (it) => isImg(it) && (it.ext || '').toLowerCase() !== 'svg' && !!thumbBase.value && !brokenThumbs.value.has(it.path)
function markThumbBroken(p) {
  if (!p || brokenThumbs.value.has(p)) return
  const next = new Set(brokenThumbs.value)
  next.add(p)
  brokenThumbs.value = next
}

const thumbUrl = (it) => `${thumbBase.value}/thumb?p=${encodeURIComponent(it.path)}`
const previewUrl = (it) => `${thumbBase.value}/preview?p=${encodeURIComponent(it.path)}`

function openItem(it) { api('open_path', it.path) }

// 灯箱翻页：只在本页图片列表中循环（←/→ 或按钮）
const imgItems = computed(() => items.value.filter(isImg))
function openPreview(it) {
  const idx = imgItems.value.findIndex(x => x.path === it.path)
  preview.value = { path: it.path, url: previewUrl(it), index: Math.max(0, idx) }
}
function stepPreview(delta) {
  const list = imgItems.value
  if (!preview.value || !list.length) return
  const cur = preview.value.index ?? 0
  const ni = (cur + delta + list.length) % list.length
  const it = list[ni]
  preview.value = { path: it.path, url: previewUrl(it), index: ni }
}

// ---------- 内置预览（文本/Markdown/PDF/图片） ----------
const filePreview = ref(null)   // {type, content?, url?, name?}
const previewQuery = ref('')    // 从内容搜索进来时的关键词，用于文本高亮
// 旧版 .doc 不支持预览与解析，给一句能照做的提示，而不是泛泛的「该格式不支持」
const isLegacyDoc = (name) => /\.doc$/i.test(name || '')
const previewLoading = ref(false)
const summarizing = ref(false)
const summaryText = ref(null)   // {ok, summary?, error?}

// AI 总结仅对"可文本提取"格式开放（与 backend/knowledge/parsers.py SUPPORTED 对齐）。
// png/jpg/mp4 等二进制/媒体文件不显示该按钮，避免误导用户。
const SUMMARY_EXTS = new Set([
  'pdf', 'docx', 'pptx', 'xlsx', 'txt', 'md', 'markdown', 'rst', 'log',
  'csv', 'tsv', 'json', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'xml', 'html', 'htm', 'eml',
  'py', 'js', 'ts', 'vue', 'java', 'go', 'rs', 'c', 'cpp', 'h', 'cs', 'sql', 'sh', 'ps1', 'bat',
])
const canSummarize = computed(() => {
  const p = filePreview.value?.path
  if (!p) return false
  const ext = (p.split('.').pop() || '').toLowerCase()
  return SUMMARY_EXTS.has(ext)
})

async function summarizeFile() {
  const p = filePreview?.value?.path
  if (!p) return
  summarizing.value = true
  summaryText.value = null
  try {
    summaryText.value = await api('summarize_file', p)
  } catch (e) {
    summaryText.value = { ok: false, error: String(e) }
  }
  summarizing.value = false
}

async function copySummary() {
  if (!summaryText.value?.summary) return
  try {
    await navigator.clipboard.writeText(summaryText.value.summary)
    message.success(t('files.msg.clipCopied'))
  } catch (e) {
    message.error(t('files.msg.exportFailed', { e: String(e) }))
  }
}

async function previewFile(it, opts = {}) {
  previewLoading.value = true
  summaryText.value = null               // 切换文件时清空上一份文档的 AI 摘要
  previewQuery.value = opts.q || ''      // 只有从内容搜索进来才高亮，普通打开不留旧词
  try {
    const r = await api('preview_file', it.path)
    if ((r.type === 'image' || r.type === 'pdf') && !r.url && thumbBase.value) {
      r.url = `${thumbBase.value}/preview?p=${encodeURIComponent(it.path)}`
    }
    if (r.type === 'pdf' && r.url && opts.page) {
      // PDF 命中页码：Chromium 内置阅读器认 #page=N（片断不发往服务端）
      r.url += `#page=${opts.page}`
    }
    r.path = it.path
    filePreview.value = r
  } catch (e) { message.error(String(e)) }
  previewLoading.value = false
}

// 文本预览的命中高亮：拆成片段渲染，不走 v-html，避免把文件内容当 HTML 解析
const previewHits = computed(() => {
  const text = filePreview.value?.type === 'text' ? filePreview.value.content : ''
  const q = previewQuery.value
  if (!text || !q) return null
  const lower = text.toLowerCase()
  const lq = q.toLowerCase()
  const out = []
  let i = 0
  while (out.length < 400) {
    const at = lower.indexOf(lq, i)
    if (at === -1) break
    if (at > i) out.push({ t: text.slice(i, at) })
    out.push({ t: text.slice(at, at + q.length), hit: true })
    i = at + q.length
  }
  if (!out.length) return null
  if (i < text.length) out.push({ t: text.slice(i) })
  return out
})

function renderMd(src) {
  return renderMdCore(src, { copyLabel: t('files.preview.copy') })
}

function onMdClick(e) {
  return handleMdClick(e, {
    onOpenUrl: (href) => api('open_url', href),
    copiedText: '✓',
  })
}

// ---------- 快捷键（仅在本页激活且快速唤起层未打开时响应，防止 KeepAlive 下跨页劫持按键） ----------
const isActive = ref(true)
const searchInput = ref(null)
function onKeydown(e) {
  if (!isActive.value || document.querySelector('.fb-ql-backdrop')) return
  const tag = e.target?.tagName
  const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || e.target?.isContentEditable
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
    e.preventDefault()
    e.stopPropagation()
    searchInput.value?.focus()
    try { searchInput.value?.select?.() } catch (e2) { /* 部分版本无 select */ }
    return
  }
  if (inInput) return
  // Space：拦掉默认行为（滚动 / 复选框在 keyup 上的激活），
  // 实际开关逻辑在 onKeyUp（浏览器对空格的激活行为发生在 keyup）
  if (e.key === ' ' &&
      (preview.value || filePreview.value || checkedRows.value.length)) {
    e.preventDefault()
    e.stopPropagation()
    return
  }
  // 灯箱：Esc 关闭，←/→ 翻页
  if (preview.value) {
    if (e.key === 'Escape') {
      e.preventDefault()
      e.stopPropagation()
      preview.value = null
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault()
      e.stopPropagation()
      stepPreview(-1)
    } else if (e.key === 'ArrowRight') {
      e.preventDefault()
      e.stopPropagation()
      stepPreview(1)
    }
    return
  }
  // 文件预览弹窗：Esc 关闭
  if (filePreview.value) {
    if (e.key === 'Escape') {
      e.preventDefault()
      e.stopPropagation()
      filePreview.value = null
      summaryText.value = null
    }
    return
  }
  if (renameModal.value) return  // 重命名弹窗打开时不响应列表快捷键
  if (e.key === '?') {
    e.preventDefault()
    e.stopPropagation()
    showKeys.value = true
    return
  }
  if (!checkedRows.value.length) return  // 未选中时不劫持任何按键
  // 以下快捷键在捕获阶段处理后阻断传播：鼠标点完勾选框后焦点停在
  // 复选框上，Enter 会被它当成「切换勾选」，必须拦在前面
  if (e.key === 'Enter') {
    e.preventDefault()
    e.stopPropagation()
    api('open_path', checkedRows.value[0])  // checkedRows 存路径
  } else if (e.key === 'F2') {
    e.preventDefault()
    e.stopPropagation()
    checkedRows.value.length === 1 ? startSingleRename(checkedRows.value[0]) : openRename()
  } else if (e.key === 'Delete') {
    e.preventDefault()
    e.stopPropagation()
    trashSelected()
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {
    e.preventDefault()
    e.stopPropagation()
    checkedRows.value = items.value.map((r) => r.path)  // 绑的是 row-key（路径），不是行对象
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'c') {
    e.preventDefault()
    e.stopPropagation()
    copyPaths()
  }
}

// Space 的开/关都在 keyup 处理：keydown 阶段复选框尚未消费空格，
// 此时切状态会被 keyup 的默认激活行为立刻翻回去
function onKeyUp(e) {
  if (!isActive.value || document.querySelector('.fb-ql-backdrop')) return
  if (e.key !== ' ') return
  const tag = e.target?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || e.target?.isContentEditable) return
  if (preview.value || filePreview.value) {
    e.preventDefault()
    e.stopPropagation()
    preview.value = null
    filePreview.value = null
    summaryText.value = null
    return
  }
  if (renameModal.value || !checkedRows.value.length) return
  e.preventDefault()
  e.stopPropagation()
  const p = checkedRows.value[0]                     // 路径字符串
  const row = items.value.find((x) => x.path === p) || { path: p }
  isImg(row) ? openPreview(row) : previewFile(row)
}
onActivated(() => {
  isActive.value = true
  loadTags()
  loadFavs()
})
onDeactivated(() => {
  isActive.value = false
  menuShow.value = false
})
onMounted(() => {
  // 捕获阶段：赶在聚焦的复选框等控件消费按键之前处理列表快捷键
  window.addEventListener('keydown', onKeydown, true)
  window.addEventListener('keyup', onKeyUp, true)
  window.addEventListener('fb-toast', onToast)
  loadTags()
  loadSearchHistory()
  loadFavs()
  loadSavedSearches()
  loadOcrStatus()
  loadDirTree()
  api('get_ui_state').then(({ state }) => {
    const m = state && state.view_mode
    if (m === 'grid' || m === 'timeline') viewMode.value = m
  }).catch(() => {})
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown, true)
  window.removeEventListener('keyup', onKeyUp, true)
  window.removeEventListener('fb-toast', onToast)
})

// 后端 SendTo/右键 触发的 toast 通知（App.vue 顶层不能 useMessage，转发到这里）
function onToast(e) {
  const d = e?.detail
  if (!d) return
  if (d.type === 'success') message.success(d.text)
  else if (d.type === 'error') message.error(d.text)
  else message.info(d.text)
}

// 双击打开；右键呼出菜单
const rowProps = (row) => ({
  onDblclick: () => openItem(row),
  onContextmenu: (e) => openMenu(e, row),
})

// 内容搜索（知识库文档 + 图片语义描述）
const contentResults = ref(null)
const contentLoading = ref(false)
let contentSeq = 0
async function searchContent() {
  if (!query.value.trim()) {
    contentSeq++
    contentResults.value = null
    contentLoading.value = false
    return
  }
  const seq = ++contentSeq
  contentLoading.value = true
  try {
    const r = await api('global_search', query.value)
    if (seq !== contentSeq) return
    contentResults.value = r.content
  } catch (e) {
    if (seq !== contentSeq) return
    message.error(String(e))
  }
  if (seq === contentSeq) contentLoading.value = false
}
function goToView(target) {
  window.dispatchEvent(new CustomEvent('fb-goto', { detail: target }))
}
function clearSearchAndFilters() {
  query.value = ''
  category.value = null
  contentResults.value = null
  page.value = 1
  refresh()
}
// 内容命中：图片走灯箱，其余走内置预览；PDF 按命中块的 [第N页] 直接定位
function openContentFile(p, hint) {
  if (isContentImg({ file_path: p })) { openPreviewByPath(p); return }
  const m = /\[第(\d+)页\]/.exec(hint || '')
  return previewFile({ path: p }, { page: m ? Number(m[1]) : 0,
    q: (query.value || '').trim() })
}
function isContentImg(r) {
  return r.type === 'image' || /\.(jpe?g|png|gif|bmp|webp|heic|heif|tiff?)$/i.test(r.file_path || '')
}
const contentThumb = (r) => thumbBase.value ? `${thumbBase.value}/thumb?p=${encodeURIComponent(r.file_path)}` : ''
function openPreviewByPath(p) {
  const idx = imgItems.value.findIndex(x => x.path === p)
  preview.value = { path: p, url: `${thumbBase.value}/preview?p=${encodeURIComponent(p)}`, index: Math.max(0, idx) }
}

// 类别 → 徽章色相（共享设计令牌，见 lib/theme.js）
const _HUES = CATEGORY_HUES

// 列表列
const columns = computed(() => [
  { title: ' ', key: 'thumb', width: 56,
    render: (r) => canThumb(r)
      ? h('div', { class: 'fb-row-thumb' },
          h('img', { src: thumbUrl(r), loading: 'lazy', alt: '', onError: () => markThumbBroken(r.path) }))
      : h('div', {
          class: 'fb-ext-badge',
          style: { '--h': String(_HUES[r.category] || 220) },
          title: '.' + (r.ext || ''),
        }, (r.ext || 'file').slice(0, 4).toUpperCase()) },
  { title: '', key: 'fav', width: 40,
    render: (r) => h('span', {
      style: 'cursor:pointer;font-size:15px;color:' +
        (favSet.value.has(r.path) ? '#f0a020' : 'rgba(127,127,127,.35)'),
      title: favSet.value.has(r.path) ? t('files.fav.unstar') : t('files.fav.star'),
      onClick: (e) => { e.stopPropagation(); toggleFav(r) },
      onDblclick: (e) => e.stopPropagation(),
    }, favSet.value.has(r.path) ? '★' : '☆') },
  { title: t('files.col.name'), key: 'name', ellipsis: { tooltip: true },
    render: (r) => h('span', { style: 'cursor:pointer', onClick: () => previewFile(r),
      title: t('files.col.nameHint') }, r.name) },
  { title: t('files.col.category'), key: 'category', width: 90, render: (r) => h(NTag, { size: 'small', bordered: false }, { default: () => catLabel(r.category) }) },
  { title: t('files.col.size'), key: 'size', width: 100, render: (r) => fmtSize(r.size) },
  { title: t('files.col.mtime'), key: 'mtime', width: 160, render: (r) => new Date(r.mtime * 1000).toLocaleString() },
  { title: t('files.col.tags'), key: 'tags', width: 140, render: (r) => h(NPopover, {
      trigger: 'click', placement: 'left',
      onUpdateShow: (v) => { if (v) initRowTagSel(r) },
    }, {
      trigger: () => h('span', {
        style: 'cursor:pointer;font-size:12px;color:#5a9cf8;display:inline-block;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap',
        title: t('files.tag.editHint'),
      }, r.tags ? ('🏷 ' + r.tags.split('|').slice(0, 2).join('、')
          + (r.tags.split('|').length > 2 ? '…' : '')) : t('files.tag.add')),
      default: () => h('div', { style: 'width:230px' }, [
        h(NSelect, {
          multiple: true, tag: true, filterable: true,
          value: tagSel.value[r.path] || [], options: tagOptions.value,
          placeholder: t('files.tag.addHint'),
          onCreate: createTag,
          onUpdateValue: (v) => { tagSel.value[r.path] = v },
        }),
        h(NButton, {
          size: 'small', type: 'primary', style: 'margin-top:10px;width:100%',
          onClick: () => saveTags(r),
        }, { default: () => t('files.tag.save') }),
      ]),
    }) },
  { title: t('files.col.path'), key: 'path', ellipsis: { tooltip: true }, render: (r) => h('span', { class: 'mono' }, r.path) },
])

const batchColumns = computed(() => [{ type: 'selection' }, ...columns.value])

function fmtSize(n) {
  if (n == null) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return n.toFixed(1) + ' ' + units[i]
}

refresh()
</script>

<template>
  <div class="fb-page fb-files-page">
    <div class="fb-files-shell">
      <!-- 左侧独立目录树侧栏（默认展开，工具栏可一键收起） -->
      <aside v-if="dirExpanded" class="fb-files-sidebar">
        <div class="fb-files-sidebar-hd">
          <span class="fb-files-sidebar-title">{{ t('files.stat.tree') }}</span>
          <n-space :size="4" align="center">
            <n-button v-if="currentDir" size="tiny" quaternary @click="pickDir(null)">
              {{ t('files.stat.clearDir') }}
            </n-button>
            <n-button size="tiny" quaternary @click="toggleDirTree" :title="t('files.stat.treeExpand')">×</n-button>
          </n-space>
        </div>
        <n-input v-model:value="dirTreePattern" size="tiny" clearable
          :placeholder="t('files.stat.treeFilter')" style="margin-bottom:8px;flex-shrink:0" />
        <div class="fb-files-sidebar-body">
          <n-tree v-if="dirTreeShown.length" :data="dirTreeShown" block-line
            selectable
            :default-expanded-keys="defaultExpandedDirs"
            :selected-keys="currentDir ? [currentDir] : []"
            @update:selected-keys="(k) => k.length && pickDir(k[0])" />
          <n-empty v-else size="small" :description="t('files.stat.tree')" style="padding:28px 0" />
        </div>
      </aside>

      <!-- 右侧主区：顶部搜索筛选固定，下方单一滚动区彻底消除双滚动条与表头重影 -->
      <div class="fb-files-main">
        <div class="fb-files-top">
          <!-- 搜索栏 -->
          <div class="fb-toolbar">
            <div class="fb-toolbar-search">
              <n-auto-complete ref="searchInput" v-model:value="query" :options="historyOptions" size="large"
                clearable round
                :placeholder="t('files.ph.search')"
                @select="pickHistory" @update:value="onQueryInput"
                @keydown.enter="onSearchEnter">
                <template #prefix>
                  <n-icon :component="SearchOutline" size="15" style="opacity:.45" />
                </template>
              </n-auto-complete>
            </div>
            <div class="fb-toolbar-controls">
              <n-button size="small" :type="dirExpanded ? 'primary' : 'default'"
                :secondary="dirExpanded" :quaternary="!dirExpanded" @click="toggleDirTree">
                {{ t('files.stat.tree') }}
              </n-button>
              <n-select v-model:value="sortBy" :options="sortOptions" size="small" style="width:112px"
                @update:value="() => { page = 1; refresh() }" />
              <n-select v-model:value="sortOrder" :options="orderOptions" size="small" style="width:88px"
                @update:value="() => { page = 1; refresh() }" />
              <n-select v-model:value="tagFilter" :options="tagOptions" multiple size="small"
                style="width:146px" :placeholder="t('files.ph.tagFilter')" clearable
                @update:value="() => { page = 1; refresh() }" />
              <n-popover trigger="click" placement="bottom" :width="300" v-model:show="showTagMgr">
                <template #trigger>
                  <n-button size="small" secondary>🏷</n-button>
                </template>
                <div v-if="tagList.length" style="max-height:300px;overflow:auto">
                  <div v-for="tg in tagList" :key="tg.id"
                    style="display:flex;align-items:center;gap:8px;padding:6px 4px;border-bottom:1px dashed rgba(127,127,127,.2)">
                    <span style="flex:1;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
                      {{ tg.name }}<n-text depth="3" style="font-size:11px">（{{ tg.c }}）</n-text>
                    </span>
                    <n-button size="tiny" quaternary @click="renameTag(tg)">{{ t('files.tag.rename') }}</n-button>
                    <n-button size="tiny" quaternary type="error" @click="deleteTag(tg)">{{ t('files.tag.del') }}</n-button>
                  </div>
                </div>
                <n-empty v-else size="small" :description="t('files.tag.empty')" style="padding:14px 0" />
              </n-popover>
              <n-popover trigger="click" placement="bottom-end" :width="460">
                <template #trigger>
                  <n-button size="small" secondary>
                    {{ t('files.fav.title') }}{{ favList.length ? ' ' + favList.length : '' }}
                  </n-button>
                </template>
                <div v-if="favList.length" style="max-height:320px;overflow:auto">
                  <div v-for="f in favList" :key="f.path"
                    style="display:flex;align-items:center;gap:8px;padding:6px 4px;border-bottom:1px dashed rgba(127,127,127,.2)">
                    <div style="flex:1;min-width:0">
                      <div class="mono" style="cursor:pointer;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
                        :title="f.path" @click="openFav(f.path)">{{ f.path }}</div>
                      <div v-if="f.note" style="font-size:11.5px;opacity:.72;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
                        :title="f.note">{{ f.note }}</div>
                    </div>
                    <n-button size="tiny" quaternary @click="editFavNote(f)">{{ t('files.fav.note') }}</n-button>
                    <n-button size="tiny" quaternary @click="removeFav(f.path)">{{ t('files.fav.remove') }}</n-button>
                  </div>
                </div>
                <n-empty v-else size="small" :description="t('files.fav.empty')" style="padding:18px 0" />
              </n-popover>
              <n-button size="small" secondary :loading="exporting" @click="exportCsv">
                {{ t('files.toolbar.exportCsv') }}
              </n-button>
              <n-radio-group :value="viewMode" size="small" @update:value="setViewMode">
                <n-radio-button value="list">{{ t('files.toolbar.list') }}</n-radio-button>
                <n-radio-button value="grid">{{ t('files.toolbar.grid') }}</n-radio-button>
                <n-radio-button value="timeline">{{ t('files.toolbar.timeline') }}</n-radio-button>
              </n-radio-group>
            </div>
          </div>

          <!-- 扫描进度 -->
          <div v-if="scanning" class="fb-scanbar">
            <div class="fb-scanbar-row">
              <span class="fb-scanbar-dot"></span>
              <span class="fb-scanbar-stage">{{ scanStageText }}</span>
              <span class="fb-scanbar-detail mono">{{ scanning.detail }}</span>
              <span class="fb-scanbar-num mono">{{ scanning.i }}/{{ scanning.n }} · {{ scanPct }}%</span>
            </div>
            <n-progress type="line" :percentage="scanPct" :show-indicator="false"
              :height="5" :border-radius="3" processing />
          </div>

          <!-- 保存的智能筛选 -->
          <div class="fb-saved" v-if="savedSearches.length || (query || '').trim()">
            <n-tag v-for="s in savedSearches" :key="s.name" size="small" round closable
              :bordered="false" :title="s.query" @click="applySaved(s)" @close="removeSaved(s)">
              {{ s.name }}
            </n-tag>
            <n-popover trigger="click" :width="300" v-model:show="showSaveSearch">
              <template #trigger>
                <n-tag size="small" round :bordered="false" style="cursor:pointer">{{ t('files.toolbar.saveFilter') }}</n-tag>
              </template>
              <n-space vertical size="small">
                <n-input v-model:value="saveSearchName" size="small" :placeholder="t('files.ph.saveName')"
                  @keyup.enter="saveCurrentSearch" />
                <n-button size="tiny" type="primary" block @click="saveCurrentSearch">
                  {{ t('files.toolbar.saveSearch') }}
                </n-button>
              </n-space>
            </n-popover>
          </div>

          <!-- 类别筛选 -->
          <n-space class="fb-chips">
            <n-tag v-for="c in CATEGORIES" :key="c" size="medium" round
              :type="category === c ? 'primary' : 'default'" style="cursor:pointer"
              @click="pickCategory(c)">{{ catLabel(c) }}</n-tag>
            <n-tag size="medium" round :type="!category && !currentDir ? 'primary' : 'default'"
              style="cursor:pointer" @click="pickCategory(null); pickDir(null)">{{ t('files.stat.all') }}</n-tag>
            <n-text depth="3" style="align-self:center">
              {{ t('files.stat.count', { n: total + (totalCapped ? '+' : '') }) }}{{ category ? ' · ' + catLabel(category) : '' }}{{ currentDir ? ' · ' + currentDir : '' }}
              <template v-if="lastEvent">{{ t('files.stat.recent') }}{{ lastEvent.kind === 'added' ? t('files.stat.added') : t('files.stat.removed') }} {{ lastEvent.path.split(/[\\/]/).pop() }}</template>
            </n-text>
          </n-space>

          <!-- 批量操作栏（列表/网格多选后出现） -->
          <n-space v-if="checkedRows.length" align="center" class="fb-batchbar">
            <n-text>{{ t('files.batch.selected') }} <b>{{ checkedRows.length }}</b> {{ t('files.batch.unit') }}</n-text>
            <n-button size="small" type="primary" ghost :loading="transferring" @click="transferFiles('move')">{{ t('files.batch.moveTo') }}</n-button>
            <n-button size="small" type="primary" ghost :loading="transferring" @click="transferFiles('copy')">{{ t('files.batch.copyTo') }}</n-button>
            <n-button size="small" type="primary" ghost @click="openRename">{{ t('files.batch.rename') }}</n-button>
            <n-button size="small" type="error" ghost @click="trashSelected">{{ t('files.batch.trash') }}</n-button>
            <n-button size="small" @click="copyPaths">{{ t('files.batch.copyPath') }}</n-button>
            <n-button size="small" quaternary @click="checkedRows = []">{{ t('files.batch.clear') }}</n-button>
            <n-text depth="3" style="font-size:11.5px">{{ t('files.batch.hint') }}</n-text>
          </n-space>
        </div>

        <!-- 单一主滚动区：列表 / 网格 / 时间线 / 分页 / 内容检索结果 -->
        <div class="fb-files-body">
          <!-- 时间线：按修改时间区间筛选，结果按天分组 -->
          <div v-if="viewMode === 'timeline'">
            <n-space align="center" size="small" style="margin-bottom:10px">
              <n-tag v-for="c in timeChips" :key="c.key" size="small" round
                :type="timeRange === c.key ? 'primary' : 'default'" style="cursor:pointer"
                @click="pickTimeRange(c.key)">{{ c.label }}</n-tag>
              <n-date-picker v-if="timeRange === 'custom'" :value="customRange" type="daterange"
                size="small" :clearable="false" style="width:262px" @update:value="onCustomRange" />
              <n-text depth="3" style="font-size:11.5px">{{ t('files.timeline.byMtime') }}</n-text>
            </n-space>
            <n-spin :show="loading">
              <div class="fb-timeline" style="min-height:180px">
                <div v-for="g in groupedByDay" :key="g.key" class="fb-tlday">
                  <div class="fb-tlday-head">
                    <span class="fb-tldot"></span>
                    <b>{{ g.label }}</b>
                    <n-text depth="3" style="font-size:12px">{{ g.items.length }} {{ t('files.batch.unit') }}</n-text>
                  </div>
                  <div v-for="r in g.items" :key="r.path" class="fb-tlrow"
                    :class="{ sel: isChecked(r.path) }" :title="r.path"
                    @click="(e) => { if (e.detail === 1) isImg(r) ? openPreview(r) : previewFile(r) }"
                    @dblclick="openItem(r)">
                    <div class="fb-grid-check" :class="{ on: isChecked(r.path) }" :title="t('files.grid.select')"
                      @click.stop="toggleCheck(r.path)">{{ isChecked(r.path) ? '✓' : '' }}</div>
                    <span class="fb-tltime mono">{{ fmtClock(r.photo_time || r.mtime) }}</span>
                    <img v-if="canThumb(r)" :src="thumbUrl(r)" class="fb-tlthumb" loading="lazy" alt=""
                      @error="markThumbBroken(r.path)" />
                    <span v-else class="fb-ext-badge fb-tlbadge"
                      :style="{ '--h': String(_HUES[r.category] || 220) }">
                      {{ (r.ext || 'file').slice(0, 3).toUpperCase() }}
                    </span>
                    <span class="fb-tlname">{{ r.name }}</span>
                    <span class="mono fb-tlsize">{{ fmtSize(r.size) }}</span>
                  </div>
                </div>
                <n-empty v-if="!items.length" :description="t('files.timeline.empty')" style="padding:40px 0" />
              </div>
            </n-spin>
          </div>

          <!-- 网格视图 -->
          <n-spin v-else-if="viewMode === 'grid'" :show="loading">
            <div class="thumb-grid" style="min-height:220px">
            <div v-for="r in items" :key="r.path" class="thumb-card" :class="{ sel: isChecked(r.path) }"
              :title="r.path"
              @click="(e) => { if (e.detail === 1) isImg(r) ? openPreview(r) : previewFile(r) }"
              @dblclick="openItem(r)">
                    <div class="fb-grid-check" :class="{ on: isChecked(r.path) }" :title="t('files.grid.select')"
                      @click.stop="toggleCheck(r.path)">{{ isChecked(r.path) ? '✓' : '' }}</div>
              <img v-if="canThumb(r)" :src="thumbUrl(r)" loading="lazy" alt="" @error="markThumbBroken(r.path)" />
              <div v-else class="fb-ext-badge fb-grid-badge"
                :style="{ '--h': String(_HUES[r.category] || 220) }">
                {{ (r.ext || 'file').slice(0, 4).toUpperCase() }}
              </div>
              <div class="thumb-name" style="display:flex;justify-content:space-between;gap:6px">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ r.name }}</span>
                <span class="mono" style="opacity:.55;flex-shrink:0">{{ fmtSize(r.size) }}</span>
              </div>
            </div>
            <n-empty v-if="!items.length" :description="t('files.grid.empty')" style="grid-column:1/-1;padding:40px 0" />
            </div>
          </n-spin>

          <!-- 统一列表（去掉固定 max-height 防止嵌套双滚动条与表头重影） -->
          <n-data-table v-else :columns="batchColumns" :data="items" :loading="loading"
            size="small" :row-key="(r) => r.path" :row-props="rowProps"
            v-model:checked-row-keys="checkedRows" />

          <!-- 搜索 0 结果智能引导条 -->
          <n-alert v-if="query && !loading && !items.length" type="info" :bordered="false" style="margin-top:12px"
            :title="t('files.zeroGuide.title', { q: query })">
            <n-space vertical size="small">
              <n-text depth="2" style="font-size:12.5px">{{ t('files.zeroGuide.hint') }}</n-text>
              <n-space size="small">
                <n-button size="small" type="primary" secondary @click="searchContent">
                  {{ t('files.zeroGuide.searchContent') }}
                </n-button>
                <n-button size="small" secondary @click="goToView('knowledge')">
                  {{ t('files.zeroGuide.askKb') }}
                </n-button>
                <n-button size="small" quaternary @click="clearSearchAndFilters">
                  {{ t('files.zeroGuide.resetFilters') }}
                </n-button>
              </n-space>
            </n-space>
          </n-alert>

          <n-space v-if="total > pageSize" justify="center" style="margin-top:12px">
            <n-pagination v-model:page="page" :page-count="Math.ceil(total / pageSize)"
              @update:page="refresh" />
          </n-space>

          <!-- 内容搜索结果（文档 + 图片语义，融合展示） -->
          <n-card v-if="contentResults && (contentResults.results.length || contentResults.images.length)"
            size="small" :title="t('files.content.title')" style="margin-top:12px">
            <template #header-extra>
              <n-tag size="small" :type="['hybrid', 'vector'].includes(contentResults.mode) ? 'success' : (contentResults.mode === 'fts' ? 'info' : 'warning')">
                {{ contentResults.mode === 'hybrid' ? t('files.content.hybrid')
                  : contentResults.mode === 'vector' ? t('files.content.semantic') : t('files.content.keyword') }}
              </n-tag>
            </template>
            <div v-if="contentResults.images.length" class="content-imgs">
              <div v-for="(img, i) in contentResults.images" :key="i" class="thumb-card"
                style="width:150px" @click="openPreviewByPath(img.file_path)" :title="img.descr || img.text">
                <img v-if="!brokenThumbs.has(img.file_path)" :src="contentThumb(img)" loading="lazy" alt=""
                  @error="markThumbBroken(img.file_path)" />
                <div v-else class="fb-ext-badge fb-grid-badge" style="--h:152">IMG</div>
                <div class="thumb-name">{{ (img.file_path.split(/[\\/]/).pop()) }}</div>
              </div>
            </div>
            <div style="max-height:300px;overflow:auto">
              <div v-for="(r, i) in contentResults.results" :key="i"
                style="padding:6px 0;border-bottom:1px dashed var(--fb-border, rgba(127,127,127,.22))">
                <n-text class="mono" style="cursor:pointer;color:var(--fb-accent, #5a9cf8)" @click="openContentFile(r.file_path, r.text)">
                  📄 {{ r.file_path }}
                </n-text>
                <div style="color:var(--fb-text-dim, rgba(127,127,127,.78));font-size:12px;margin-top:2px">{{ (r.text || '').slice(0, 160) }}…</div>
              </div>
            </div>
          </n-card>
          <n-card v-else-if="contentResults && contentLoading === false && query" size="small" style="margin-top:12px">
            <n-empty :description="contentResults.fulltext_reason || t('files.content.empty')" />
          </n-card>
        </div>
      </div>
    </div>

    <!-- 键盘速查 -->
    <n-modal v-model:show="showKeys" preset="card" :title="t('files.keys.title')" style="width:440px"
      :mask-closable="true" :close-on-esc="true">
        <div class="fb-keys">
        <div class="fb-key-row"><span class="mono">Ctrl+K</span><span>{{ t('files.keys.global') }}</span></div>
        <div class="fb-key-row"><span class="mono">Ctrl+F</span><span>{{ t('files.keys.focus') }}</span></div>
        <div class="fb-key-row"><span class="mono">Enter</span><span>{{ t('files.keys.openFirst') }}</span></div>
        <div class="fb-key-row"><span class="mono">Shift+Enter</span><span>{{ t('files.keys.content') }}</span></div>
        <div class="fb-key-row"><span class="mono">Ctrl+A</span><span>{{ t('files.keys.selectAll') }}</span></div>
        <div class="fb-key-row"><span class="mono">Space</span><span>{{ t('files.keys.preview') }}</span></div>
        <div class="fb-key-row"><span class="mono">Enter</span><span>{{ t('files.keys.open') }}</span></div>
        <div class="fb-key-row"><span class="mono">F2</span><span>{{ t('files.keys.rename') }}</span></div>
        <div class="fb-key-row"><span class="mono">Delete</span><span>{{ t('files.keys.trash') }}</span></div>
        <div class="fb-key-row"><span class="mono">Ctrl+C</span><span>{{ t('files.keys.copyPath') }}</span></div>
        <div class="fb-key-row"><span class="mono">← →</span><span>{{ t('files.keys.arrows') }}</span></div>
        <div class="fb-key-row"><span class="mono">Esc</span><span>{{ t('files.keys.esc') }}</span></div>
      </div>
    </n-modal>

    <!-- 工具结果弹窗（OCR 取字 / 哈希校验） -->
    <n-modal :show="!!toolModal" preset="card" :title="toolModal?.title" style="width:560px"
      :mask-closable="true" :close-on-esc="true"
      @update:show="(v) => { if (!v) toolModal = null }">
      <n-spin :show="!!toolModal?.loading">
        <pre class="mono" style="white-space:pre-wrap;word-break:break-all;min-height:80px;max-height:50vh;overflow:auto;margin:0">{{ toolModal?.text || t('common.processing') }}</pre>
      </n-spin>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" type="primary" :disabled="toolModal?.loading || !toolModal?.text" @click="copyToolText">{{ t('files.preview.copy') }}</n-button>
          <n-button size="small" @click="toolModal = null">{{ t('files.tool.close') }}</n-button>
        </n-space>
      </template>
    </n-modal>

    <!-- 右键菜单 -->
    <n-dropdown trigger="manual" :show="menuShow" :x="menuX" :y="menuY" placement="bottom-start"
      :options="menuOptions" @select="onMenuSelect" @clickoutside="menuShow = false" />

    <!-- 大图预览灯箱：点空白处/ESC 关闭，右上角关闭钮，底部悬浮操作条 -->
    <teleport to="body">
      <transition name="fade">
        <div v-if="preview" class="lightbox" @click.self="preview = null" :title="t('files.lightbox.closeHint')">
          <img :src="preview.url" class="lightbox-img" alt="" />
          <button class="lightbox-close" @click="preview = null" :title="t('files.lightbox.closeEsc')">✕</button>
          <div class="lightbox-bar">
            <button class="lightbox-btn" @click.stop="stepPreview(-1)">{{ t('files.lightbox.prev') }}</button>
            <span class="lightbox-name" :title="preview.path">
              {{ preview.path.split(/[\\/]/).pop() }}
              <span v-if="imgItems.length" class="lightbox-count">
                {{ (preview.index ?? 0) + 1 }} / {{ imgItems.length }}
              </span>
            </span>
            <button class="lightbox-btn" @click.stop="stepPreview(1)">{{ t('files.lightbox.next') }}</button>
            <button class="lightbox-btn" @click="api('open_path', preview.path)">
              {{ t('files.lightbox.open') }}
            </button>
            <button class="lightbox-btn primary" @click="preview = null">{{ t('files.lightbox.close') }}</button>
          </div>
        </div>
      </transition>
    </teleport>

    <!-- 批量重命名 -->
    <n-modal v-model:show="renameModal" preset="card" :title="t('files.rename.title')"
      style="width:720px" :mask-closable="true" :close-on-esc="true">
      <n-space vertical>
        <n-radio-group :value="renameMode" @update:value="(v) => { renameMode = v; genRenameRows() }">
          <n-radio-button value="seq">{{ t('files.rename.seq') }}</n-radio-button>
          <n-radio-button value="tpl">{{ t('files.rename.tpl') }}</n-radio-button>
          <n-radio-button value="replace">{{ t('files.rename.replace') }}</n-radio-button>
          <n-radio-button value="ai">{{ t('files.rename.ai') }}</n-radio-button>
          <n-radio-button v-if="renameMode === 'single'" value="single">{{ t('files.rename.single') }}</n-radio-button>
        </n-radio-group>

        <n-space v-if="renameMode === 'seq'" align="center">
          <n-input v-model:value="renamePrefix" :placeholder="t('files.ph.renamePrefix')" style="width:200px" />
          <n-input-number v-model:value="renameStart" :min="0" :max="99999" style="width:110px" />
          <n-button size="small" @click="genRenameRows">{{ t('files.rename.gen') }}</n-button>
        </n-space>

        <div v-else-if="renameMode === 'tpl'">
          <n-space align="center">
            <n-input v-model:value="renameTpl" :placeholder="t('files.rename.tplPh')" style="width:290px" class="mono"
              @keyup.enter="genRenameRows" />
            <n-input-number v-model:value="renameStart" :min="0" :max="99999" style="width:105px" />
            <n-button size="small" @click="genRenameRows">{{ t('files.rename.gen') }}</n-button>
          </n-space>
          <n-text depth="3" style="font-size:11.5px;display:block;margin-top:4px">{{ t('files.rename.tplHint') }}</n-text>
        </div>

        <n-space v-else-if="renameMode === 'replace'" align="center">
          <n-input v-model:value="renameFind" :placeholder="t('files.ph.find')" style="width:200px" />
          <n-input v-model:value="renameReplace" :placeholder="t('files.ph.replace')" style="width:200px" />
          <n-button size="small" @click="genRenameRows">{{ t('files.rename.gen') }}</n-button>
        </n-space>

        <n-space v-else-if="renameMode === 'ai'" align="center">
          <n-text depth="3">{{ t('files.rename.aiHint') }}</n-text>
          <n-button size="small" type="primary" ghost :loading="renameLoading" @click="aiSuggest">
            {{ t('files.rename.aiRun') }}
          </n-button>
        </n-space>
        <n-text v-else-if="renameMode === 'single'" depth="3" style="font-size:12px">
          {{ t('files.rename.tip') }}
        </n-text>

        <n-data-table v-if="renameRows.length" :columns="[
          { title: t('files.rename.colSrc'), key: 'src', ellipsis: { tooltip: true },
            render: (r) => h('span', { class: 'mono' }, baseName(r.src)) },
          { title: t('files.rename.colNew'), key: 'new_name', render: (r) => h('input', {
              class: 'fb-rename-input', value: r.new_name,
              onInput: (e) => { r.new_name = e.target.value },
            }) },
        ]" :data="renameRows" :max-height="380" size="small" :row-key="(r) => r.src" />

        <n-alert v-if="renameWarn.illegal > 0" type="error" :bordered="false" style="font-size:12px">
          {{ t('files.rename.warnIllegal', { n: renameWarn.illegal }) }}
        </n-alert>
        <n-alert v-else-if="renameWarn.dup > 0" type="warning" :bordered="false" style="font-size:12px">
          {{ t('files.rename.warnDup', { n: renameWarn.dup }) }}
        </n-alert>

        <n-space justify="end">
          <n-button @click="renameModal = false">{{ t('files.rename.cancel') }}</n-button>
          <n-button type="primary" :disabled="!renameRows.length || renameWarn.illegal > 0" @click="doRename">
            {{ t('files.rename.run', { n: renameRows.length }) }}
          </n-button>
        </n-space>
      </n-space>
    </n-modal>

    <!-- 文件预览（文本/Markdown/PDF） -->
    <n-modal :show="!!filePreview" @update:show="(v) => { if (!v) { filePreview = null; summaryText = null } }"
      preset="card" style="width:860px" :title="filePreview?.name || t('files.preview.title')"
      :mask-closable="true" :close-on-esc="true">
      <n-spin :show="previewLoading">
        <n-alert v-if="summaryText" :type="summaryText.ok ? 'success' : 'error'"
          style="margin-bottom:12px">
          <template #header>
            <n-space align="center" :wrap="false">
              <span>{{ summaryText.ok ? t('files.preview.aiSummary') : t('files.preview.summaryFail') }}</span>
              <n-button v-if="summaryText.ok" size="tiny" quaternary @click="copySummary">{{ t('files.preview.copy') }}</n-button>
            </n-space>
          </template>
          <span style="white-space:pre-wrap">{{ summaryText.ok ? summaryText.summary : summaryText.error }}</span>
        </n-alert>
        <div v-if="filePreview?.type === 'markdown'" class="md-body"
          v-html="renderMd(filePreview.content)" @click="onMdClick"></div>
        <div v-else-if="filePreview?.type === 'html'" class="fb-office"
          v-html="filePreview.content"></div>
        <pre v-else-if="filePreview?.type === 'text'" class="mono"
          style="white-space:pre-wrap;word-break:break-word;font-size:12.5px;line-height:1.6"><template v-if="previewHits"><span v-for="(s, i) in previewHits" :key="i" :class="{ 'fb-hit': s.hit }">{{ s.t }}</span></template><template v-else>{{ filePreview.content }}</template></pre>
        <iframe v-else-if="filePreview?.type === 'pdf'" :src="filePreview.url"
          style="width:100%;height:min(64vh, calc(84vh - 150px));border:0;border-radius:6px"></iframe>
        <video v-else-if="filePreview?.type === 'video'" :src="filePreview.url"
          controls autoplay style="width:100%;max-height:68vh;border-radius:8px;background:#000"></video>
        <audio v-else-if="filePreview?.type === 'audio'" :src="filePreview.url"
          controls autoplay style="width:100%;margin:24px 0"></audio>
        <div v-else-if="filePreview?.type === 'image'" class="fb-modal-image">
          <img :src="filePreview.url" :alt="filePreview.name" />
        </div>
        <n-empty v-else-if="filePreview?.type === 'unknown'"
          :description="isLegacyDoc(filePreview?.name) ? t('files.preview.docUnsupported') : t('files.preview.unsupported')" />
      </n-spin>
      <template #footer>
        <n-space>
          <n-button v-if="canSummarize" size="small" type="primary" ghost :loading="summarizing"
            @click="summarizeFile">{{ t('files.preview.aiSummarize') }}</n-button>
          <n-button size="small" @click="api('open_path', filePreview?.path)">{{ t('files.preview.openSystem') }}</n-button>
          <n-button size="small" @click="api('open_location', filePreview?.path)">{{ t('files.preview.openLocation') }}</n-button>
          <n-button size="small" @click="filePreview = null; summaryText = null">{{ t('files.preview.close') }}</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.fb-hit { background: #ffe08a; color: #1a1a1a; border-radius: 2px; padding: 0 1px; }
.md-body { line-height: 1.7; }
.md-body :deep(h1) { font-size: 1.5em; margin: 0.6em 0 0.3em; }
.md-body :deep(h2) { font-size: 1.3em; margin: 0.6em 0 0.3em; }
.md-body :deep(h3) { font-size: 1.15em; margin: 0.5em 0 0.3em; }
.md-body :deep(code) { background: rgba(127,127,127,.15); border-radius: 3px; padding: 1px 5px; }
.md-body :deep(.md-code) { background: rgba(127,127,127,.12); border-radius: 6px; padding: 10px 12px; overflow: auto; }
.md-body :deep(a) { color: #5a9cf8; }
.content-imgs {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.lightbox-count {
  opacity: .6;
  font-size: 12px;
  margin-left: 8px;
}
.fb-office { font-size: 13px; line-height: 1.7; padding: 4px 2px; overflow-x: auto; }
.fb-office :deep(table) { border-collapse: collapse; width: 100%; margin: 8px 0 14px; font-size: 12.5px; }
.fb-office :deep(td), .fb-office :deep(th) { border: 1px solid rgba(127,127,127,.35); padding: 4px 8px; text-align: left; }
.fb-office :deep(th) { background: rgba(127,127,127,.12); font-weight: 600; }
.fb-office :deep(h1) { font-size: 1.35em; margin: .5em 0 .25em; }
.fb-office :deep(h2) { font-size: 1.2em; margin: .5em 0 .25em; }
.fb-office :deep(h3) { font-size: 1.05em; margin: .6em 0 .2em; }
.fb-office :deep(h4) { font-size: 1em; margin: .6em 0 .2em; color: #5a9cf8; }
.fb-office :deep(p) { margin: 4px 0; }
.fb-office :deep(.fb-office-empty) { color: #999; }
.blink { animation: blink 1s step-start infinite; }
@keyframes blink { 50% { opacity: 0; } }
</style>

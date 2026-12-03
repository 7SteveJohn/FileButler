<script setup>
import { ref, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import {
  NButton, NSpace, NInput, NTag, NEmpty, NSpin, NSelect, NCheckbox,
  NModal, NText, NTooltip, NDrawer, NDrawerContent, NPopover,
  NCollapse, NCollapseItem, useMessage,
} from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api, on } from '../../lib/bridge'
import { renderMd as renderMdCore, onMdClick as handleMdClick } from '../../lib/markdown'

const props = defineProps({
  folders: { type: Array, default: () => [] },
  collections: { type: Array, default: () => [] },
  tags: { type: Array, default: () => [] },
  initialDocPath: { type: String, default: '' },
})

const emit = defineEmits(['refresh', 'open-sources', 'open-starmap', 'add-fact-for'])

const message = useMessage()
const { t } = useI18n()

// ---------- 左栏：极简资料栏（可一键折叠） ----------
const sidebarOpen = ref(true)
const activeCollectionId = ref(null)
const activeTagIds = ref([])
const showTagFilter = ref(false)
const treeFilter = ref('')
const treeLoading = ref(false)
const treeFolders = ref([])
const checkedPaths = ref([])

// 弹窗：新建专题 / 新建笔记
const showColModal = ref(false)
const newColName = ref('')
const newColDesc = ref('')
const creatingCol = ref(false)

// 管理专题文档弹窗（直接挑选资料库里的文件加入当前专题，解决新建专题为 0 无从加文件的死胡同）
const showColFilesModal = ref(false)
const colFilesFilter = ref('')
const colFilesLoading = ref(false)
const allIndexedFiles = ref([])
const colSelectedPaths = ref([])
const savingColFiles = ref(false)

const showNoteModal = ref(false)
const newNoteFolderId = ref(null)
const newNoteName = ref('')
const newNoteContent = ref('')
const savingNewNote = ref(false)

const collectionOptions = computed(() =>
  (props.collections || []).map((c) => ({ label: `${c.name} (${c.n_files || 0})`, value: c.id }))
)
const tagOptions = computed(() =>
  (props.tags || []).map((tg) => ({ label: `${tg.name} (${tg.c || 0})`, value: tg.id }))
)
const folderOptions = computed(() =>
  (props.folders || []).map((f) => ({ label: f.path, value: f.id }))
)

const activeCollectionObj = computed(() =>
  (props.collections || []).find((c) => c.id === activeCollectionId.value) || null
)

const totalIndexedDocs = computed(() =>
  (props.folders || []).reduce((acc, f) => acc + Math.max(0, (f.n_files || 0) - (f.n_failed || 0)), 0)
)

const filteredAllFiles = computed(() => {
  const q = colFilesFilter.value.trim().toLowerCase()
  return (allIndexedFiles.value || []).filter((it) => {
    if (!q) return true
    return (it.name || '').toLowerCase().includes(q)
      || (it.rel || '').toLowerCase().includes(q)
      || (it.folderName || '').toLowerCase().includes(q)
  })
})

const groupedPickerFolders = computed(() => {
  const map = new Map()
  for (const fi of filteredAllFiles.value) {
    const k = fi.folderName || ''
    if (!map.has(k)) map.set(k, [])
    map.get(k).push(fi)
  }
  return [...map.entries()].map(([name, items]) => {
    const selCount = items.filter((x) => colSelectedPaths.value.includes(x.path)).length
    return {
      name,
      items,
      allChecked: items.length > 0 && selCount === items.length,
      indeterminate: selCount > 0 && selCount < items.length,
    }
  })
})

function selectAllFilteredCol() {
  const s = new Set(colSelectedPaths.value)
  for (const fi of filteredAllFiles.value) s.add(fi.path)
  colSelectedPaths.value = [...s]
}

function clearAllColSelection() {
  colSelectedPaths.value = []
}

function toggleFolderColPick(items, checked) {
  const s = new Set(colSelectedPaths.value)
  for (const fi of items) {
    if (checked) s.add(fi.path)
    else s.delete(fi.path)
  }
  colSelectedPaths.value = [...s]
}

async function openColFilesPicker() {
  if (!activeCollectionId.value) return
  showColFilesModal.value = true
  colFilesFilter.value = ''
  colFilesLoading.value = true
  try {
    const [allRes, curRes] = await Promise.all([
      api('kb_tree', null, null, null),
      api('kb_tree', null, activeCollectionId.value, null),
    ])
    const allList = []
    for (const fld of allRes?.folders || []) {
      for (const fi of fld.files || []) allList.push({ ...fi, folderName: fld.name })
    }
    const curSet = []
    for (const fld of curRes?.folders || []) {
      for (const fi of fld.files || []) curSet.push(fi.path)
    }
    allIndexedFiles.value = allList
    colSelectedPaths.value = curSet
  } catch (e) { message.error(String(e)) }
  colFilesLoading.value = false
}

function toggleColPick(path, checked) {
  const s = new Set(colSelectedPaths.value)
  if (checked) s.add(path)
  else s.delete(path)
  colSelectedPaths.value = [...s]
}

async function saveColFilesPicker() {
  if (!activeCollectionId.value) return
  savingColFiles.value = true
  try {
    const r = await api('kb_set_collection_files', activeCollectionId.value, [...colSelectedPaths.value], 'replace')
    if (r?.ok) {
      message.success(t('kb.colFilesSaved', { n: colSelectedPaths.value.length }))
      showColFilesModal.value = false
      emit('refresh')
      await loadTree()
    } else message.warning(r?.error || 'Error')
  } catch (e) { message.error(String(e)) }
  savingColFiles.value = false
}

async function indexAllFoldersNow() {
  if (!props.folders?.length) { emit('open-sources'); return }
  for (const f of props.folders) {
    await api('kb_index', f.id)
  }
  message.info(t('kb.indexingStarted'))
}

async function loadTree() {
  treeLoading.value = true
  try {
    const res = await api(
      'kb_tree',
      null,
      activeCollectionId.value || null,
      activeTagIds.value.length ? [...activeTagIds.value] : null,
    )
    treeFolders.value = res.folders || []
  } catch (e) {
    message.error(String(e))
  }
  treeLoading.value = false
}

const filteredTree = computed(() => {
  const q = treeFilter.value.trim().toLowerCase()
  return (treeFolders.value || []).map((f) => {
    const files = (f.files || []).filter((it) => {
      if (!q) return true
      return (it.name || '').toLowerCase().includes(q) || (it.rel || '').toLowerCase().includes(q)
    })
    return { ...f, files }
  })
})

function isChecked(p) { return checkedPaths.value.includes(p) }
function toggleCheck(p, checked) {
  const s = new Set(checkedPaths.value)
  if (checked) s.add(p)
  else s.delete(p)
  checkedPaths.value = [...s]
}
function clearChecked() { checkedPaths.value = [] }

async function createCollection() {
  const name = newColName.value.trim()
  if (!name) return
  creatingCol.value = true
  try {
    const r = await api('kb_create_collection', name, newColDesc.value.trim(), '#0a7d54', [...checkedPaths.value])
    if (r?.ok === false) {
      message.warning(r.error || 'Error')
    } else {
      message.success(t('kb.colCreated'))
      showColModal.value = false
      newColName.value = ''
      newColDesc.value = ''
      if (r?.collection?.id) activeCollectionId.value = r.collection.id
      emit('refresh')
      await loadTree()
      if (!checkedPaths.value.length && totalIndexedDocs.value > 0) {
        await openColFilesPicker()
      }
    }
  } catch (e) { message.error(String(e)) }
  creatingCol.value = false
}

async function deleteActiveCollection() {
  if (!activeCollectionId.value) return
  await api('kb_delete_collection', activeCollectionId.value)
  activeCollectionId.value = null
  message.success(t('kb.colDeleted'))
  emit('refresh')
  await loadTree()
}

async function addCheckedToCollection() {
  if (!activeCollectionId.value || !checkedPaths.value.length) return
  const r = await api('kb_set_collection_files', activeCollectionId.value, [...checkedPaths.value], 'add')
  if (r?.ok) {
    message.success(t('kb.colAdded', { n: checkedPaths.value.length }))
    emit('refresh')
    await loadTree()
  }
}

function openNewNoteModal() {
  if (!props.folders?.length) { emit('open-sources'); return }
  newNoteFolderId.value = props.folders[0].id
  newNoteName.value = ''
  newNoteContent.value = '# 新笔记\n\n'
  showNoteModal.value = true
}

async function createNewNote() {
  const nm = newNoteName.value.trim()
  if (!newNoteFolderId.value || !nm) return
  savingNewNote.value = true
  try {
    const r = await api('kb_save_note', newNoteFolderId.value, nm, newNoteContent.value)
    if (!r?.ok) message.warning(r?.error || 'Error')
    else {
      message.success(t('kb.noteSaved'))
      showNoteModal.value = false
      emit('refresh')
      await loadTree()
      await openDoc(r.path, 0, true)
    }
  } catch (e) { message.error(String(e)) }
  savingNewNote.value = false
}

// ---------- 专注阅读抽屉（点击文档或 [n] 引用时滑出，不常驻挤占主视野） ----------
const readerOpen = ref(false)
const selectedPath = ref('')
const docLoading = ref(false)
const docPreview = ref(null)
const docOutline = ref([])
const docRelated = ref({ outlinks: [], backlinks: [], semantic: [], facts: [] })
const docEditMode = ref(false)
const docEditText = ref('')
const savingEdit = ref(false)
const showOutline = ref(false)
const docScrollEl = ref(null)

// 分块检视弹窗（收在阅读抽屉二级菜单内）
const chunkModal = ref(false)
const chunkLoading = ref(false)
const chunkInfo = ref(null)

const isMdDoc = computed(() => /\.(md|markdown)$/i.test(selectedPath.value || ''))

const outlineWithIdx = computed(() => {
  let mdIdx = 0
  return (docOutline.value || []).map((item) => {
    const isMdHeading = !item.page && !(item.locator || '').startsWith('工作表')
    const idx = isMdHeading ? mdIdx++ : -1
    return { ...item, mdIdx }
  })
})

function renderDocMd(src) {
  return renderMdCore(src || '', { copyLabel: t('kb.copyCode') })
}

async function openDoc(path, page = 0, startEdit = false) {
  if (!path) return
  selectedPath.value = path
  readerOpen.value = true
  docLoading.value = true
  docEditMode.value = false
  showOutline.value = false
  try {
    const [prev, outRes, relRes] = await Promise.all([
      api('preview_file', path),
      api('kb_file_outline', path).catch(() => ({ outline: [] })),
      api('kb_related_docs', path, 8).catch(() => ({ outlinks: [], backlinks: [], semantic: [], facts: [] })),
    ])
    const pv = prev ? { ...prev } : { type: 'unknown', name: path.split(/[\\/]/).pop() }
    if (pv.type === 'pdf' && pv.url && page > 0) pv.url += `#page=${page}`
    docPreview.value = pv
    docOutline.value = outRes?.outline || []
    docRelated.value = {
      outlinks: relRes?.outlinks || [],
      backlinks: relRes?.backlinks || [],
      semantic: relRes?.semantic || [],
      facts: relRes?.facts || [],
    }
    if (startEdit && /\.(md|markdown)$/i.test(path)) {
      docEditText.value = pv.content || ''
      docEditMode.value = true
    }
  } catch (e) { message.error(String(e)) }
  docLoading.value = false
}

function enterEdit() {
  if (!isMdDoc.value || !docPreview.value) return
  docEditText.value = docPreview.value.content || ''
  docEditMode.value = true
}

function cancelEdit() { docEditMode.value = false }

async function saveDocEdit() {
  if (!selectedPath.value) return
  savingEdit.value = true
  try {
    const r = await api('kb_update_note', selectedPath.value, docEditText.value)
    if (!r?.ok) message.warning(r?.error || 'Error')
    else {
      message.success(t('kb.noteSaved'))
      docEditMode.value = false
      await openDoc(selectedPath.value)
      await loadTree()
      emit('refresh')
    }
  } catch (e) { message.error(String(e)) }
  savingEdit.value = false
}

function jumpOutline(item) {
  if (item.page > 0 && docPreview.value?.type === 'pdf' && docPreview.value?.url) {
    const base = docPreview.value.url.split('#')[0]
    docPreview.value = { ...docPreview.value, url: `${base}#page=${item.page}` }
    return
  }
  if (item.mdIdx >= 0 && docScrollEl.value) {
    const el = docScrollEl.value.querySelector(`[data-heading-idx="${item.mdIdx}"]`)
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }
}

async function openChunksModal(path) {
  chunkModal.value = true
  chunkLoading.value = true
  chunkInfo.value = null
  try { chunkInfo.value = await api('kb_file_chunks', path) }
  catch (e) { message.error(String(e)) }
  chunkLoading.value = false
}

async function reindexSingle(path) {
  const r = await api('kb_index_file', path)
  if (r?.ok) {
    message.success(t('kb.stage.done'))
    await loadTree()
    emit('refresh')
    if (selectedPath.value === path) await openDoc(path)
  } else message.warning(r?.error || 'Failed')
}

function resolveWikilink(target) {
  if (!target) return
  const hitOut = (docRelated.value.outlinks || []).find(
    (x) => (x.target || '').toLowerCase() === target.toLowerCase() && x.path
  )
  if (hitOut?.path) { openDoc(hitOut.path); return }
  const tLow = target.toLowerCase()
  for (const f of treeFolders.value) {
    for (const item of f.files || []) {
      const stem = (item.name || '').replace(/\.[^.]+$/, '').toLowerCase()
      if (stem === tLow || (item.name || '').toLowerCase() === tLow) {
        openDoc(item.path)
        return
      }
    }
  }
  message.info(`[[${target}]]`)
}

function onDocMdClick(e) {
  return handleMdClick(e, {
    onOpenUrl: (u) => api('open_url', u),
    onWikilink: resolveWikilink,
    copiedText: t('kb.copied'),
  })
}

// ---------- 右侧主舞台：专注研读对话区 ----------
const question = ref('')
const messages = ref([])
const asking = ref(false)
const stopping = ref(false)
const searchResults = ref(null)
const chatBox = ref(null)
const askInputRef = ref(null)
const sessions = ref([])
const currentSession = ref(null)
const activeSourceHighlight = ref(-1)

const pendingImgB64 = ref('')
const pendingFilePath = ref('')
const pendingFileName = ref('')
const askFocusCtx = ref(null) // { label, text, paths }

function clearAskFocus() {
  askFocusCtx.value = null
}

function baseName(p) {
  return String(p || '').split(/[\\/]/).pop() || String(p || '')
}

const currentScope = computed(() => {
  if (checkedPaths.value.length > 0) return { paths: [...checkedPaths.value] }
  if (activeCollectionId.value) return { collection_id: activeCollectionId.value }
  if (activeTagIds.value.length > 0) return { tag_ids: [...activeTagIds.value] }
  return null
})

const scopeBadgeText = computed(() => {
  if (checkedPaths.value.length === 1) {
    return baseName(checkedPaths.value[0])
  }
  if (checkedPaths.value.length > 1) {
    return t('kb.scopeSelectedMore', { name: baseName(checkedPaths.value[0]), n: checkedPaths.value.length })
  }
  if (activeCollectionId.value) {
    const col = (props.collections || []).find((c) => c.id === activeCollectionId.value)
    return t('kb.scopeCollection', { name: col ? col.name : '' })
  }
  if (activeTagIds.value.length > 0) return t('kb.scopeTags', { n: activeTagIds.value.length })
  return t('kb.scopeAllDocs')
})

const scopeBadgeTitle = computed(() => {
  if (checkedPaths.value.length > 0) {
    return checkedPaths.value.map((p) => baseName(p)).join('\n')
  }
  return scopeBadgeText.value
})

const starterCards = computed(() => [
  { key: 'overview', title: t('kb.actionOverview'), desc: t('kb.starterOverviewDesc') },
  { key: 'compare', title: t('kb.actionCompare'), desc: t('kb.starterCompareDesc') },
  { key: 'extract', title: t('kb.actionExtract'), desc: t('kb.starterExtractDesc') },
])

async function loadSessions() {
  try { sessions.value = (await api('qa_list_sessions')).sessions || [] } catch (_) {}
}

function newChat() {
  currentSession.value = null
  messages.value = []
  searchResults.value = null
}

async function openSession(s) {
  currentSession.value = s.id
  const r = await api('qa_messages', s.id)
  messages.value = r.messages || []
  searchResults.value = null
  scrollToBottom()
}

async function deleteSession(s) {
  await api('qa_delete_session', s.id)
  if (currentSession.value === s.id) newChat()
  loadSessions()
}

function scrollToBottom() {
  nextTick(() => {
    const el = chatBox.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

async function runAskFlow(userDisplay, fnCall) {
  if (asking.value) return
  searchResults.value = null
  if (!currentSession.value) {
    const s = await api('qa_new_session', (userDisplay || 'AI').slice(0, 40))
    currentSession.value = s.id
    loadSessions()
  }
  messages.value.push({ role: 'user', content: userDisplay })
  await api('qa_save_message', currentSession.value, 'user', userDisplay)
  messages.value.push({ role: 'assistant', content: '', sources: [], streaming: true })
  const assistantMsg = messages.value[messages.value.length - 1]
  asking.value = true
  stopping.value = false
  scrollToBottom()

  const offDelta = on('ask_delta', (p) => {
    if (stopping.value) return
    assistantMsg.content += p?.token || ''
    scrollToBottom()
  })
  try {
    const result = await fnCall()
    if (result?.error) {
      assistantMsg.content = '❌ ' + result.error
    } else {
      const citedSet = new Set(result?.cited || [])
      const srcs = (result?.sources || []).map((s) => ({ ...s, cited: citedSet.has(s.index) }))
      if (result?.answer || !assistantMsg.content) {
        assistantMsg.content = result?.answer || ''
      }
      assistantMsg.sources = srcs
      await api('qa_save_message', currentSession.value, 'assistant', assistantMsg.content, srcs)
    }
  } catch (e) { assistantMsg.content = '❌ ' + String(e) }
  offDelta()
  assistantMsg.streaming = false
  asking.value = false
  stopping.value = false
  loadSessions()
  scrollToBottom()
}

async function doAsk() {
  const q = question.value.trim()
  if (!q && !pendingImgB64.value && !pendingFilePath.value) return
  if (asking.value) return
  question.value = ''

  if (pendingImgB64.value || pendingFilePath.value) {
    const img = pendingImgB64.value || null
    const fp = pendingFilePath.value || null
    const disp = q || (pendingFileName.value ? `[${pendingFileName.value}]` : '[Image]')
    clearAttachment()
    await runAskFlow(disp, () => api('kb_ask_attachment', q, fp, img))
    return
  }

  const history = messages.value.map((m) => ({ role: m.role, content: m.content }))
  const focusText = (askFocusCtx.value?.text || '').trim()
  const payloadQ = focusText
    ? `${t('kb.askFocusPromptPrefix', { text: focusText.slice(0, 260) })}\n\n${q}`
    : q
  if (focusText) askFocusCtx.value = null
  await runAskFlow(q, () => api('ask', payloadQ, JSON.parse(JSON.stringify(history)), currentScope.value))
}

async function triggerAction(action) {
  const labelMap = {
    overview: t('kb.actionOverview'),
    compare: t('kb.actionCompare'),
    extract: t('kb.actionExtract'),
  }
  await runAskFlow(`${labelMap[action] || action} · ${scopeBadgeText.value}`, () =>
    api('kb_action', action, currentScope.value)
  )
}

async function stopAsking() {
  if (!asking.value || stopping.value) return
  stopping.value = true
  try { await api('ask_cancel') } catch (_) {}
}

async function doSearch() {
  const q = question.value.trim()
  if (!q) return
  searchResults.value = await api('search', q, 12, currentScope.value)
}

function clearAttachment() {
  pendingImgB64.value = ''
  pendingFilePath.value = ''
  pendingFileName.value = ''
}

function attachCurrentDoc() {
  if (!selectedPath.value) return
  pendingImgB64.value = ''
  pendingFilePath.value = selectedPath.value
  pendingFileName.value = selectedPath.value.split(/[\\/]/).pop()
}

function onPasteChat(e) {
  const items = e.clipboardData?.items || []
  for (const it of items) {
    if (it.type && it.type.startsWith('image/')) {
      const f = it.getAsFile()
      if (!f) continue
      const reader = new FileReader()
      reader.onload = () => {
        pendingFilePath.value = ''
        pendingFileName.value = f.name || 'screenshot.png'
        pendingImgB64.value = String(reader.result || '')
      }
      reader.readAsDataURL(f)
      e.preventDefault()
      return
    }
  }
}

function onDropChat(e) {
  const fbPath = e.dataTransfer?.getData('text/fb-path')
  if (fbPath) {
    e.preventDefault()
    pendingImgB64.value = ''
    pendingFilePath.value = fbPath
    pendingFileName.value = fbPath.split(/[\\/]/).pop()
    return
  }
  const f = e.dataTransfer?.files?.[0]
  if (!f) return
  if (f.type && f.type.startsWith('image/')) {
    e.preventDefault()
    const reader = new FileReader()
    reader.onload = () => {
      pendingFilePath.value = ''
      pendingFileName.value = f.name || 'image.png'
      pendingImgB64.value = String(reader.result || '')
    }
    reader.readAsDataURL(f)
  } else if (f.path) {
    e.preventDefault()
    pendingImgB64.value = ''
    pendingFilePath.value = f.path
    pendingFileName.value = f.name
  }
}

function onDragStartFile(e, item) {
  try { e.dataTransfer?.setData('text/fb-path', item.path) } catch (_) {}
}

function isSourceCited(m, s) {
  if (typeof s.cited === 'boolean') return s.cited
  return new RegExp(`\\[${s.index}\\]`).test(m.content || '')
}

function openSourceInReader(s) {
  const p = s?.file || s?.file_path
  if (!p) return
  const loc = s.locator || s.section || ''
  const pm = /第\s*(\d+)\s*页/.exec(loc) || /\[第(\d+)页\]/.exec(s.snippet || s.text || '')
  openDoc(p, pm ? Number(pm[1]) : 0)
}

function renderChatMd(m) {
  return renderMdCore(m?.content || '', {
    citations: true,
    maxCite: m?.sources?.length || 0,
    copyLabel: t('kb.copyCode'),
  })
}

function onChatMdClick(m, e) {
  return handleMdClick(e, {
    onOpenUrl: (u) => api('open_url', u),
    onWikilink: resolveWikilink,
    copiedText: t('kb.copied'),
    onCite: (idx) => {
      activeSourceHighlight.value = idx
      const s = (m.sources || []).find((x) => x.index === idx) || m.sources?.[idx - 1]
      if (s) openSourceInReader(s)
    },
  })
}

const extractingIdx = ref(-1)
async function extractToShadow(m, idx) {
  extractingIdx.value = idx
  try {
    const prevUser = [...messages.value.slice(0, idx)].reverse().find((x) => x.role === 'user')
    const r = await api('kb_extract_shadow', prevUser?.content || '', m.content || '', m.sources || [], true)
    if (!r?.ok) message.warning(r?.error || 'Error')
    else if (!r.added) message.info(t('kb.extractNoNew'))
    else {
      message.success(t('kb.shadowAdded', { n: r.added }))
      emit('refresh')
    }
  } catch (e) { message.error(String(e)) }
  extractingIdx.value = -1
}

function focusAskScope(payload) {
  const paths = Array.isArray(payload?.paths)
    ? [...new Set(payload.paths.filter((p) => typeof p === 'string' && p.trim()))]
    : []
  activeCollectionId.value = null
  activeTagIds.value = []
  checkedPaths.value = paths
  readerOpen.value = false
  const label = (payload?.label || (paths[0] ? baseName(paths[0]) : '')).trim()
  const text = String(payload?.text || '').trim()
  if (paths.length || text || label) {
    askFocusCtx.value = { label, text, paths }
  } else {
    askFocusCtx.value = null
  }
  if (paths.length) {
    message.info(t('kb.scopeLockedMsg', { label: paths.length > 1 ? `${label} (+${paths.length - 1})` : label }))
  }
  nextTick(() => {
    requestAnimationFrame(() => {
      askInputRef.value?.focus?.()
    })
  })
}

async function saveAnswerAsNote(m) {
  if (!props.folders?.length) { emit('open-sources'); return }
  const stamp = new Date().toISOString().slice(0, 16).replace(/[:T]/g, '-')
  const r = await api('kb_save_note', props.folders[0].id, `AI-Note-${stamp}.md`, m.content || '')
  if (r?.ok) {
    message.success(t('kb.noteSaved'))
    emit('refresh')
    await loadTree()
    await openDoc(r.path)
  } else message.warning(r?.error || 'Error')
}

watch([activeCollectionId, activeTagIds], () => loadTree(), { deep: true })
watch(() => props.folders, () => loadTree(), { deep: true })
watch(() => props.initialDocPath, (p) => { if (p) openDoc(p) }, { immediate: true })

let offDone = null
onMounted(() => {
  loadTree()
  loadSessions()
  offDone = on('kb_index_done', () => loadTree())
})
onUnmounted(() => { if (offDone) offDone() })

defineExpose({ openDoc, loadTree, currentScope, focusAskScope })
</script>

<template>
  <div class="fb-kb-studio" :class="{ 'is-collapsed': !sidebarOpen }">
    <!-- ==================== 左侧：克制资料栏（可折叠） ==================== -->
    <aside v-show="sidebarOpen" class="fb-kb-sidebar">
      <div class="fb-kb-pane-head">
        <n-select v-model:value="activeCollectionId" size="small" clearable
          :options="collectionOptions" :placeholder="t('kb.colAll')" style="flex:1;min-width:0" />
      </div>

      <div class="fb-kb-sidebar-actions">
        <n-button size="tiny" secondary @click="showColModal = true">{{ t('kb.colNew') }}</n-button>
        <n-button size="tiny" secondary @click="openNewNoteModal">{{ t('kb.btnNewNote') }}</n-button>
        <n-button size="tiny" quaternary @click="emit('open-sources')">{{ t('kb.btnSources') }}</n-button>
        <n-button size="tiny" :type="showTagFilter || activeTagIds.length ? 'primary' : 'default'"
          :secondary="showTagFilter || activeTagIds.length > 0"
          :quaternary="!showTagFilter && !activeTagIds.length"
          :title="showTagFilter ? t('kb.hideTagFilter') : t('kb.showTagFilter')"
          @click="showTagFilter = !showTagFilter">{{ t('kb.tagFilterShort') }}</n-button>
      </div>

      <div v-if="activeCollectionId" class="fb-kb-col-bar">
        <n-button size="tiny" type="primary" quaternary @click="openColFilesPicker">{{ t('kb.colPickFiles') }}</n-button>
        <n-button size="tiny" type="error" quaternary @click="deleteActiveCollection">{{ t('kb.colDelete') }}</n-button>
      </div>

      <n-input v-model:value="treeFilter" size="small" clearable :placeholder="t('kb.treeFilterPh')" />

      <n-select v-if="showTagFilter || activeTagIds.length" v-model:value="activeTagIds" size="small"
        multiple clearable :options="tagOptions" :placeholder="t('kb.tagFilterPh')" />

      <div v-if="checkedPaths.length > 0" class="fb-kb-checked-bar">
        <n-text style="font-size:11.5px;font-weight:600">{{ t('kb.checkedScope', { n: checkedPaths.length }) }}</n-text>
        <n-space :size="4">
          <n-button v-if="activeCollectionId" size="tiny" type="primary" quaternary @click="addCheckedToCollection">{{ t('kb.colAddSel') }}</n-button>
          <n-button size="tiny" quaternary @click="clearChecked">{{ t('kb.clearCheck') }}</n-button>
        </n-space>
      </div>

      <div class="fb-kb-tree">
        <n-spin :show="treeLoading" style="min-height:120px">
          <template v-if="filteredTree.some((f) => f.files.length > 0)">
            <div v-for="fld in filteredTree" :key="fld.id" style="margin-bottom:10px">
              <div class="fb-kb-folder-hd" v-if="fld.files.length">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ fld.name }}</span>
                <span class="mono" style="opacity:.5">{{ fld.files.length }}</span>
              </div>
              <div v-for="item in fld.files" :key="item.path"
                class="fb-kb-tree-item"
                :class="{ active: selectedPath === item.path && readerOpen }"
                draggable="true"
                @dragstart="onDragStartFile($event, item)"
                @click="openDoc(item.path)">
                <n-checkbox :checked="isChecked(item.path)" @click.stop
                  @update:checked="(v) => toggleCheck(item.path, v)" />
                <n-tooltip v-if="item.err">
                  <template #trigger>
                    <span class="fb-kb-dot" :class="'is-' + item.status"></span>
                  </template>
                  {{ item.err }}
                </n-tooltip>
                <span v-else class="fb-kb-dot" :class="'is-' + item.status"></span>
                <span class="fb-kb-item-name" :title="item.rel">{{ item.name }}</span>
              </div>
            </div>
          </template>
          <div v-else style="margin-top:36px;padding:0 10px;text-align:center">
            <template v-if="activeCollectionId">
              <n-empty :description="t('kb.colEmptyDesc', { name: activeCollectionObj?.name || '' })">
                <template #extra>
                  <n-space vertical :size="8" align="center">
                    <n-button size="small" type="primary" @click="openColFilesPicker">{{ t('kb.colPickFiles') }}</n-button>
                    <n-button size="tiny" quaternary @click="activeCollectionId = null">{{ t('kb.colBackAll') }}</n-button>
                  </n-space>
                </template>
              </n-empty>
            </template>
            <template v-else-if="folders.length > 0 && totalIndexedDocs === 0">
              <n-empty :description="t('kb.needIndexDesc', { n: folders.length })">
                <template #extra>
                  <n-button size="small" type="primary" @click="indexAllFoldersNow">{{ t('kb.startIndexNow') }}</n-button>
                </template>
              </n-empty>
            </template>
            <template v-else>
              <n-empty :description="t('kb.emptyFolders')">
                <template #extra>
                  <n-button size="small" type="primary" secondary @click="emit('open-sources')">{{ t('kb.addFolder') }}</n-button>
                </template>
              </n-empty>
            </template>
          </div>
        </n-spin>
      </div>
    </aside>

    <!-- ==================== 右侧主舞台：专注研读与 AI 对话 ==================== -->
    <section class="fb-kb-stage" @paste="onPasteChat" @dragover.prevent @drop="onDropChat">
      <div class="fb-kb-stage-hd">
        <n-space :size="8" align="center">
          <n-button size="tiny" quaternary @click="sidebarOpen = !sidebarOpen">
            {{ sidebarOpen ? t('kb.hideSidebar') : t('kb.showSidebar') }}
          </n-button>
          <span class="fb-kb-scope-chip" :title="scopeBadgeTitle">
            {{ scopeBadgeText }}
            <button v-if="activeCollectionId || checkedPaths.length || activeTagIds.length"
              type="button" class="fb-kb-scope-clear"
              @click="activeCollectionId = null; checkedPaths = []; activeTagIds = []; clearAskFocus()">×</button>
          </span>
        </n-space>

        <n-space :size="6" align="center">
          <n-popover trigger="click" placement="bottom-end" style="width:260px;padding:6px">
            <template #trigger>
              <n-button size="tiny" quaternary>{{ t('kb.sessionsTitle') }} ({{ sessions.length }})</n-button>
            </template>
            <div v-if="sessions.length" class="fb-kb-sessions-pop">
              <div v-for="s in sessions" :key="s.id" class="fb-kb-sess-item"
                :class="{ active: currentSession === s.id }" @click="openSession(s)">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1">{{ s.title || t('kb.nullTitle') }}</span>
                <n-button size="tiny" quaternary type="error" @click.stop="deleteSession(s)">×</n-button>
              </div>
            </div>
            <n-empty v-else size="small" :description="t('kb.nullTitle')" />
          </n-popover>
          <n-button size="tiny" secondary @click="newChat">{{ t('kb.newChat') }}</n-button>
        </n-space>
      </div>

      <!-- 仅检索结果条 -->
      <div v-if="searchResults" class="fb-kb-search-panel">
        <div class="fb-kb-search-panel-hd">
          <span>{{ t('kb.results', { n: (searchResults.results || []).length }) }} · {{ searchResults.mode }}</span>
          <n-button size="tiny" quaternary @click="searchResults = null">{{ t('kb.close') }}</n-button>
        </div>
        <div v-for="(r, i) in searchResults.results || []" :key="i" class="fb-kb-search-hit"
          @click="openSourceInReader({ file: r.file_path, text: r.text, section: r.section })">
          <div class="mono" style="font-size:11.5px;color:var(--fb-accent)">
            {{ r.file_path.split(/[\\/]/).pop() }}<template v-if="r.section"> · {{ r.section }}</template>
          </div>
          <div style="font-size:12px;opacity:.78">{{ (r.text || '').slice(0, 140) }}</div>
        </div>
      </div>

      <!-- 主对话流 / 空状态引导 -->
      <div ref="chatBox" class="fb-kb-chat-stream">
        <div v-if="messages.length === 0" class="fb-kb-hero-empty">
          <div class="fb-kb-hero-title">{{ t('kb.heroTitle') }}</div>
          <div class="fb-kb-hero-sub">{{ t('kb.askEmpty') }}</div>
          <div class="fb-kb-starter-grid">
            <button v-for="c in starterCards" :key="c.key" type="button"
              class="fb-kb-starter-card" :disabled="asking" @click="triggerAction(c.key)">
              <div class="fb-kb-starter-t">{{ c.title }}</div>
              <div class="fb-kb-starter-d">{{ c.desc }}</div>
            </button>
          </div>
        </div>

        <div v-else class="fb-kb-chat-inner">
          <div v-for="(m, idx) in messages" :key="idx" class="fb-kb-msg" :class="'is-' + m.role">
            <template v-if="m.role === 'assistant'">
              <div class="md-body fb-md-body" v-html="renderChatMd(m)" @click="(e) => onChatMdClick(m, e)"></div>
              <span v-if="m.streaming" class="blink">▍</span>
              <div v-if="m.sources && m.sources.length" class="fb-kb-sources">
                <span v-for="s in m.sources" :key="s.index" class="src-tag mono"
                  :class="{ cited: isSourceCited(m, s), 'is-active': activeSourceHighlight === s.index }"
                  @click="openSourceInReader(s)" :title="s.snippet || s.file">
                  [{{ s.index }}] {{ (s.file || '').split(/[\\/]/).pop() || s.title }}<template v-if="s.locator"> · {{ s.locator }}</template>
                </span>
              </div>
              <div v-if="!m.streaming && m.content && !m.content.startsWith('❌') && (m.sources?.length || m.content.length > 80)" class="fb-kb-msg-tools">
                <n-button size="tiny" quaternary :loading="extractingIdx === idx"
                  @click="extractToShadow(m, idx)">✦ {{ t('kb.extractShadow') }}</n-button>
                <n-button size="tiny" quaternary @click="saveAnswerAsNote(m)">{{ t('kb.saveAsNote') }}</n-button>
              </div>
            </template>
            <template v-else>
              <div class="fb-kb-user-pill">{{ m.content }}</div>
            </template>
          </div>
        </div>
      </div>

      <!-- 底部悬浮感输入岛 -->
      <div class="fb-kb-composer-wrap">
        <div class="fb-kb-composer">
          <!-- 当前聚焦内容上下文卡片（从识海「围绕此内容提问」跳转时清晰可见） -->
          <div v-if="askFocusCtx" class="fb-kb-focus-card">
            <div class="fb-kb-focus-hd">
              <span class="fb-kb-focus-tag">{{ t('kb.askFocusTag') }}</span>
              <span v-if="askFocusCtx.paths?.length" class="fb-kb-focus-file"
                :title="askFocusCtx.paths.map(baseName).join('\n')"
                @click="openDoc(askFocusCtx.paths[0])">
                {{ baseName(askFocusCtx.paths[0]) }}<template v-if="askFocusCtx.paths.length > 1"> +{{ askFocusCtx.paths.length - 1 }}</template>
              </span>
              <span v-else-if="askFocusCtx.label" class="fb-kb-focus-label">{{ askFocusCtx.label }}</span>
              <button type="button" class="fb-kb-focus-close" :title="t('kb.askFocusClear')" @click="clearAskFocus">×</button>
            </div>
            <div v-if="askFocusCtx.text" class="fb-kb-focus-text" :title="askFocusCtx.text">{{ askFocusCtx.text }}</div>
          </div>
          <div v-if="pendingImgB64 || pendingFilePath" class="fb-kb-attach-bar">
            <img v-if="pendingImgB64" :src="pendingImgB64" class="fb-kb-attach-thumb" alt="paste" />
            <span class="mono" style="font-size:12px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
              {{ pendingFileName || pendingFilePath }}
            </span>
            <n-button size="tiny" quaternary @click="clearAttachment">{{ t('kb.attachClear') }}</n-button>
          </div>
          <n-input ref="askInputRef" v-model:value="question" type="textarea" :bordered="false"
            :autosize="{ minRows: 2, maxRows: 5 }"
            :placeholder="t('kb.attachPastePh')"
            @keydown.enter.exact.prevent="doAsk" />
          <div class="fb-kb-composer-foot">
            <span class="fb-kb-composer-hint">{{ t('kb.attachHint') }}</span>
            <n-space :size="6" align="center">
              <n-button size="small" quaternary :disabled="asking || !question.trim()" @click="doSearch">{{ t('kb.searchOnly') }}</n-button>
              <n-button v-if="asking" size="small" type="error" secondary :loading="stopping" @click="stopAsking">{{ t('kb.stopGen') }}</n-button>
              <n-button v-else size="small" type="primary" @click="doAsk">{{ t('kb.ask') }}</n-button>
            </n-space>
          </div>
        </div>
      </div>
    </section>

    <!-- ==================== 滑出专注阅读抽屉 ==================== -->
    <n-drawer v-model:show="readerOpen" :width="660" placement="right" :mask-closable="true" :close-on-esc="true">
      <n-drawer-content :closable="true" body-content-style="display:flex;flex-direction:column;padding:14px 18px;gap:10px;height:100%">
        <template #header>
          <div class="fb-kb-drawer-hd">
            <div style="min-width:0;flex:1">
              <div class="fb-kb-doc-title">{{ selectedPath ? selectedPath.split(/[\\/]/).pop() : '' }}</div>
              <div class="fb-kb-doc-path mono">{{ selectedPath }}</div>
            </div>
            <n-space v-if="docEditMode" :size="6" align="center" style="flex-shrink:0">
              <n-button size="tiny" type="primary" :loading="savingEdit" @click="saveDocEdit">{{ t('kb.saveNote') }}</n-button>
              <n-button size="tiny" @click="cancelEdit">{{ t('kb.editCancel') }}</n-button>
            </n-space>
          </div>
        </template>

        <div v-if="selectedPath && !docEditMode" class="fb-kb-reader-bar">
          <n-button v-if="isMdDoc" size="tiny" type="primary" secondary @click="enterEdit">{{ t('kb.viewEdit') }}</n-button>
          <n-button v-if="outlineWithIdx.length" size="tiny" :secondary="showOutline" :quaternary="!showOutline"
            @click="showOutline = !showOutline">{{ t('kb.outlineTitle') }}</n-button>
          <n-button size="tiny" secondary @click="emit('add-fact-for', selectedPath)">{{ t('kb.addFactFromDoc') }}</n-button>
          <n-button size="tiny" secondary @click="attachCurrentDoc(); readerOpen = false">{{ t('kb.attachDoc') }}</n-button>
          <n-button size="tiny" quaternary @click="openChunksModal(selectedPath)">{{ t('kb.viewChunks') }}</n-button>
          <n-button size="tiny" quaternary @click="reindexSingle(selectedPath)">{{ t('kb.reindexOne') }}</n-button>
          <n-button size="tiny" quaternary @click="api('open_path', selectedPath)">{{ t('kb.openSystem') }}</n-button>
          <n-button size="tiny" quaternary @click="api('open_location', selectedPath)">{{ t('kb.openLocation') }}</n-button>
        </div>

        <n-spin :show="docLoading" class="fb-kb-doc-spin">
          <div class="fb-kb-doc-wrap">
            <div ref="docScrollEl" class="fb-kb-doc-body">
              <textarea v-if="docEditMode" v-model="docEditText" class="fb-kb-editor mono" spellcheck="false"></textarea>
              <template v-else>
                <div v-if="docPreview?.type === 'markdown'" class="md-body fb-md-body"
                  v-html="renderDocMd(docPreview.content)" @click="onDocMdClick"></div>
                <div v-else-if="docPreview?.type === 'html'" class="fb-office" v-html="docPreview.content"></div>
                <iframe v-else-if="docPreview?.type === 'pdf'" :src="docPreview.url"
                  style="width:100%;height:100%;min-height:460px;border:0;border-radius:8px"></iframe>
                <div v-else-if="docPreview?.type === 'image'" class="fb-modal-image">
                  <img :src="docPreview.url" :alt="docPreview.name" />
                </div>
                <pre v-else-if="docPreview?.type === 'text'" class="mono fb-kb-pre">{{ docPreview.content }}</pre>
                <n-empty v-else :description="selectedPath" style="margin-top:60px" />
              </template>
            </div>

            <div v-if="showOutline && outlineWithIdx.length && !docEditMode" class="fb-kb-outline">
              <div class="fb-kb-outline-hd">{{ t('kb.outlineTitle') }}</div>
              <div v-for="(item, i) in outlineWithIdx" :key="i"
                class="fb-kb-outline-item"
                :style="{ paddingLeft: `${Math.min(item.level - 1, 3) * 10 + 6}px` }"
                @click="jumpOutline(item)">
                {{ item.title }}
              </div>
            </div>
          </div>

          <div v-if="docRelated.backlinks.length || docRelated.outlinks.length || docRelated.semantic.length || docRelated.facts.length"
            class="fb-kb-related">
            <n-collapse>
              <n-collapse-item name="rel" :title="`${t('kb.relTitle')} (${docRelated.backlinks.length + docRelated.outlinks.length + docRelated.semantic.length + docRelated.facts.length})`">
                <n-space vertical :size="6">
                  <div v-if="docRelated.backlinks.length" class="fb-kb-rel-row">
                    <n-text depth="3" style="font-size:11.5px">{{ t('kb.relBacklinks') }}:</n-text>
                    <span v-for="b in docRelated.backlinks" :key="b.path" class="fb-kb-rel-chip" @click="openDoc(b.path)">← {{ b.name }}</span>
                  </div>
                  <div v-if="docRelated.outlinks.length" class="fb-kb-rel-row">
                    <n-text depth="3" style="font-size:11.5px">{{ t('kb.relOutlinks') }}:</n-text>
                    <span v-for="o in docRelated.outlinks" :key="o.target" class="fb-kb-rel-chip"
                      :class="{ 'is-unresolved': !o.path }" @click="o.path ? openDoc(o.path) : null">[[{{ o.target }}]]</span>
                  </div>
                  <div v-if="docRelated.semantic.length" class="fb-kb-rel-row">
                    <n-text depth="3" style="font-size:11.5px">{{ t('kb.relSemantic') }}:</n-text>
                    <span v-for="sm in docRelated.semantic" :key="sm.path" class="fb-kb-rel-chip is-sem" @click="openDoc(sm.path)">≈ {{ sm.name }}</span>
                  </div>
                  <div v-if="docRelated.facts.length" class="fb-kb-rel-row">
                    <n-text depth="3" style="font-size:11.5px">{{ t('kb.relFacts') }}:</n-text>
                    <n-tag v-for="ft in docRelated.facts" :key="ft.fid" size="small" :bordered="false" type="info"
                      style="cursor:pointer" @click="emit('open-starmap')">{{ ft.text.slice(0, 32) }}</n-tag>
                  </div>
                </n-space>
              </n-collapse-item>
            </n-collapse>
          </div>
        </n-spin>
      </n-drawer-content>
    </n-drawer>

    <!-- 弹窗：新建专题 -->
    <n-modal v-model:show="showColModal" preset="card" style="width:400px" :title="t('kb.colNewTitle')"
      :mask-closable="true" :close-on-esc="true">
      <n-space vertical :size="10">
        <n-input v-model:value="newColName" :placeholder="t('kb.colNamePh')" />
        <n-input v-model:value="newColDesc" :placeholder="t('kb.colDescPh')" />
      </n-space>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="showColModal = false">{{ t('kb.editCancel') }}</n-button>
          <n-button size="small" type="primary" :loading="creatingCol" @click="createCollection">{{ t('kb.editConfirm') }}</n-button>
        </n-space>
      </template>
    </n-modal>

    <!-- 弹窗：挑选文档加入专题 -->
    <n-modal v-model:show="showColFilesModal" preset="card" style="width:580px"
      :mask-closable="true" :close-on-esc="true"
      :title="t('kb.colPickTitle', { name: activeCollectionObj?.name || '' })">
      <n-space vertical :size="10">
        <div style="display:flex;align-items:center;gap:8px">
          <n-input v-model:value="colFilesFilter" size="small" clearable :placeholder="t('kb.treeFilterPh')" style="flex:1" />
          <n-button size="small" secondary :disabled="!filteredAllFiles.length" @click="selectAllFilteredCol">{{ t('kb.colSelectAll') }}</n-button>
          <n-button size="small" quaternary :disabled="!colSelectedPaths.length" @click="clearAllColSelection">{{ t('kb.clearCheck') }}</n-button>
        </div>
        <n-spin :show="colFilesLoading">
          <div v-if="groupedPickerFolders.length" style="max-height:50vh;overflow:auto;display:flex;flex-direction:column;gap:8px">
            <div v-for="grp in groupedPickerFolders" :key="grp.name">
              <div class="fb-kb-folder-hd" style="padding:4px 7px">
                <n-space :size="6" align="center">
                  <n-checkbox :checked="grp.allChecked" :indeterminate="grp.indeterminate"
                    @update:checked="(v) => toggleFolderColPick(grp.items, v)" />
                  <span>{{ grp.name }}</span>
                </n-space>
                <span class="mono" style="opacity:.55">{{ grp.items.length }}</span>
              </div>
              <div v-for="fi in grp.items" :key="fi.path" class="fb-kb-tree-item" style="padding-left:22px"
                @click="toggleColPick(fi.path, !colSelectedPaths.includes(fi.path))">
                <n-checkbox :checked="colSelectedPaths.includes(fi.path)" @click.stop
                  @update:checked="(v) => toggleColPick(fi.path, v)" />
                <span class="fb-kb-item-name" :title="fi.path">{{ fi.name }}</span>
              </div>
            </div>
          </div>
          <n-empty v-else :description="t('kb.colNoIndexedYet')" style="margin:24px 0">
            <template #extra>
              <n-button size="small" type="primary" @click="showColFilesModal = false; indexAllFoldersNow()">
                {{ t('kb.startIndexNow') }}
              </n-button>
            </template>
          </n-empty>
        </n-spin>
      </n-space>
      <template #footer>
        <div style="display:flex;align-items:center;justify-content:space-between;width:100%">
          <n-text depth="3" style="font-size:12px">{{ t('kb.checkedScope', { n: colSelectedPaths.length }) }}</n-text>
          <n-space :size="8">
            <n-button size="small" @click="showColFilesModal = false">{{ t('kb.editCancel') }}</n-button>
            <n-button size="small" type="primary" :loading="savingColFiles" @click="saveColFilesPicker">{{ t('kb.editConfirm') }}</n-button>
          </n-space>
        </div>
      </template>
    </n-modal>

    <!-- 弹窗：新建 Markdown 笔记 -->
    <n-modal v-model:show="showNoteModal" preset="card" style="width:500px" :title="t('kb.newNoteTitle')"
      :mask-closable="true" :close-on-esc="true">
      <n-space vertical :size="10">
        <n-select v-model:value="newNoteFolderId" :options="folderOptions" :placeholder="t('kb.newNoteFolder')" />
        <n-input v-model:value="newNoteName" :placeholder="t('kb.newNoteNamePh')" />
        <n-input v-model:value="newNoteContent" type="textarea" :autosize="{ minRows: 6, maxRows: 12 }"
          :placeholder="t('kb.newNoteBodyPh')" />
      </n-space>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="showNoteModal = false">{{ t('kb.editCancel') }}</n-button>
          <n-button size="small" type="primary" :loading="savingNewNote" @click="createNewNote">{{ t('kb.saveNote') }}</n-button>
        </n-space>
      </template>
    </n-modal>

    <!-- 弹窗：分块检视器 -->
    <n-modal v-model:show="chunkModal" preset="card" style="width:720px" :title="t('kb.chunkTitle')"
      :mask-closable="true" :close-on-esc="true">
      <n-spin :show="chunkLoading">
        <template v-if="chunkInfo && chunkInfo.chunks && chunkInfo.chunks.length">
          <div style="margin-bottom:8px;font-size:12px;opacity:.68" class="mono">
            {{ chunkInfo.path }} · {{ t('kb.chunkParseVer', { v: chunkInfo.parse_ver || '-' }) }} · {{ chunkInfo.embed_model || '-' }}
          </div>
          <div v-for="ch in chunkInfo.chunks" :key="ch.id" class="fb-kb-chunk-card">
            <div style="display:flex;justify-content:space-between;margin-bottom:4px">
              <span class="mono" style="font-size:11.5px;font-weight:600">{{ t('kb.chunkSeq', { n: ch.seq }) }}</span>
              <n-tag size="tiny" :type="ch.has_vec ? 'success' : 'warning'" :bordered="false">
                {{ ch.has_vec ? t('kb.chunkVecOk') : t('kb.chunkVecNo') }}
              </n-tag>
            </div>
            <div style="white-space:pre-wrap;font-size:12.5px;line-height:1.55">{{ ch.text }}</div>
          </div>
        </template>
        <n-empty v-else :description="t('kb.chunkEmpty')" />
      </n-spin>
    </n-modal>
  </div>
</template>

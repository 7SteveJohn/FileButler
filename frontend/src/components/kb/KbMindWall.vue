<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import {
  NButton, NSpace, NInput, NTag, NEmpty, NSpin, NText, NSelect, NModal,
  NDrawer, NDrawerContent, NPopover, NPopconfirm,
  useMessage,
} from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api } from '../../lib/bridge'
import KbNeuralGraph from './KbNeuralGraph.vue'

const props = defineProps({
  folders: { type: Array, default: () => [] },
  collections: { type: Array, default: () => [] },
  scope: { type: Object, default: null },
})

const emit = defineEmits(['open-doc', 'ask-about', 'refresh', 'add-fact'])

const message = useMessage()
const { t } = useI18n()

const loading = ref(false)
const extracting = ref(false)
const extractColId = ref(null)
const cardInfo = ref(null)
const doctor = ref({})
const facts = ref([])
const docGraphRaw = ref({ nodes: [], edges: [] })

const filterMode = ref('active') // active | pinned | archived
const viewStyle = ref('neural')  // neural | list
const searchQuery = ref('')

// 右侧极简详情与操作抽屉（同时支持知识结论与文档节点）
const detailOpen = ref(false)
const detailKind = ref('fact') // 'fact' | 'doc'
const activeFact = ref(null)
const activeDoc = ref(null)
const editing = ref(false)
const editTopic = ref('')
const editText = ref('')
const savingEdit = ref(false)
const linkTargetId = ref(null)
const linkingBusy = ref(false)

// 导出 Obsidian Markdown 弹窗
const exportModal = ref(false)
const exportFolderId = ref(null)
const exporting = ref(false)

function formatDocGraphLabel(node) {
  if (!node) return ''
  return node.label || node.text || ''
}

const folderOptions = computed(() =>
  (props.folders || []).map((f) => ({ label: f.path, value: f.id }))
)

const extractScopeOptions = computed(() => [
  { label: t('kb.colAll'), value: null },
  ...(props.collections || []).map((c) => ({ label: `${c.name} (${c.n_files || 0})`, value: c.id })),
])

async function autoExtractFromDocs() {
  extracting.value = true
  try {
    const scope = extractColId.value ? { collection_id: extractColId.value } : null
    // auto_commit=true：通过逐字校验与冲突去重后直接入库，立即在图谱生效
    const r = await api('kb_extract_from_scope', scope, 10, true)
    if (!r?.ok) {
      message.warning(r?.error || 'Error')
    } else if (!r.added) {
      message.info(t('kb.extractNoNew'))
    } else {
      message.success(t('kb.autoExtractDone', { n: r.added, d: r.scanned_docs || 0 }))
      emit('refresh')
      await loadAll()
    }
  } catch (e) { message.error(String(e)) }
  extracting.value = false
}

const filterPills = computed(() => [
  { key: 'active', label: t('kb.stateActive') },
  { key: 'pinned', label: t('kb.mapPinned') },
  { key: 'archived', label: t('kb.stateDead') },
])

const pinnedFacts = computed(() =>
  (facts.value || []).filter((f) => f.state === 'active' && f.pinned)
)

const visibleFacts = computed(() => {
  const fm = filterMode.value
  return (facts.value || []).filter((f) => {
    if (fm === 'active') return f.state === 'active'
    if (fm === 'pinned') return f.state === 'active' && !!f.pinned
    if (fm === 'archived') return f.state !== 'active'
    return true
  })
})

const activeDocFacts = computed(() => {
  if (!activeDoc.value?.path) return []
  const norm = (p) => String(p || '').replace(/\\/g, '/').toLowerCase()
  const normTarget = norm(activeDoc.value.path)
  return (facts.value || []).filter(
    (f) => f.state === 'active' && norm(f.src_path) === normTarget
  )
})

const selectedGraphId = computed(() => {
  if (!detailOpen.value) return ''
  if (detailKind.value === 'fact' && activeFact.value) return activeFact.value.fid
  if (detailKind.value === 'doc' && activeDoc.value) return activeDoc.value.id
  return ''
})

function edgeKindLabel(kind) {
  if (kind === 'manual') return t('kb.edgeKindManual')
  if (kind === 'semantic') return t('kb.edgeKindSemantic')
  if (kind === 'wikilink') return t('kb.edgeKindWikilink')
  if (kind === 'cooccur') return t('kb.edgeKindCooccur')
  if (kind === 'source') return t('kb.edgeKindSource')
  if (kind === 'supersede') return t('kb.edgeKindSupersede')
  return t('kb.edgeKindContains')
}

function nodeKindLabel(kind) {
  if (kind === 'doc') return t('kb.mapLegendDoc')
  if (kind === 'hub') return t('kb.mapLegendHub')
  return t('kb.mapLegendCore')
}

const currentConnections = computed(() => {
  const curId = selectedGraphId.value
  if (!curId) return []
  const rawNodes = docGraphRaw.value?.nodes || []
  const rawEdges = docGraphRaw.value?.edges || []
  const nodeMap = new Map(rawNodes.map((n) => [n.id, n]))
  const byTarget = new Map()
  for (const e of rawEdges) {
    let tid = ''
    if (e.source === curId) tid = e.target
    else if (e.target === curId) tid = e.source
    else continue
    if (!tid || tid === curId) continue
    const nb = nodeMap.get(tid)
    if (!nb) continue
    const isManual = e.kind === 'manual'
    const prev = byTarget.get(tid)
    if (!prev || (isManual && !prev.isManual)) {
      byTarget.set(tid, {
        targetId: tid,
        node: nb,
        kind: e.kind || 'semantic',
        label: e.label || '',
        isManual,
      })
    }
  }
  const order = { manual: 0, wikilink: 1, semantic: 2, cooccur: 3, source: 4, supersede: 5, contains: 6 }
  return [...byTarget.values()].sort((a, b) => (order[a.kind] ?? 9) - (order[b.kind] ?? 9))
})

const linkCandidateOptions = computed(() => {
  const curId = selectedGraphId.value
  if (!curId) return []
  const manualTargets = new Set(
    currentConnections.value.filter((c) => c.isManual).map((c) => c.targetId)
  )
  const opts = []
  for (const n of docGraphRaw.value?.nodes || []) {
    if (!n?.id || n.id === curId || manualTargets.has(n.id)) continue
    if (n.kind === 'fact' && n.state && n.state !== 'active') continue
    const prefix = nodeKindLabel(n.kind)
    const title = (n.label || n.text || n.id).slice(0, 42)
    opts.push({ label: `[${prefix}] ${title}`, value: n.id })
  }
  return opts
})

const filteredDocGraph = computed(() => {
  const rawNodes = docGraphRaw.value?.nodes || []
  const rawEdges = docGraphRaw.value?.edges || []
  const nodeMap = new Map(rawNodes.map((n) => [n.id, n]))
  const fm = filterMode.value
  if (fm === 'active') {
    const keepIds = new Set()
    for (const n of rawNodes) {
      if (n.kind === 'fact' && n.state !== 'active') continue
      keepIds.add(n.id)
    }
    const activeDegree = new Map()
    for (const e of rawEdges) {
      if (keepIds.has(e.source) && keepIds.has(e.target)) {
        activeDegree.set(e.source, (activeDegree.get(e.source) || 0) + 1)
        activeDegree.set(e.target, (activeDegree.get(e.target) || 0) + 1)
      }
    }
    const nodes = rawNodes.filter((n) => {
      if (!keepIds.has(n.id)) return false
      if (n.kind === 'hub' && !activeDegree.get(n.id)) return false
      return true
    })
    const finalIds = new Set(nodes.map((n) => n.id))
    const edges = rawEdges.filter((e) => finalIds.has(e.source) && finalIds.has(e.target))
    return { nodes, edges }
  }
  const keepFactIds = new Set()
  for (const n of rawNodes) {
    if (n.kind !== 'fact') continue
    if (fm === 'pinned' && n.state === 'active' && n.pinned) keepFactIds.add(n.id)
    else if (fm === 'archived' && n.state !== 'active') keepFactIds.add(n.id)
  }
  const keepIds = new Set(keepFactIds)
  for (const e of rawEdges) {
    if (keepFactIds.has(e.source)) {
      const nb = nodeMap.get(e.target)
      if (nb && nb.kind !== 'fact') keepIds.add(e.target)
    }
    if (keepFactIds.has(e.target)) {
      const nb = nodeMap.get(e.source)
      if (nb && nb.kind !== 'fact') keepIds.add(e.source)
    }
  }
  const nodes = rawNodes.filter((n) => keepIds.has(n.id))
  const edges = rawEdges.filter((e) => keepIds.has(e.source) && keepIds.has(e.target))
  return { nodes, edges }
})

async function loadAll() {
  loading.value = true
  try {
    const [ov, fl, gr] = await Promise.all([
      api('kb_overview', props.scope || null),
      api('kb_facts', null, null, null, searchQuery.value.trim() || null, 500),
      api('kb_graph', props.scope || null, 80),
    ])
    cardInfo.value = ov?.card || null
    doctor.value = ov?.doctor || {}
    facts.value = fl?.facts || []
    docGraphRaw.value = { nodes: gr?.nodes || [], edges: gr?.edges || [] }
    if (detailKind.value === 'fact' && activeFact.value) {
      const fid = activeFact.value.fid
      const foundFact = facts.value.find((x) => x.fid === fid)
      if (foundFact) {
        activeFact.value = foundFact
      } else {
        const gNode = docGraphRaw.value.nodes.find((n) => n.kind === 'fact' && n.id === fid)
        activeFact.value = gNode ? { ...gNode, fid: gNode.id } : null
      }
      if (!activeFact.value) detailOpen.value = false
    } else if (detailKind.value === 'doc' && activeDoc.value) {
      const did = activeDoc.value.id
      activeDoc.value = docGraphRaw.value.nodes.find((n) => n.kind === 'doc' && n.id === did) || null
      if (!activeDoc.value) detailOpen.value = false
    }
  } catch (e) { message.error(String(e)) }
  loading.value = false
}

function openFactDetail(f) {
  if (!f) return
  detailKind.value = 'fact'
  activeFact.value = f
  activeDoc.value = null
  editing.value = false
  editTopic.value = f.topic || ''
  editText.value = f.text || ''
  linkTargetId.value = null
  detailOpen.value = true
}

function openDocDetail(node) {
  if (!node) return
  detailKind.value = 'doc'
  activeDoc.value = node
  activeFact.value = null
  editing.value = false
  linkTargetId.value = null
  detailOpen.value = true
}

function onSelectGraphNode(node) {
  if (!node) return
  if (node.kind === 'doc' || node.type === 'doc') {
    openDocDetail(node)
    return
  }
  const found = (facts.value || []).find((x) => x.fid === node.id)
  if (found) {
    openFactDetail(found)
  } else if (node.kind === 'fact') {
    openFactDetail({ ...node, fid: node.id })
  }
}

function jumpToGraphNode(node) {
  if (!node) return
  if (node.kind === 'doc' || node.type === 'doc') {
    openDocDetail(node)
    return
  }
  if (node.kind === 'hub' || node.type === 'hub') {
    searchQuery.value = node.label || node.topic || ''
    detailOpen.value = false
    return
  }
  onSelectGraphNode(node)
}

async function onCreateManualLink({ srcId, dstId }) {
  if (!srcId || !dstId || srcId === dstId) return
  try {
    const r = await api('kb_link_add', srcId, dstId, '')
    if (r?.ok) {
      message.success(r.already ? t('kb.linkAlready') : t('kb.linkAdded'))
      await loadAll()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
}

async function addManualLinkFromDrawer() {
  const curId = selectedGraphId.value
  const dstId = linkTargetId.value
  if (!curId || !dstId) return
  linkingBusy.value = true
  try {
    const r = await api('kb_link_add', curId, dstId, '')
    if (r?.ok) {
      message.success(r.already ? t('kb.linkAlready') : t('kb.linkAdded'))
      linkTargetId.value = null
      await loadAll()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
  linkingBusy.value = false
}

async function removeManualLink(targetId) {
  const curId = selectedGraphId.value
  if (!curId || !targetId) return
  try {
    const r = await api('kb_link_remove', curId, targetId)
    if (r?.ok) {
      message.success(t('kb.linkRemoved'))
      await loadAll()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
}

function askAboutFact(f) {
  if (!f) return
  let paths = []
  let label = f.topic || ''
  if (f.src_path) {
    paths = [f.src_path]
    label = f.src_path.split(/[\\/]/).pop() || label
  } else if (f.topic) {
    const topicPaths = new Set()
    for (const item of facts.value || []) {
      if (item.topic === f.topic && item.src_path) topicPaths.add(item.src_path)
    }
    paths = [...topicPaths]
  }
  detailOpen.value = false
  emit('ask-about', { paths, label, text: f.text || '' })
}

function askAboutDoc(docNode) {
  if (!docNode?.path) return
  detailOpen.value = false
  emit('ask-about', {
    paths: [docNode.path],
    label: docNode.label || docNode.path.split(/[\\/]/).pop() || '',
  })
}

function jumpToFid(fid) {
  const found = (facts.value || []).find((x) => x.fid === fid)
  if (found) openFactDetail(found)
}

async function saveEdit() {
  if (!activeFact.value) return
  savingEdit.value = true
  try {
    const r = await api('kb_fact_edit', activeFact.value.fid, editText.value, editTopic.value)
    if (r?.ok) {
      message.success(t('kb.mapSaved'))
      editing.value = false
      emit('refresh')
      await loadAll()
    } else message.warning(r?.error || 'Error')
  } catch (e) { message.error(String(e)) }
  savingEdit.value = false
}

async function togglePin(f) {
  if (!f) return
  await api('kb_fact_pin', f.fid, !f.pinned)
  emit('refresh')
  await loadAll()
}

async function toggleFactDead(f) {
  if (!f) return
  await api(f.state !== 'active' ? 'kb_fact_restore' : 'kb_fact_invalidate', f.fid)
  emit('refresh')
  await loadAll()
}

async function deleteFactPermanently(f) {
  if (!f?.fid) return
  try {
    const r = await api('kb_fact_delete', f.fid)
    if (r?.ok) {
      message.success(t('kb.mapDeletePermDone'))
      detailOpen.value = false
      activeFact.value = null
      emit('refresh')
      await loadAll()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
}

async function purgeArchivedFacts() {
  try {
    const r = await api('kb_facts_purge_archived')
    if (r?.ok) {
      message.success(t('kb.purgeArchivedDone', { n: r.deleted || 0 }))
      detailOpen.value = false
      activeFact.value = null
      emit('refresh')
      await loadAll()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
}

async function copyContextCard() {
  if (!cardInfo.value?.text) return
  try {
    await navigator.clipboard?.writeText(cardInfo.value.text)
    message.success(t('kb.cardCopied'))
  } catch (_) {}
}

function openExportModal() {
  exportFolderId.value = props.folders?.[0]?.id || null
  exportModal.value = true
}

async function confirmExport() {
  if (!exportFolderId.value) return
  exporting.value = true
  try {
    const r = await api('kb_export_facts_md', exportFolderId.value)
    if (r?.ok) {
      message.success(t('kb.ledgerExportDone', { n: r.count || 0 }))
      exportModal.value = false
      emit('refresh')
    } else message.warning(r?.error || 'Error')
  } catch (e) { message.error(String(e)) }
  exporting.value = false
}

function fmtDate(ts) {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

watch(() => props.scope, () => loadAll(), { deep: true })
onMounted(() => loadAll())

defineExpose({ loadAll })
</script>

<template>
  <div class="fb-kb-mind">
    <div class="fb-kb-mind-inner">
      <n-spin :show="loading">
        <!-- 1. 常驻置顶摘要条 + 从文档直接提炼 -->
        <div class="fb-kb-pin-strip">
          <div class="fb-kb-pin-strip-hd">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <span class="fb-kb-pin-title">★ {{ t('kb.activeMindTitle') }}</span>
              <span class="fb-kb-pin-sub">{{ t('kb.activeMindSub', { n: pinnedFacts.length }) }}</span>
            </div>
            <n-space :size="6" align="center">
              <n-select v-model:value="extractColId" size="tiny" :options="extractScopeOptions"
                style="width:130px" :placeholder="t('kb.colAll')" />
              <n-button size="tiny" type="primary" :loading="extracting" @click="autoExtractFromDocs">
                ✦ {{ t('kb.autoExtractBtn') }}
              </n-button>
              <n-popover trigger="click" placement="bottom-end" style="width:420px">
                <template #trigger>
                  <n-button size="tiny" quaternary>{{ t('kb.viewContextCard') }}</n-button>
                </template>
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
                  <n-tag size="tiny" :bordered="false" :type="doctor.ok !== false ? 'success' : 'warning'">
                    {{ doctor.ok !== false ? t('kb.cardDoctorOk') : t('kb.cardDoctorWarn') }}
                    · {{ t('kb.cardDoctorStats', { ev: doctor.events || 0, ac: doctor.active || 0, pn: doctor.pinned || 0 }) }}
                  </n-tag>
                  <n-button size="tiny" secondary @click="copyContextCard">{{ t('kb.cardCopy') }}</n-button>
                </div>
                <pre class="fb-kb-card-preview mono">{{ cardInfo?.text || '' }}</pre>
              </n-popover>
            </n-space>
          </div>
          <div v-if="pinnedFacts.length" class="fb-kb-pin-chips">
            <div v-for="pf in pinnedFacts" :key="pf.fid" class="fb-kb-pin-chip" @click="openFactDetail(pf)">
              <span class="fb-kb-pin-topic">{{ pf.topic }}</span>
              <span class="fb-kb-pin-text">{{ pf.text }}</span>
            </div>
          </div>
          <div v-else class="fb-kb-pin-empty">{{ t('kb.activeMindEmpty') }}</div>
        </div>

        <!-- 2. 极简筛选与双态视图栏（生效中 | 常驻置顶 | 已归档  ×  关系图谱 | 列表） -->
        <div class="fb-kb-mind-bar">
          <div class="fb-kb-map-pills">
            <button v-for="p in filterPills" :key="p.key" type="button"
              class="fb-kb-pill-btn" :class="{ active: filterMode === p.key }"
              @click="filterMode = p.key">{{ p.label }}</button>
          </div>

          <n-space :size="8" align="center">
            <n-input v-model:value="searchQuery" size="small" clearable round
              :placeholder="t('kb.ledgerSearchPh')" style="width:200px"
              @keyup.enter="loadAll" @clear="loadAll" />
            <div class="fb-kb-view-toggle">
              <button type="button" class="fb-kb-pill-btn" :class="{ active: viewStyle === 'neural' }"
                @click="viewStyle = 'neural'">{{ t('kb.viewNeural') }}</button>
              <button type="button" class="fb-kb-pill-btn" :class="{ active: viewStyle === 'list' }"
                @click="viewStyle = 'list'">{{ t('kb.viewList') }}</button>
            </div>
            <n-button v-if="folders.length" size="small" quaternary @click="openExportModal">{{ t('kb.ledgerExportMd') }}</n-button>
            <n-popconfirm v-if="filterMode === 'archived' && visibleFacts.length > 0" placement="bottom-end" @positive-click="purgeArchivedFacts">
              <template #trigger>
                <n-button size="small" type="error" quaternary>{{ t('kb.purgeArchived') }}</n-button>
              </template>
              {{ t('kb.purgeArchivedConfirm') }}
            </n-popconfirm>
          </n-space>
        </div>

        <!-- 3. 主体：Obsidian 极简关系图谱（默认） / 列表 -->
        <KbNeuralGraph
          v-if="viewStyle === 'neural'"
          mode="doc"
          :nodes="filteredDocGraph.nodes"
          :edges="filteredDocGraph.edges"
          :search-query="searchQuery"
          :selected-id="selectedGraphId"
          :allow-linking="true"
          :empty-text="t('kb.mindEmptyDesc')"
          :empty-cta="t('kb.mindAddFirst')"
          :label-formatter="formatDocGraphLabel"
          @select-node="onSelectGraphNode"
          @open-doc="(p) => emit('open-doc', p)"
          @add-first="emit('add-fact')"
          @create-link="onCreateManualLink"
        />

        <div v-else-if="!visibleFacts.length" class="fb-kb-mind-empty">
          <n-empty :description="t('kb.mindEmptyDesc')">
            <template #extra>
              <n-button size="small" type="primary" secondary @click="emit('add-fact')">{{ t('kb.mindAddFirst') }}</n-button>
            </template>
          </n-empty>
        </div>

        <div v-else class="fb-kb-list-wrap">
          <div v-for="f in visibleFacts" :key="f.fid" class="fb-kb-fact-row"
            :class="{ 'is-dim': f.state !== 'active' }" @click="openFactDetail(f)">
            <div style="flex:1;min-width:0">
              <n-space :size="6" align="center" style="margin-bottom:4px">
                <n-tag size="tiny" :bordered="false">{{ f.topic || t('kb.defaultTopic') }}</n-tag>
                <n-tag v-if="f.pinned" size="tiny" :bordered="false" type="warning">★ {{ t('kb.factPinned') }}</n-tag>
              </n-space>
              <div style="font-size:13.5px;line-height:1.6">{{ f.text }}</div>
              <div v-if="f.quote" class="fb-kb-quote-mini">{{ f.quote }}</div>
            </div>
            <n-space :size="4" style="flex-shrink:0" @click.stop>
              <n-button size="tiny" quaternary @click="askAboutFact(f)">{{ t('kb.askAboutShort') }}</n-button>
              <n-button size="tiny" quaternary @click="togglePin(f)">
                {{ f.pinned ? t('kb.mapUnpin') : t('kb.mapPin') }}
              </n-button>
            </n-space>
          </div>
        </div>
      </n-spin>
    </div>

    <!-- 右侧滑出：极简详情与快捷操作抽屉（支持知识结论 & 文档节点） -->
    <n-drawer v-model:show="detailOpen" :width="420" placement="right" :mask-closable="true" :close-on-esc="true">
      <n-drawer-content v-if="detailKind === 'fact' && activeFact" :closable="true"
        body-content-style="display:flex;flex-direction:column;gap:12px;padding:16px 18px;min-height:100%">
        <template #header>
          <n-space :size="6" align="center">
            <n-tag size="tiny" round :bordered="false">{{ activeFact.topic || t('kb.defaultTopic') }}</n-tag>
            <n-tag v-if="activeFact.pinned" size="tiny" round :bordered="false" type="warning">★ {{ t('kb.factPinned') }}</n-tag>
            <n-tag v-if="activeFact.state !== 'active'" size="tiny" round :bordered="false" type="error">
              {{ activeFact.state === 'superseded' ? t('kb.stateSuperseded') : t('kb.stateDead') }}
            </n-tag>
          </n-space>
        </template>

        <template v-if="editing">
          <n-input v-model:value="editTopic" size="small" :placeholder="t('kb.factTopicPh')" />
          <n-input v-model:value="editText" type="textarea" :autosize="{ minRows: 4, maxRows: 10 }" />
          <n-space :size="8" justify="end">
            <n-button size="small" @click="editing = false">{{ t('kb.editCancel') }}</n-button>
            <n-button size="small" type="primary" :loading="savingEdit" @click="saveEdit">{{ t('kb.mapEditSave') }}</n-button>
          </n-space>
        </template>

        <template v-else>
          <div class="fb-kb-insp-body">{{ activeFact.text }}</div>

          <div class="fb-kb-insp-meta">
            <div><span>{{ t('kb.factTopic') }}</span><span>{{ activeFact.topic || t('kb.defaultTopic') }}</span></div>
            <div><span>{{ t('kb.inspUpdated') }}</span><span class="mono">{{ fmtDate(activeFact.updated_at) }}</span></div>
          </div>

          <div v-if="activeFact.quote" class="fb-kb-quote-box">
            <div style="font-size:11px;opacity:.6;margin-bottom:4px">{{ t('kb.mapQuote') }}</div>
            <div style="font-size:12.5px;line-height:1.6">{{ activeFact.quote }}</div>
          </div>

          <n-space vertical :size="8">
            <n-button size="small" type="primary" block @click="askAboutFact(activeFact)">
              {{ t('kb.askAboutBtn') }}
            </n-button>
            <n-button v-if="activeFact.src_path" size="small" secondary block
              @click="detailOpen = false; emit('open-doc', activeFact.src_path)">
              {{ t('kb.mapOpenSource') }} · {{ activeFact.src_path.split(/[\\/]/).pop() }}
            </n-button>
            <n-button v-if="activeFact.superseded_by" size="small" type="warning" secondary block
              @click="jumpToFid(activeFact.superseded_by)">
              {{ t('kb.mapJumpNew') }}
            </n-button>
          </n-space>

          <!-- 关联脉络（知识卡） -->
          <div class="fb-kb-conn-box">
            <div class="fb-kb-conn-hd">
              <span>{{ t('kb.connectionsTitle') }} ({{ currentConnections.length }})</span>
            </div>
            <div v-if="currentConnections.length" class="fb-kb-conn-list">
              <div
                v-for="conn in currentConnections"
                :key="conn.targetId"
                class="fb-kb-conn-item"
                @click="jumpToGraphNode(conn.node)"
              >
                <div class="fb-kb-conn-main">
                  <n-tag size="tiny" :bordered="false" :type="conn.node.kind === 'doc' ? 'success' : 'default'">
                    {{ nodeKindLabel(conn.node.kind) }}
                  </n-tag>
                  <span class="fb-kb-conn-title">{{ conn.node.label || conn.node.text || conn.targetId }}</span>
                </div>
                <div class="fb-kb-conn-side">
                  <n-tag size="tiny" :bordered="false" :type="conn.isManual ? 'primary' : 'default'">
                    {{ edgeKindLabel(conn.kind) }}
                  </n-tag>
                  <n-button
                    v-if="conn.isManual"
                    size="tiny"
                    quaternary
                    type="error"
                    :title="t('kb.linkRemoveTip')"
                    @click.stop="removeManualLink(conn.targetId)"
                  >×</n-button>
                </div>
              </div>
            </div>
            <div v-else class="fb-kb-conn-empty">{{ t('kb.connectionsEmpty') }}</div>
            <div class="fb-kb-conn-add">
              <n-select
                v-model:value="linkTargetId"
                size="small"
                filterable
                clearable
                :options="linkCandidateOptions"
                :placeholder="t('kb.linkSelectPh')"
                style="flex:1;min-width:0"
              />
              <n-button
                size="small"
                secondary
                type="primary"
                :disabled="!linkTargetId"
                :loading="linkingBusy"
                @click="addManualLinkFromDrawer"
              >＋ {{ t('kb.linkAddBtn') }}</n-button>
            </div>
          </div>

          <div class="fb-kb-insp-foot">
            <n-button size="small" secondary @click="togglePin(activeFact)">
              {{ activeFact.pinned ? t('kb.mapUnpin') : t('kb.mapPin') }}
            </n-button>
            <n-button size="small" secondary @click="editing = true">{{ t('kb.viewEdit') }}</n-button>
            <div class="fb-kb-insp-danger" style="display:flex;gap:6px;flex-wrap:wrap">
              <n-button v-if="activeFact.state !== 'active'" size="small" type="primary" secondary
                @click="toggleFactDead(activeFact)">{{ t('kb.mapRestore') }}</n-button>
              <n-button v-else size="small" type="warning" secondary
                @click="toggleFactDead(activeFact)">{{ t('kb.mapInvalidate') }}</n-button>
              <n-popconfirm placement="top-end" @positive-click="deleteFactPermanently(activeFact)">
                <template #trigger>
                  <n-button size="small" type="error" secondary>{{ t('kb.mapDeletePerm') }}</n-button>
                </template>
                {{ t('kb.mapDeletePermConfirm') }}
              </n-popconfirm>
            </div>
          </div>
        </template>
      </n-drawer-content>

      <n-drawer-content v-else-if="detailKind === 'doc' && activeDoc" :closable="true"
        body-content-style="display:flex;flex-direction:column;gap:12px;padding:16px 18px;min-height:100%">
        <template #header>
          <n-space :size="6" align="center">
            <n-tag size="tiny" round :bordered="false" type="success">{{ t('kb.mapLegendDoc') }}</n-tag>
            <span style="font-size:13.5px;font-weight:600;word-break:break-all">{{ activeDoc.label }}</span>
          </n-space>
        </template>

        <n-text depth="3" class="mono" style="font-size:11.5px;word-break:break-all">{{ activeDoc.path }}</n-text>

        <n-space vertical :size="8">
          <n-button size="small" type="primary" block @click="askAboutDoc(activeDoc)">
            {{ t('kb.askAboutBtn') }}
          </n-button>
          <n-button size="small" secondary block
            @click="detailOpen = false; emit('open-doc', activeDoc.path)">
            {{ t('kb.mapOpenSource') }}
          </n-button>
        </n-space>

        <!-- 关联脉络（文档节点） -->
        <div class="fb-kb-conn-box">
          <div class="fb-kb-conn-hd">
            <span>{{ t('kb.connectionsTitle') }} ({{ currentConnections.length }})</span>
          </div>
          <div v-if="currentConnections.length" class="fb-kb-conn-list">
            <div
              v-for="conn in currentConnections"
              :key="conn.targetId"
              class="fb-kb-conn-item"
              @click="jumpToGraphNode(conn.node)"
            >
              <div class="fb-kb-conn-main">
                <n-tag size="tiny" :bordered="false" :type="conn.node.kind === 'doc' ? 'success' : 'default'">
                  {{ nodeKindLabel(conn.node.kind) }}
                </n-tag>
                <span class="fb-kb-conn-title">{{ conn.node.label || conn.node.text || conn.targetId }}</span>
              </div>
              <div class="fb-kb-conn-side">
                <n-tag size="tiny" :bordered="false" :type="conn.isManual ? 'primary' : 'default'">
                  {{ edgeKindLabel(conn.kind) }}
                </n-tag>
                <n-button
                  v-if="conn.isManual"
                  size="tiny"
                  quaternary
                  type="error"
                  :title="t('kb.linkRemoveTip')"
                  @click.stop="removeManualLink(conn.targetId)"
                >×</n-button>
              </div>
            </div>
          </div>
          <div v-else class="fb-kb-conn-empty">{{ t('kb.connectionsEmpty') }}</div>
          <div class="fb-kb-conn-add">
            <n-select
              v-model:value="linkTargetId"
              size="small"
              filterable
              clearable
              :options="linkCandidateOptions"
              :placeholder="t('kb.linkSelectPh')"
              style="flex:1;min-width:0"
            />
            <n-button
              size="small"
              secondary
              type="primary"
              :disabled="!linkTargetId"
              :loading="linkingBusy"
              @click="addManualLinkFromDrawer"
            >＋ {{ t('kb.linkAddBtn') }}</n-button>
          </div>
        </div>

        <div v-if="activeDocFacts.length" style="display:flex;flex-direction:column;gap:8px;margin-top:4px">
          <n-text depth="3" style="font-size:12px">{{ t('kb.docLinkedFacts', { n: activeDocFacts.length }) }}</n-text>
          <div v-for="df in activeDocFacts" :key="df.fid" class="fb-kb-quote-box" style="cursor:pointer"
            @click="openFactDetail(df)">
            <div style="font-size:11.5px;opacity:.65;margin-bottom:2px">{{ df.topic || t('kb.defaultTopic') }}</div>
            <div style="font-size:12.5px;line-height:1.55">{{ df.text }}</div>
          </div>
        </div>
      </n-drawer-content>
    </n-drawer>

    <!-- 导出 Markdown 目录选择 -->
    <n-modal v-model:show="exportModal" preset="card" style="width:420px" :title="t('kb.ledgerExportMd')"
      :mask-closable="true" :close-on-esc="true">
      <n-select v-model:value="exportFolderId" :options="folderOptions" :placeholder="t('kb.newNoteFolder')" />
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="exportModal = false">{{ t('kb.editCancel') }}</n-button>
          <n-button size="small" type="primary" :loading="exporting" @click="confirmExport">{{ t('kb.editConfirm') }}</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.fb-kb-conn-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
  background: color-mix(in srgb, var(--fb-body-bg, #f4f6f4) 40%, var(--fb-card-bg, #ffffff));
}

.fb-kb-conn-hd {
  font-size: 12px;
  font-weight: 600;
  opacity: 0.78;
}

.fb-kb-conn-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
}

.fb-kb-conn-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 8px;
  cursor: pointer;
  background: var(--fb-card-bg, #ffffff);
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.06));
  transition: border-color 0.15s ease;
}

.fb-kb-conn-item:hover {
  border-color: var(--fb-accent, #0e9f6e);
}

.fb-kb-conn-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}

.fb-kb-conn-title {
  font-size: 12.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.fb-kb-conn-side {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.fb-kb-conn-empty {
  font-size: 12px;
  opacity: 0.55;
  padding: 2px 0;
}

.fb-kb-conn-add {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 2px;
}
</style>

<script setup>
import { ref, computed, h, nextTick, onMounted, onUnmounted, onActivated } from 'vue'
import {
  NButton, NSpace, NInput, NText, NTag, NDataTable, NProgress,
  NEmpty, NAlert, NList, NListItem, NModal, NSelect, NCheckbox,
  NCollapse, NCollapseItem, useMessage,
} from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api, on } from '../lib/bridge'
import KbWorkbench from '../components/kb/KbWorkbench.vue'
import KbMindWall from '../components/kb/KbMindWall.vue'

const message = useMessage()
const { t } = useI18n()

const mode = ref('workbench') // workbench | mind
const workbenchRef = ref(null)
const mindWallRef = ref(null)
const pendingDocPath = ref('')

const folders = ref([])
const foldersLoading = ref(false)
const collections = ref([])
const tags = ref([])
const overview = ref(null)
const embedDrift = ref({ current: '', drifted: 0, models: [] })

const docStats = computed(() => overview.value?.doctor || {})

async function loadFolders() {
  foldersLoading.value = true
  try { folders.value = (await api('kb_folders')).folders || [] }
  catch (e) { message.error(String(e)) }
  foldersLoading.value = false
}

async function loadMeta() {
  const [colRes, tagRes, ovRes, drRes] = await Promise.all([
    api('kb_collections').catch(() => ({ collections: [] })),
    api('list_tags').catch(() => ({ tags: [] })),
    api('kb_overview', null).catch(() => null),
    api('kb_embed_drift').catch(() => ({ drifted: 0 })),
  ])
  collections.value = colRes?.collections || []
  tags.value = tagRes?.tags || []
  if (ovRes) overview.value = ovRes
  if (drRes) embedDrift.value = drRes
}

async function refreshAll() {
  await Promise.all([loadFolders(), loadMeta()])
}

// ---------- 知识源管理弹窗与索引进度 ----------
const sourcesModal = ref(false)
const indexing = ref({})
const failModal = ref(false)
const failItems = ref([])
const failFolder = ref(null)
const retryingFail = ref(false)

async function addFolder() {
  const p = await api('pick_folder')
  if (!p) return
  const added = await api('kb_add_folder', p)
  message.success(t('kb.msgAddedAutoIdx'))
  await refreshAll()
  if (added?.id) {
    await startIndex(added.id)
  }
}

async function removeFolder(id) {
  const f = folders.value.find((x) => x.id === id)
  if (f && f.source === 'auto') { message.warning(t('kb.msgAuto')); return }
  await api('kb_remove_folder', id)
  await refreshAll()
}

async function startIndex(id) {
  const r = await api('kb_index', id)
  if (r.started) indexing.value[id] = { stage: 'scan', i: 0, n: 0, detail: '' }
}

async function cancelIndex(id) {
  const r = await api('kb_index_cancel', id)
  if (!r.ok) message.warning(r.error || t('kb.msgCancelFail'))
  else message.info(t('kb.msgCancelling'))
}

async function openFailed(f) {
  failFolder.value = f
  failItems.value = []
  try {
    const r = await api('kb_failed_files', f.id)
    failItems.value = r.items || []
    failModal.value = true
  } catch (e) { message.error(String(e)) }
}

async function retryFailedFiles() {
  if (!failFolder.value) return
  retryingFail.value = true
  try {
    const r = await api('kb_retry_failed', failFolder.value.id)
    if (r?.ok) {
      message.success(t('kb.retryDone', { ok: r.succeeded || 0, fail: r.failed || 0 }))
      const refreshed = await api('kb_failed_files', failFolder.value.id)
      failItems.value = refreshed.items || []
      await refreshAll()
    } else message.warning(r?.error || 'Error')
  } catch (e) { message.error(String(e)) }
  retryingFail.value = false
}

function fmtEta(s) {
  if (!s || s < 0) return ''
  if (s < 60) return t('kb.sec', { s })
  const m = Math.floor(s / 60), r = s % 60
  if (m < 60) return r ? t('kb.min', { m, r }) : t('kb.minOnly', { m })
  return t('kb.hour', { h: Math.floor(m / 60), m: m % 60 })
}
function kbPct(id) { const p = indexing.value[id]; return p?.n ? Math.round((p.i / p.n) * 100) : 0 }
function kbStageText(id) {
  const stage = indexing.value[id]?.stage
  return ({ scan: t('kb.stage.scan'), parse: t('kb.stage.parse'), done: t('kb.stage.done') })[stage] || ''
}

function renderFolderActions(r, idx) {
  return h(NSpace, null, {
    default: () => [
      h(NButton, { size: 'small', type: 'primary', secondary: true, onClick: () => startIndex(r.id), loading: !!idx }, { default: () => t('kb.btnIndex') }),
      h(NButton, { size: 'small', onClick: () => api('open_path', r.path) }, { default: () => t('kb.btnOpen') }),
      h(NButton, { size: 'small', type: 'error', ghost: true, onClick: () => removeFolder(r.id) }, { default: () => t('kb.btnRemove') }),
    ],
  })
}

const folderColumns = computed(() => [
  {
    title: t('kb.colPath'), key: 'path', ellipsis: { tooltip: true },
    render: (r) => h('span', null, [
      r.source === 'auto' ? h(NTag, { size: 'tiny', type: 'info', bordered: false, style: 'margin-right:6px' }, { default: () => t('kb.auto') }) : null,
      r.path,
    ]),
  },
  { title: t('kb.colFiles'), key: 'n_files', width: 70 },
  {
    title: t('kb.colFailed'), key: 'n_failed', width: 80,
    render: (r) => r.n_failed > 0
      ? h(NButton, { size: 'tiny', type: 'warning', text: true, onClick: () => openFailed(r) }, { default: () => t('kb.failedN', { n: r.n_failed }) })
      : h('span', { style: 'opacity:.45' }, '—'),
  },
  { title: t('kb.colChunks'), key: 'n_chunks', width: 70 },
  {
    title: t('kb.colLast'), key: 'last_index_at', width: 150,
    render: (r) => r.last_index_at ? new Date(r.last_index_at * 1000).toLocaleString() : t('kb.neverIndexed'),
  },
  { title: t('kb.colActions'), key: 'actions', width: 220, render: (r) => renderFolderActions(r, indexing.value[r.id]) },
])

// ---------- 快捷「+ 记一条」轻量弹窗 ----------
const addFactModal = ref(false)
const factText = ref('')
const factTopic = ref('')
const factTier = ref('note')
const factPinned = ref(false)
const factQuote = ref('')
const factSrcPath = ref('')
const factLocator = ref('')
const addingFact = ref(false)

const tierOptions = computed(() => [
  { label: t('kb.tierCore'), value: 'core' },
  { label: t('kb.tierNote'), value: 'note' },
  { label: t('kb.tierTemp'), value: 'temp' },
])

function openAddFactModal(srcPath = '') {
  factText.value = ''
  factTopic.value = ''
  factTier.value = 'note'
  factPinned.value = false
  factQuote.value = ''
  factSrcPath.value = typeof srcPath === 'string' ? srcPath : ''
  factLocator.value = ''
  addFactModal.value = true
}

async function submitAddFact() {
  if (!factText.value.trim()) return
  addingFact.value = true
  try {
    const r = await api(
      'kb_fact_add', factText.value.trim(), factTopic.value.trim() || t('kb.defaultTopic'),
      factTier.value, factQuote.value.trim(), factSrcPath.value.trim(),
      factLocator.value.trim(), factPinned.value, '',
    )
    if (r?.ok) {
      message.success(t('kb.mapSaved'))
      addFactModal.value = false
      await refreshAll()
      mindWallRef.value?.loadAll?.()
    } else message.warning(r?.error || 'Error')
  } catch (e) { message.error(String(e)) }
  addingFact.value = false
}

function handleOpenDoc(path) {
  if (!path) return
  pendingDocPath.value = path
  mode.value = 'workbench'
  nextTick(() => workbenchRef.value?.openDoc(path))
}

function handleAskAbout(payload) {
  mode.value = 'workbench'
  nextTick(() => workbenchRef.value?.focusAskScope(payload))
}

const offs = []
onMounted(() => {
  offs.push(on('kb_index_start', (p) => { indexing.value[p.folder_id] = { stage: 'scan', i: 0, n: 0, detail: '' } }))
  offs.push(on('kb_index_progress', (p) => { indexing.value[p.folder_id] = p }))
  offs.push(on('kb_index_done', (p) => {
    delete indexing.value[p.folder_id]
    const r = p.result
    if (r && r.cancelled) message.info(t('kb.msgStopped', { a: r.indexed, f: r.failed }))
    else if (r && !r.error) message.success(t('kb.msgDone', { a: r.indexed, s: r.skipped, r: r.removed, f: r.failed }))
    refreshAll()
    mindWallRef.value?.loadAll?.()
  }))
  offs.push(on('kb_index_error', (e) => { indexing.value = {}; message.error(String(e)) }))
  refreshAll()
})
onUnmounted(() => offs.forEach((f) => f()))
onActivated(() => refreshAll())
</script>

<template>
  <div class="fb-page fb-kb-page">
    <!-- 极简顶栏：居中三段模式切换 + 右侧 2 个克制入口 -->
    <div class="fb-kb-topbar">
      <div class="fb-kb-top-left">
        <span class="fb-kb-brand">{{ t('nav.knowledge') }}</span>
      </div>

      <div class="fb-kb-seg">
        <button type="button" class="fb-kb-seg-btn" :class="{ active: mode === 'workbench' }"
          @click="mode = 'workbench'">{{ t('kb.modeWorkbench') }}</button>
        <button type="button" class="fb-kb-seg-btn" :class="{ active: mode === 'mind' }"
          @click="mode = 'mind'">{{ t('kb.modeMind') }}</button>
      </div>

      <div class="fb-kb-top-right">
        <n-button size="small" type="primary" secondary @click="openAddFactModal('')">{{ t('kb.btnAddFact') }}</n-button>
        <n-button size="small" quaternary @click="sourcesModal = true">{{ t('kb.btnSources') }}</n-button>
      </div>
    </div>

    <!-- 向量模型漂移提醒（仅漂移时出现） -->
    <n-alert v-if="embedDrift.drifted > 0" type="warning" :bordered="false" style="margin-bottom:8px;flex-shrink:0">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
        <span>{{ t('kb.driftWarn', { n: embedDrift.drifted, cur: embedDrift.current }) }}</span>
        <n-button size="tiny" type="warning" secondary @click="sourcesModal = true">{{ t('kb.driftReindex') }}</n-button>
      </div>
    </n-alert>

    <!-- 后台索引进度条（仅索引中出现） -->
    <template v-for="f in folders" :key="'bar-' + f.id">
      <div v-if="indexing[f.id]" class="fb-scanbar" style="margin-bottom:8px;flex-shrink:0">
        <div class="fb-scanbar-row">
          <span class="fb-scanbar-dot"></span>
          <span class="fb-scanbar-stage">{{ kbStageText(f.id) }}</span>
          <span class="fb-scanbar-detail mono">{{ indexing[f.id].detail }}</span>
          <span class="fb-scanbar-num mono">
            {{ indexing[f.id].i }}/{{ indexing[f.id].n }} · {{ kbPct(f.id) }}%
            <template v-if="indexing[f.id].eta"> · {{ t('kb.eta', { v: fmtEta(indexing[f.id].eta) }) }}</template>
          </span>
          <n-button size="tiny" quaternary type="error" @click="cancelIndex(f.id)">{{ t('kb.cancel') }}</n-button>
        </div>
        <n-progress type="line" :percentage="kbPct(f.id)" :show-indicator="false" :height="5" :border-radius="3" processing />
      </div>
    </template>

    <!-- 主舞台：问答研读 | 识海记忆 -->
    <div style="flex:1;min-height:0;display:flex;flex-direction:column">
      <KbWorkbench v-show="mode === 'workbench'" ref="workbenchRef"
        :folders="folders" :collections="collections" :tags="tags" :initial-doc-path="pendingDocPath"
        @refresh="refreshAll" @open-sources="sourcesModal = true"
        @open-starmap="mode = 'mind'" @add-fact-for="openAddFactModal" />

      <KbMindWall v-if="mode === 'mind'" ref="mindWallRef" :folders="folders" :collections="collections"
        @open-doc="handleOpenDoc" @ask-about="handleAskAbout" @refresh="refreshAll" @add-fact="openAddFactModal('')" />
    </div>

    <!-- 弹窗：知识源管理 -->
    <n-modal v-model:show="sourcesModal" preset="card" style="width:740px" :title="t('kb.tabSources')"
      :mask-closable="true" :close-on-esc="true">
      <n-space vertical size="large">
        <div class="fb-kb-safe-note">{{ t('kb.sourcesSafeNote') }}</div>
        <n-space align="center">
          <n-button type="primary" @click="addFolder">{{ t('kb.addFolder') }}</n-button>
          <n-text depth="3">{{ t('kb.support') }}</n-text>
        </n-space>
        <n-data-table v-if="folders.length" :columns="folderColumns" :data="folders" size="small" :loading="foldersLoading" />
        <n-empty v-else :description="t('kb.emptyFolders')" />
      </n-space>
    </n-modal>

    <!-- 弹窗：失败文件与重试 -->
    <n-modal v-model:show="failModal" preset="card" style="width:640px" :title="t('kb.failTitle', { n: failItems.length })"
      :mask-closable="true" :close-on-esc="true">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:8px">
        <n-text depth="3" style="font-size:12.5px">{{ t('kb.failHint') }}</n-text>
        <n-button v-if="failItems.length" size="small" type="primary" secondary :loading="retryingFail"
          @click="retryFailedFiles">{{ t('kb.retryFailed') }}</n-button>
      </div>
      <n-list v-if="failItems.length" style="max-height:52vh;overflow:auto">
        <n-list-item v-for="it in failItems" :key="it.path">
          <n-space vertical size="small" style="width:100%">
            <n-text style="font-size:12.5px;word-break:break-all">{{ it.path }}</n-text>
            <n-text v-if="it.err" type="warning" style="font-size:11.5px">{{ t('kb.errReason') }}: {{ it.err }}</n-text>
            <n-button size="tiny" secondary @click="api('open_path', it.path)">{{ t('kb.btnOpen') }}</n-button>
          </n-space>
        </n-list-item>
      </n-list>
      <n-empty v-else :description="t('kb.noFail')" style="margin:16px 0" />
    </n-modal>

    <!-- 弹窗：+ 记一条（进阶出处折叠，不压迫视觉） -->
    <n-modal v-model:show="addFactModal" preset="card" style="width:480px" :title="t('kb.btnAddFact')"
      :mask-closable="true" :close-on-esc="true">
      <n-space vertical :size="10">
        <n-input v-model:value="factText" type="textarea" :autosize="{ minRows: 3, maxRows: 6 }"
          :placeholder="t('kb.factTextPh')" />
        <n-space :size="8" align="center">
          <n-input v-model:value="factTopic" size="small" :placeholder="t('kb.factTopicPh')" style="width:165px" />
          <n-select v-model:value="factTier" size="small" :options="tierOptions" style="width:120px" />
          <n-checkbox v-model:checked="factPinned">{{ t('kb.factPinned') }}</n-checkbox>
        </n-space>
        <n-collapse>
          <n-collapse-item name="meta" :title="t('kb.factExtraOpt')">
            <n-space vertical :size="8">
              <n-input v-model:value="factQuote" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }"
                :placeholder="t('kb.factQuoteLabel')" />
              <n-input v-model:value="factSrcPath" size="small" :placeholder="t('kb.factSrcPh')" />
              <n-input v-model:value="factLocator" size="small" :placeholder="t('kb.factLocatorPh')" />
            </n-space>
          </n-collapse-item>
        </n-collapse>
      </n-space>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="addFactModal = false">{{ t('kb.editCancel') }}</n-button>
          <n-button size="small" type="primary" :loading="addingFact" @click="submitAddFact">{{ t('kb.editConfirm') }}</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

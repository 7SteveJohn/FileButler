<script setup>
import { ref, computed, h, onMounted } from 'vue'
import {
  NButton, NSpace, NText, NTag, NDataTable, NModal, NList, NListItem,
  NEmpty, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'
import { fmtSize, fmtTime } from './format'

defineProps({
  mode: { type: String, required: true }, // 'quarantine' | 'history'
})
const emit = defineEmits(['counts-change'])

const message = useMessage()
const { t } = useI18n()

// ---------- 操作历史 ----------
const history = ref([])
const batchOps = ref(null)
const showBatchOps = ref(false)

// ---------- 待清理隔离区 ----------
const quarantine = ref(null)
const quarLoading = ref(false)
const quarPurging = ref(false)
const quarChecked = ref([])

function emitCounts() {
  emit('counts-change', {
    quarantine: quarantine.value?.items?.length || 0,
    history: history.value?.length || 0,
  })
}

async function loadHistory() {
  try {
    const r = await api('history')
    history.value = r.batches || []
    emitCounts()
  } catch (e) { /* 忽略 */ }
}

async function loadQuarantine() {
  quarLoading.value = true
  try {
    quarantine.value = await api('quarantine_status')
    quarChecked.value = []
    emitCounts()
  } catch (e) { /* 忽略 */ }
  quarLoading.value = false
}

function refreshAll() {
  loadHistory()
  loadQuarantine()
}

async function undo(batchId) {
  const r = await api('undo_batch', batchId)
  if (r.failed) message.warning(t('org.msgUndoPartial', { done: r.undone, fail: r.failed }))
  else if (r.recycle_bin) message.info(t('org.msgUndone', { done: r.undone, bin: r.recycle_bin }))
  else if (!r.undone) message.info(t('org.msgUndoNone'))
  else message.success(t('org.msgUndoneAll', { n: r.undone }))
  refreshAll()
}

async function redo(batchId) {
  const r = await api('redo_batch', batchId)
  if (r.failed === 0) message.success(t('org.msgRedone', { n: r.redone }))
  else message.warning(t('org.msgRedoPartial', { done: r.redone, fail: r.failed }))
  refreshAll()
}

async function showOps(batchId) {
  const r = await api('batch_operations', batchId)
  batchOps.value = r.ops
  showBatchOps.value = true
}

const batchOpColumns = computed(() => [
  { title: t('org.colTime'), key: 'ts', width: 160, render: (r) => fmtTime(r.ts) },
  { title: t('org.colSrc'), key: 'src', ellipsis: true, render: (r) => h('span', { class: 'mono', title: r.src }, r.src) },
  { title: t('org.colNewPath'), key: 'dst', ellipsis: true, render: (r) => h('span', { class: 'mono', title: r.dst }, r.dst) },
])

const quarColumns = computed(() => [
  { type: 'selection' },
  {
    title: t('org.quarColBatch'),
    key: 'name',
    width: 180,
    render: (r) => h('span', {
      class: 'mono',
      style: 'cursor:pointer;color:#5a9cf8',
      title: r.path,
      onClick: () => api('open_path', r.path),
    }, r.name),
  },
  { title: t('org.quarColFiles'), key: 'files', width: 100 },
  { title: t('org.quarColSize'), key: 'size', width: 120, render: (r) => fmtSize(r.size) },
  { title: t('org.colMtime'), key: 'mtime', width: 180, render: (r) => fmtTime(r.mtime) },
  {
    title: '',
    key: 'ops',
    width: 90,
    render: (r) => h(NButton, {
      size: 'tiny',
      quaternary: true,
      onClick: () => api('open_path', r.path),
    }, { default: () => t('org.open') }),
  },
])

function openQuarDir() {
  if (quarantine.value?.dir) api('open_path', quarantine.value.dir)
}

async function purgeQuarantineSelected() {
  if (!quarChecked.value.length) return
  if (!window.confirm(t('org.quarConfirmSel', { n: quarChecked.value.length }))) return
  quarPurging.value = true
  try {
    const r = await api('quarantine_purge', JSON.parse(JSON.stringify(quarChecked.value)))
    message.success(t('org.quarPurged', { n: r.purged || 0, size: fmtSize(r.freed_bytes || 0) }))
    refreshAll()
  } catch (e) { message.error(String(e)) }
  quarPurging.value = false
}

async function purgeQuarantineAll() {
  const items = quarantine.value?.items || []
  if (!items.length) return
  if (!window.confirm(t('org.quarConfirmAll', {
    n: items.length,
    size: fmtSize(quarantine.value?.total_size || 0),
  }))) return
  quarPurging.value = true
  try {
    const r = await api('quarantine_purge', null)
    message.success(t('org.quarPurged', { n: r.purged || 0, size: fmtSize(r.freed_bytes || 0) }))
    refreshAll()
  } catch (e) { message.error(String(e)) }
  quarPurging.value = false
}

onMounted(refreshAll)
defineExpose({ refreshAll })
</script>

<template>
  <!-- 操作历史 -->
  <div v-show="mode === 'history'" class="fb-org-stack">
    <n-list v-if="history.length" bordered>
      <n-list-item v-for="b in history" :key="b.batch_id">
        <n-space justify="space-between" align="center" style="width:100%">
          <n-space align="center">
            <n-tag :type="b.undone_n > 0 ? 'default' : 'info'" size="small">
              {{ b.undone_n > 0 ? t('org.undone') : t('org.executed') }}
            </n-tag>
            <n-text>{{ fmtTime(b.ts) }}</n-text>
            <n-text depth="3">{{ t('org.opsN', { n: b.n, id: b.batch_id }) }}</n-text>
          </n-space>
          <n-space>
            <n-button size="small" @click="showOps(b.batch_id)">{{ t('org.viewDetail') }}</n-button>
            <n-button v-if="!b.undone_n" size="small" type="warning" ghost @click="undo(b.batch_id)">{{ t('org.undoBatch') }}</n-button>
            <n-button v-else size="small" type="info" ghost @click="redo(b.batch_id)">{{ t('org.redoBatch') }}</n-button>
          </n-space>
        </n-space>
      </n-list-item>
    </n-list>
    <n-empty v-else :description="t('org.noHistory')" style="padding:48px 0" />
  </div>

  <!-- 待清理区 -->
  <div v-show="mode === 'quarantine'" class="fb-org-stack">
    <n-text depth="3" style="font-size:12.5px">{{ t('org.quarHint') }}</n-text>
    <div class="fb-org-row">
      <n-button size="small" :loading="quarLoading" @click="loadQuarantine">{{ t('org.quarRefresh') }}</n-button>
      <n-button v-if="quarantine?.dir && quarantine?.items?.length" size="small" @click="openQuarDir">
        {{ t('org.quarOpenDir') }}
      </n-button>
      <template v-if="quarantine?.items?.length">
        <n-button size="small" type="warning" ghost :loading="quarPurging"
          :disabled="!quarChecked.length" @click="purgeQuarantineSelected">
          {{ t('org.quarPurgeSel', { n: quarChecked.length }) }}
        </n-button>
        <n-button size="small" type="error" ghost :loading="quarPurging" @click="purgeQuarantineAll">
          {{ t('org.quarPurgeAll') }}
        </n-button>
        <n-text depth="3" style="font-size:12px">
          {{ t('org.quarStat', {
            n: quarantine.items.length,
            files: quarantine.total_files,
            size: fmtSize(quarantine.total_size),
          }) }}
        </n-text>
      </template>
    </div>
    <n-data-table v-if="quarantine?.items?.length"
      v-model:checked-row-keys="quarChecked"
      :columns="quarColumns" :data="quarantine.items"
      size="small" :row-key="(r) => r.name" />
    <n-empty v-else-if="!quarLoading" :description="t('org.quarEmpty')" style="padding:48px 0" />
  </div>

  <n-modal v-model:show="showBatchOps" preset="card" :title="t('org.batchDetail')" style="width:860px"
    :mask-closable="true" :close-on-esc="true">
    <n-data-table :columns="batchOpColumns" :data="batchOps" :max-height="480" size="small" />
  </n-modal>
</template>

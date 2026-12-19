<script setup>
import { ref, computed, h } from 'vue'
import {
  NButton, NSpace, NText, NTag, NDataTable, NSelect, NList, NListItem,
  NEmpty, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { catLabel } from '../../lib/i18n'
import { useI18n } from 'vue-i18n'
import { fmtSize, fmtTime } from './format'

defineProps({
  mode: { type: String, required: true }, // 'bigfiles' | 'conflicts' | 'emptydirs'
})

const message = useMessage()
const { t } = useI18n()

// ---------- 大文件清理 ----------
const bigFiles = ref(null)
const bigRunning = ref(false)
const bigChecked = ref([])
const bigMinSize = ref('1gb')
const bigSizeOptions = computed(() => [
  { label: '> 1 GB', value: '1gb' },
  { label: '> 500 MB', value: '500mb' },
  { label: '> 100 MB', value: '100mb' },
  { label: '> 10 MB', value: '10mb' },
  { label: t('org.unlimited'), value: '' },
])

async function findBigFiles() {
  bigRunning.value = true
  bigChecked.value = []
  try {
    const q = bigMinSize.value ? `size:>${bigMinSize.value}` : null
    const r = await api('browse_files', q, null, null, 0, 300, 'size', 'desc')
    bigFiles.value = r.items
    if (!r.items.length) message.info(t('org.msgBigNone'))
  } catch (e) { message.error(String(e)) }
  bigRunning.value = false
}

const bigWaste = computed(() => (bigFiles.value || [])
  .filter((f) => bigChecked.value.includes(f.path))
  .reduce((s, f) => s + (f.size || 0), 0))

const bigColumns = computed(() => [
  { type: 'selection' },
  { title: t('org.colSize'), key: 'size', width: 100, render: (r) => h('b', null, fmtSize(r.size)) },
  { title: t('org.colName'), key: 'name', ellipsis: true, render: (r) => h('span', { title: r.name }, r.name) },
  {
    title: t('org.colCategory'),
    key: 'category',
    width: 90,
    render: (r) => h(NTag, { size: 'small', bordered: false }, { default: () => catLabel(r.category) }),
  },
  { title: t('org.colMtime'), key: 'mtime', width: 160, render: (r) => fmtTime(r.mtime) },
  {
    title: t('org.colPath'),
    key: 'path',
    ellipsis: true,
    render: (r) => h('span', {
      class: 'mono',
      style: 'cursor:pointer',
      title: r.path,
      onClick: () => api('open_path', r.path),
    }, r.path),
  },
])

async function trashBigFiles() {
  const paths = (bigFiles.value || []).filter((f) => bigChecked.value.includes(f.path)).map((f) => f.path)
  if (!paths.length) return message.warning(t('org.msgNeedBig'))
  if (!window.confirm(t('org.confirmBig', { n: paths.length, size: fmtSize(bigWaste.value) }))) return
  const r = await api('trash_files', JSON.parse(JSON.stringify(paths)))
  const okN = r.results.filter((x) => x.ok).length
  message.success(t('org.msgTrashed', { ok: okN, all: paths.length }))
  findBigFiles()
}

// ---------- 冲突副本 ----------
const conflicts = ref(null)
const conflictsRunning = ref(false)
const conflictChecked = ref([])

async function findConflicts() {
  conflictsRunning.value = true
  conflictChecked.value = []
  try {
    conflicts.value = (await api('find_conflict_files')).items
    if (!conflicts.value.length) message.info(t('org.msgConflictNone'))
  } catch (e) { message.error(String(e)) }
  conflictsRunning.value = false
}

const conflictColumns = computed(() => [
  { type: 'selection' },
  {
    title: t('org.colReason'),
    key: 'reason',
    width: 110,
    render: (r) => h(NTag, {
      size: 'small',
      type: r.reason === '同步冲突' ? 'error' : 'warning',
      bordered: false,
    }, { default: () => (r.reason === '同步冲突' ? t('org.reasonSync') : t('org.reasonCopy')) }),
  },
  {
    title: t('org.colName'),
    key: 'name',
    ellipsis: true,
    render: (r) => h('span', { title: r.path }, r.path.split(/[\\/]/).pop()),
  },
  { title: t('org.colSize'), key: 'size', width: 100, render: (r) => fmtSize(r.size) },
  { title: t('org.colMtime'), key: 'mtime', width: 160, render: (r) => fmtTime(r.mtime) },
  {
    title: t('org.colRelated'),
    key: 'related',
    ellipsis: true,
    render: (r) => (r.related
      ? h('span', { class: 'mono', title: r.related }, r.related)
      : h('span', { style: 'opacity:.4' }, '-')),
  },
])

async function trashConflicts() {
  const paths = (conflicts.value || []).filter((f) => conflictChecked.value.includes(f.path)).map((f) => f.path)
  if (!paths.length) return message.warning(t('org.msgNeedConflict'))
  if (!window.confirm(t('org.confirmConflict', { n: paths.length }))) return
  const r = await api('trash_files', JSON.parse(JSON.stringify(paths)))
  const okN = r.results.filter((x) => x.ok).length
  message.success(t('org.msgTrashed', { ok: okN, all: paths.length }))
  findConflicts()
}

// ---------- 空文件夹 ----------
const emptyDirs = ref([])
const loadingDirs = ref(false)
const cleaningDirs = ref(false)
const scanned = ref(false)

async function loadEmptyDirs() {
  loadingDirs.value = true
  scanned.value = false
  try {
    const r = await api('list_empty_dirs')
    emptyDirs.value = r.dirs || []
    scanned.value = true
  } catch (e) { message.error(String(e)) }
  loadingDirs.value = false
}

async function cleanEmptyDirs() {
  if (!window.confirm(t('org.confirmEmpty', { n: emptyDirs.value.length }))) return
  cleaningDirs.value = true
  const r = await api('trash_empty_dirs', JSON.parse(JSON.stringify(emptyDirs.value)))
  const okN = r.results.filter((x) => x.ok).length
  message.success(t('org.msgEmptyTrashed', { ok: okN, all: r.results.length }))
  cleaningDirs.value = false
  loadEmptyDirs()
}

function openDir(d) { api('open_path', d) }
</script>

<template>
  <!-- 大文件清理 -->
  <div v-show="mode === 'bigfiles'" class="fb-org-stack">
    <div class="fb-org-row">
      <n-select v-model:value="bigMinSize" :options="bigSizeOptions" size="small" style="width:130px" />
      <n-button type="primary" :loading="bigRunning" @click="findBigFiles">{{ t('org.findBig') }}</n-button>
      <n-text depth="3" style="font-size:12px">{{ t('org.bigHint') }}</n-text>
    </div>
    <template v-if="bigFiles && bigFiles.length">
      <div class="fb-org-row">
        <n-text>{{ t('org.canFree', { size: fmtSize(bigWaste) }) }}</n-text>
        <n-button size="small" @click="bigChecked = bigFiles.map((f) => f.path)">{{ t('org.selectAll') }}</n-button>
        <n-button size="small" @click="bigChecked = []">{{ t('org.clearAll') }}</n-button>
        <n-button size="small" type="error" ghost :disabled="!bigChecked.length" @click="trashBigFiles">
          {{ t('org.trashN', { n: bigChecked.length }) }}
        </n-button>
      </div>
      <n-data-table v-model:checked-row-keys="bigChecked" :columns="bigColumns"
        :data="bigFiles" size="small" :row-key="(r) => r.path" />
    </template>
    <n-empty v-else-if="!bigRunning && bigFiles" :description="t('org.noBig')" style="padding:48px 0" />
    <n-empty v-else-if="!bigRunning" :description="t('org.clickFindBig')" style="padding:48px 0" />
  </div>

  <!-- 冲突副本 -->
  <div v-show="mode === 'conflicts'" class="fb-org-stack">
    <div class="fb-org-row">
      <n-button type="primary" :loading="conflictsRunning" @click="findConflicts">{{ t('org.detectConflict') }}</n-button>
      <n-text depth="3" style="font-size:12px">{{ t('org.conflictHint') }}</n-text>
    </div>
    <template v-if="conflicts && conflicts.length">
      <div class="fb-org-row">
        <n-text>{{ t('org.conflictSum', { n: conflicts.length, c: conflictChecked.length }) }}</n-text>
        <n-button size="small" @click="conflictChecked = conflicts.map((f) => f.path)">{{ t('org.selectAll') }}</n-button>
        <n-button size="small" @click="conflictChecked = []">{{ t('org.clearAll') }}</n-button>
        <n-button size="small" type="error" ghost :disabled="!conflictChecked.length" @click="trashConflicts">
          {{ t('org.trashN', { n: conflictChecked.length }) }}
        </n-button>
      </div>
      <n-data-table v-model:checked-row-keys="conflictChecked" :columns="conflictColumns"
        :data="conflicts" size="small" :row-key="(r) => r.path" />
    </template>
    <n-empty v-else-if="!conflictsRunning && conflicts" :description="t('org.noConflict')" style="padding:48px 0" />
    <n-empty v-else-if="!conflictsRunning" :description="t('org.clickDetectConflict')" style="padding:48px 0" />
  </div>

  <!-- 空文件夹 -->
  <div v-show="mode === 'emptydirs'" class="fb-org-stack">
    <div class="fb-org-row">
      <n-button size="small" type="primary" ghost :loading="loadingDirs" @click="loadEmptyDirs">
        {{ t('org.scanEmpty') }}
      </n-button>
      <n-button v-if="emptyDirs.length" size="small" type="error" ghost
        :loading="cleaningDirs" @click="cleanEmptyDirs">
        {{ t('org.trashEmpty', { n: emptyDirs.length }) }}
      </n-button>
      <n-text depth="3" style="font-size:12px">{{ t('org.emptyHint') }}</n-text>
    </div>
    <n-list v-if="emptyDirs.length" bordered>
      <n-list-item v-for="d in emptyDirs" :key="d">
        <n-space justify="space-between" align="center" style="width:100%">
          <n-text class="mono" style="font-size:12px">{{ d }}</n-text>
          <n-button size="tiny" quaternary @click="openDir(d)">{{ t('org.open') }}</n-button>
        </n-space>
      </n-list-item>
    </n-list>
    <n-empty v-else-if="scanned" :description="t('org.noEmpty')" style="padding:48px 0" />
  </div>
</template>

<script setup>
import { ref, computed, onMounted, h } from 'vue'
import {
  NSpace, NCard, NButton, NText, NTag, NDataTable, NList, NListItem,
  NInput, NModal, NSelect, useMessage,
} from 'naive-ui'
import { api, isTauri, usnServiceStatus, usnServiceControl } from '../../lib/bridge'
import { catLabel, subLabel } from '../../lib/i18n'
import { useI18n } from 'vue-i18n'

const message = useMessage()
const { t } = useI18n()

// ---------- 自动扫描监控目录 ----------
const watchRoots = ref([])
const rescanning = ref(false)

const rootColumns = computed(() => [
  { title: t('settings.colDir'), key: 'path', ellipsis: true, render: (r) => h('span', { title: r.path }, r.path) },
  { title: t('settings.colLabel'), key: 'label', width: 100 },
  { title: t('settings.colIndexed'), key: 'n_files', width: 90 },
  {
    title: t('settings.colOps'),
    key: 'ops',
    width: 160,
    render: (r) => h(NSpace, { size: 'small' }, {
      default: () => [
        h(NButton, { size: 'tiny', onClick: () => api('open_path', r.path) }, { default: () => t('settings.open') }),
        h(NButton, { size: 'tiny', type: 'error', ghost: true, onClick: () => removeWatchRoot(r.id) },
          { default: () => t('settings.remove') }),
      ],
    }),
  },
])

async function loadWatchRoots() {
  try {
    const r = await api('watch_roots')
    watchRoots.value = Array.isArray(r?.roots) ? r.roots : (Array.isArray(r) ? r : [])
  } catch (e) { /* 忽略 */ }
}

async function addWatchRoot() {
  const p = await api('pick_folder')
  if (!p) return
  const r = await api('add_watch_root', p)
  if (r.error) return message.error(r.error)
  message.success(t('settings.m.watchAdded'))
  loadWatchRoots()
}

async function removeWatchRoot(id) {
  await api('remove_watch_root', id)
  message.success(t('settings.m.watchRemoved'))
  loadWatchRoots()
}

async function rescanNow() {
  rescanning.value = true
  await api('rescan_library')
  message.info(t('settings.m.scanStarted'))
  setTimeout(() => { rescanning.value = false; loadWatchRoots() }, 3000)
}

// ---------- 排除目录 ----------
const excludes = ref([])

async function loadExcludes() {
  try {
    const r = await api('list_excludes')
    excludes.value = Array.isArray(r?.rules) ? r.rules : (Array.isArray(r) ? r : [])
  } catch (e) { /* 忽略 */ }
}

async function addExclude() {
  const p = await api('pick_folder')
  if (!p) return
  const r = await api('add_exclude', p)
  if (r.error) return message.error(r.error)
  message.success(t('settings.m.excludeAdded'))
  loadExcludes()
}

async function removeExclude(id) {
  await api('remove_exclude', id)
  message.success(t('settings.m.excludeRemoved'))
  loadExcludes()
}

// ---------- 分类规则 ----------
const rules = ref({ categories: [], rules: [] })
const showAdd = ref(false)
const newRule = ref({ pattern: '', category: '文档', sub: '' })
const filterExt = ref('')
const filteredRules = ref([])

async function loadRules() {
  try {
    const r = await api('get_rules')
    if (r && Array.isArray(r.rules)) rules.value = r
  } catch (e) { /* 忽略 */ }
}

function applyFilter() {
  const q = filterExt.value.trim().toLowerCase()
  const src = rules.value.rules || []
  const rows = q ? src.filter((r) => r.pattern.includes(q)) : src
  filteredRules.value = rows.slice(0, 200)
}

const ruleColumns = computed(() => [
  { title: t('settings.colExt'), key: 'pattern', width: 110, render: (r) => '.' + r.pattern },
  { title: t('settings.colCat'), key: 'category', width: 110, render: (r) => catLabel(r.category) },
  { title: t('settings.colSub'), key: 'sub', width: 130, render: (r) => (r.sub ? subLabel(r.sub) : '-') },
  {
    title: t('settings.colSrc'),
    key: 'custom',
    width: 160,
    render: (r) => (r.custom
      ? h(NSpace, { size: 'small', align: 'center' }, {
          default: () => [
            h(NTag, { size: 'small', type: 'info', bordered: false }, { default: () => t('settings.custom') }),
            h(NButton, { size: 'tiny', type: 'error', ghost: true, onClick: () => delRule(r.pattern) },
              { default: () => t('settings.del') }),
          ],
        })
      : h(NTag, { size: 'small', bordered: false }, { default: () => t('settings.builtin') })),
  },
])

async function addRule() {
  if (!newRule.value.pattern.trim()) return message.warning(t('settings.m.needExt'))
  await api('add_rule', newRule.value.pattern.trim(), newRule.value.category, newRule.value.sub)
  message.success(t('settings.m.ruleAdded'))
  showAdd.value = false
  newRule.value = { pattern: '', category: '文档', sub: '' }
  loadRules().then(applyFilter)
}

async function delRule(pattern) {
  await api('delete_rule', pattern)
  loadRules().then(applyFilter)
}

// ---------- 配置导出 / 导入 ----------
const importFileEl = ref(null)

async function exportConfig() {
  try {
    const r = await api('export_config')
    if (!r.ok) { message.error(t('settings.cfgExportFail', { e: r.error || '' })); return }
    const blob = new Blob([r.json], { type: 'application/json;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `FileButler-config-${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    URL.revokeObjectURL(url)
    message.success(t('settings.cfgExported'))
  } catch (e) { message.error(t('settings.cfgExportFail', { e: String(e) })) }
}

function triggerImport() {
  if (importFileEl.value) importFileEl.value.click()
}

async function onImportFile(ev) {
  const input = ev.target
  const f = input.files && input.files[0]
  input.value = ''
  if (!f) return
  try {
    const text = await f.text()
    const r = await api('import_config', text)
    if (!r.ok) { message.error(t('settings.cfgImportFail', { e: r.error || '' })); return }
    const n = Object.values(r.counts || {}).reduce((a, b) => a + b, 0)
    message.success(t('settings.cfgImportOk', { n }))
    loadRules().then(applyFilter)
    loadExcludes()
  } catch (e) { message.error(t('settings.cfgImportFail', { e: String(e) })) }
}

// ---------- NTFS 极速索引服务（可选只读服务，主程序始终免提权） ----------
const showUsnCard = isTauri()
const usnStatus = ref(null)
const usnBusy = ref(false)

async function loadUsnStatus() {
  if (!showUsnCard) return
  try { usnStatus.value = await usnServiceStatus() } catch (e) { /* 忽略 */ }
}

async function enableUsnService() {
  usnBusy.value = true
  try {
    const r = await usnServiceControl('install')
    if (r?.status) usnStatus.value = r.status
    else await loadUsnStatus()
    if (r?.ok) message.success(t('settings.usnEnableOk'))
    else if (r?.cancelled) message.info(t('settings.usnCancelled'))
    else message.error(r?.error || t('settings.usnActionFail'))
  } finally {
    usnBusy.value = false
  }
}

async function disableUsnService() {
  usnBusy.value = true
  try {
    const r = await usnServiceControl('uninstall')
    if (r?.status) usnStatus.value = r.status
    else await loadUsnStatus()
    if (r?.ok) message.success(t('settings.usnDisableOk'))
    else if (r?.cancelled) message.info(t('settings.usnCancelled'))
    else message.error(r?.error || t('settings.usnActionFail'))
  } finally {
    usnBusy.value = false
  }
}

onMounted(() => {
  loadUsnStatus()
  loadWatchRoots()
  loadExcludes()
  loadRules().then(applyFilter)
})
</script>

<template>
  <n-space vertical size="large">
    <!-- NTFS 极速索引服务（严格只读 MFT/USN，主程序免提权） -->
    <n-card v-if="showUsnCard" :title="t('settings.usnTitle')">
      <template #header-extra>
        <n-tag v-if="usnStatus?.running" size="small" round type="success">{{ t('settings.usnRunning') }}</n-tag>
        <n-tag v-else-if="usnStatus?.installed" size="small" round type="warning">{{ t('settings.usnStopped') }}</n-tag>
        <n-tag v-else size="small" round>{{ t('settings.usnNotInstalled') }}</n-tag>
      </template>
      <n-space vertical size="medium">
        <n-text depth="3" style="font-size:12.5px;line-height:1.6">{{ t('settings.usnDesc') }}</n-text>
        <n-space align="center">
          <n-button v-if="!usnStatus?.running" type="primary" size="small"
            :loading="usnBusy" :disabled="usnStatus && usnStatus.exe_found === false"
            @click="enableUsnService">
            {{ t('settings.usnEnableBtn') }}
          </n-button>
          <n-button v-if="usnStatus?.installed" type="warning" ghost size="small"
            :loading="usnBusy" @click="disableUsnService">
            {{ t('settings.usnDisableBtn') }}
          </n-button>
          <n-button size="small" quaternary :disabled="usnBusy" @click="loadUsnStatus">
            {{ t('settings.refresh') }}
          </n-button>
        </n-space>
      </n-space>
    </n-card>

    <!-- 自动扫描监控目录 -->
    <n-card :title="t('settings.watchTitle')">
      <n-space vertical size="large">
        <n-space>
          <n-button type="primary" @click="addWatchRoot">{{ t('settings.watchAdd') }}</n-button>
          <n-button :loading="rescanning" @click="rescanNow">{{ t('settings.rescan') }}</n-button>
          <n-text depth="3">{{ t('settings.watchHint') }}</n-text>
        </n-space>
        <n-data-table v-if="watchRoots.length" :columns="rootColumns" :data="watchRoots" size="small" />
      </n-space>
    </n-card>

    <!-- 忽略目录 -->
    <n-card :title="t('settings.exclTitle')">
      <n-space vertical size="large">
        <n-space>
          <n-button type="primary" size="small" @click="addExclude">{{ t('settings.exclAdd') }}</n-button>
          <n-text depth="3">{{ t('settings.exclHint') }}</n-text>
        </n-space>
        <n-list v-if="excludes.length" bordered size="small">
          <n-list-item v-for="r in excludes" :key="r.id">
            <n-space justify="space-between" style="width:100%" align="center">
              <n-space>
                <n-text class="mono" style="font-size:12.5px">{{ r.path }}</n-text>
                <n-text depth="3" style="font-size:12px">{{ new Date(r.added_at * 1000).toLocaleString() }}</n-text>
              </n-space>
              <n-button size="tiny" type="error" ghost @click="removeExclude(r.id)">{{ t('settings.exclRemove') }}</n-button>
            </n-space>
          </n-list-item>
        </n-list>
        <n-text v-else depth="3">{{ t('settings.exclEmpty') }}</n-text>
      </n-space>
    </n-card>

    <!-- 文件分类规则 -->
    <n-card :title="t('settings.rulesTitle')">
      <n-space vertical size="large">
        <n-space>
          <n-input v-model:value="filterExt" :placeholder="t('settings.rulePh')" style="width:240px" @input="applyFilter" />
          <n-button type="primary" size="small" @click="showAdd = true">{{ t('settings.ruleAdd') }}</n-button>
          <n-text depth="3">{{ t('settings.ruleCount', { n: rules.rules.length }) }}</n-text>
        </n-space>
        <n-data-table :columns="ruleColumns" :data="filteredRules" :max-height="360" size="small"
          :row-key="(r) => r.pattern" />
      </n-space>
    </n-card>

    <!-- 配置导出 / 导入 -->
    <n-card :title="t('settings.cfgTitle')">
      <n-space vertical size="medium">
        <n-space align="center">
          <n-button size="small" round type="primary" ghost @click="exportConfig">{{ t('settings.exportCfg') }}</n-button>
          <n-button size="small" round @click="triggerImport">{{ t('settings.importCfg') }}</n-button>
          <input ref="importFileEl" type="file" accept=".json,application/json"
            style="display:none" @change="onImportFile" />
        </n-space>
        <n-text depth="3" style="font-size:12px">{{ t('settings.cfgHint') }}</n-text>
      </n-space>
    </n-card>

    <n-modal v-model:show="showAdd" preset="card" :title="t('settings.addRuleTitle')" style="width:420px"
      :mask-closable="true" :close-on-esc="true">
      <n-space vertical>
        <n-input v-model:value="newRule.pattern" :placeholder="t('settings.ruleExtPh')" />
        <n-select v-model:value="newRule.category" :options="rules.categories.map(c => ({ label: catLabel(c), value: c }))" />
        <n-input v-model:value="newRule.sub" :placeholder="t('settings.ruleSubPh')" />
        <n-button type="primary" @click="addRule">{{ t('settings.add') }}</n-button>
      </n-space>
    </n-modal>
  </n-space>
</template>

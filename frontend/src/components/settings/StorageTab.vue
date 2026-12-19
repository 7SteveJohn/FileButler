<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import {
  NSpace, NCard, NTag, NAlert, NText, NButton, NRadioGroup, NRadio,
  NSelect, NList, NListItem, NModal, useMessage,
} from 'naive-ui'
import { api, on } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'
import ModelHubCard from './ModelHubCard.vue'

const props = defineProps({
  status: { type: Object, default: null },
  modelsDetail: { type: Array, default: () => [] },
  clipImg: { type: Object, default: null },
  rerank: { type: Object, default: null },
})
const emit = defineEmits([
  'refresh', 'refresh-models', 'refresh-onnx', 'dot-change',
  'download-clip', 'delete-clip', 'download-rerank', 'delete-rerank',
])

const message = useMessage()
const { t } = useI18n()
const fmtMB = (n) => ((n || 0) / 1e6).toFixed(1) + ' MB'
const ollamaModelsDir = computed(() => props.status?.ollama_models_dir || '')

// ---------- 数据目录管理 ----------
const dataDir = ref(null)
const switching = ref(false)
const switchStatus = ref(null)
const pendingDir = ref(null)
const moveMode = ref('copy')
const pendingOverwrite = ref(false)
const restartPending = ref(false)

async function loadDataDir() {
  try { dataDir.value = await api('data_dir_status') } catch (e) { /* 忽略 */ }
}

async function pickNewDataDir() {
  const p = await api('pick_folder')
  if (p) pendingDir.value = p
}

async function doSwitch(overwrite = false) {
  if (!pendingDir.value) return
  switching.value = true
  switchStatus.value = t('settings.m.moving')
  const r = await api('switch_data_dir', pendingDir.value, overwrite, moveMode.value)
  switching.value = false
  if (r.ok) {
    message.success(moveMode.value === 'move' ? t('settings.m.movedDel') : t('settings.m.movedKeep'))
    restartPending.value = true
    loadDataDir()
  } else if (r.error && r.error.includes('覆盖')) {
    pendingOverwrite.value = true
  } else {
    message.error(t('settings.m.moveFail', { e: r.error }))
  }
}

async function confirmOverwrite() {
  pendingOverwrite.value = false
  await doSwitch(true)
}

async function doResetDir() {
  const r = await api('reset_data_dir')
  if (r.ok) {
    message.success(t('settings.m.resetDone'))
    restartPending.value = true
    loadDataDir()
  } else {
    message.error(t('settings.m.resetFail', { e: r.error || '?' }))
  }
}

function openDataDir() { api('open_data_dir') }
async function restartNow() { await api('restart_app') }

// ---------- 数据库维护 / 磁盘水位 / 缩略图 ----------
const dbMaint = ref({ db_size: 0, wal_size: 0, backups: 0, vacuum_running: false })
const diskInfo = ref(null)
const recDiskDir = ref('')
const thumbStats = ref({ bytes: 0, count: 0, limit_mb: 512 })
const compressingVec = ref(false)
const clearingThumbs = ref(false)

const thumbLimitOpts = [
  { label: '256 MB', value: 256 },
  { label: '512 MB', value: 512 },
  { label: '1024 MB', value: 1024 },
  { label: '2048 MB', value: 2048 },
]

watch([dbMaint, diskInfo], () => {
  const dot = !!(dbMaint.value?.suggest_vacuum || (diskInfo.value && diskInfo.value.level !== 'ok'))
  emit('dot-change', dot)
}, { deep: true, immediate: true })

async function loadDbMaint() {
  try { dbMaint.value = await api('db_maintenance_info') } catch (e) { /* 忽略 */ }
}

async function loadDiskSettings() {
  try {
    const ds = await api('disk_status')
    if (ds) {
      diskInfo.value = ds
      if (ds.thumb_cache) thumbStats.value = ds.thumb_cache
    }
  } catch (e) { /* 忽略 */ }
  try {
    const dk = await api('system_disks')
    recDiskDir.value = (dk && dk.current_on_system && dk.recommended_dir) ? dk.recommended_dir : ''
  } catch (e) { /* 忽略 */ }
}

function refreshDbAndDisk() {
  loadDbMaint()
  loadDiskSettings()
}

async function doVacuum() {
  const r = await api('vacuum_db')
  if (r.ok) {
    dbMaint.value.vacuum_running = true
    message.info(t('settings.m.vacStarted'))
  } else {
    message.error(r.error || t('settings.m.startFail'))
  }
}

async function doCompressVectors() {
  compressingVec.value = true
  try {
    const r = await api('compress_vectors')
    if (r && r.ok) {
      message.success(r.converted > 0
        ? t('settings.compressVecDone', { n: r.converted })
        : t('settings.compressVecNone'))
      await loadDbMaint()
    }
  } catch (e) { message.error(String(e)) }
  finally { compressingVec.value = false }
}

async function changeThumbLimit(mb) {
  try {
    const r = await api('set_thumb_cache_settings', mb)
    if (r && r.ok) thumbStats.value = { bytes: r.bytes, count: r.count, limit_mb: r.limit_mb }
  } catch (e) { message.error(String(e)) }
}

async function doClearThumbs() {
  clearingThumbs.value = true
  try {
    const r = await api('clear_thumb_cache')
    if (r && r.ok) {
      thumbStats.value = { bytes: r.bytes, count: r.count, limit_mb: r.limit_mb }
      message.success(t('diskBanner.cleared', { mb: (r.freed_bytes / 1048576).toFixed(1) }))
      await loadDiskSettings()
    }
  } catch (e) { message.error(String(e)) }
  finally { clearingThumbs.value = false }
}

function useRecommendedDiskDir() {
  if (!recDiskDir.value) return
  pendingDir.value = recDiskDir.value
  doSwitch(false)
}

function onRefresh() { emit('refresh') }
function onRefreshModels() { emit('refresh-models') }
function onRefreshOnnx() { emit('refresh-onnx') }
function onDownloadClip() { emit('download-clip') }
function onDeleteClip() { emit('delete-clip') }
function onDownloadRerank() { emit('download-rerank') }
function onDeleteRerank() { emit('delete-rerank') }

// ---------- 备份管理 ----------
const backups = ref([])
const backingUp = ref(false)
const backupRestored = ref(false)

async function loadBackups() {
  try {
    const r = await api('list_backups')
    backups.value = Array.isArray(r?.backups) ? r.backups : (Array.isArray(r) ? r : [])
  } catch (e) { /* 忽略 */ }
}

async function backupNow() {
  backingUp.value = true
  const r = await api('backup_now')
  backingUp.value = false
  if (r.ok) {
    message.success(t('settings.m.backupDone', { f: r.path.split('\\').pop() }))
    loadBackups()
  } else {
    message.error(t('settings.m.backupFail', { e: r.error }))
  }
}

async function restoreBk(b) {
  if (!window.confirm(t('settings.m.restoreConfirm', { f: b.file }))) return
  const r = await api('restore_backup', b.path)
  if (r.ok) {
    backupRestored.value = true
    restartPending.value = true
    message.success(t('settings.m.restored'))
  } else {
    message.error(t('settings.m.restoreFail', { e: r.error }))
  }
}

const offs = []
offs.push(on('data_switch_status', (m) => { switchStatus.value = m }))
offs.push(on('db_vacuum_done', (r) => {
  dbMaint.value.vacuum_running = false
  if (r.ok) {
    const saved = ((r.before - r.after) / 1e6).toFixed(1)
    if (r.after >= r.before && r.note) message.warning(t('settings.m.noSpace', { note: r.note }))
    else message.success(t('settings.m.vacDone', { b: fmtMB(r.before), a: fmtMB(r.after), s: saved }))
  } else {
    message.error(t('settings.m.vacFail', { e: r.error || '?' }))
  }
  loadDbMaint()
  loadDataDir()
}))
onUnmounted(() => offs.forEach((f) => f()))

onMounted(() => {
  loadDataDir()
  loadDbMaint()
  loadDiskSettings()
  loadBackups()
})

defineExpose({ loadDbMaint })
</script>

<template>
  <n-space vertical size="large">
    <!-- 数据存储位置 -->
    <n-card :title="t('settings.dataTitle')">
      <n-space vertical size="medium" v-if="dataDir">
        <div class="fb-kv">
          <span class="fb-kv-label">{{ t('settings.curPos') }}</span>
          <code class="fb-path" :title="dataDir.current">{{ dataDir.current }}</code>
          <n-tag size="small" round :type="dataDir.is_default ? 'default' : 'success'">
            {{ dataDir.is_default ? t('settings.tagDefault') : t('settings.tagCustom') }}
          </n-tag>
        </div>
        <n-alert v-if="dataDir.pointer_issue" type="error" :bordered="false">
          <div style="font-size:13px">{{ t('settings.pointerIssue', { p: dataDir.pointer_issue }) }}</div>
        </n-alert>
        <n-alert v-if="dataDir.alternatives && dataDir.alternatives.length" type="warning" :bordered="false">
          <div style="font-size:13px">{{ t('settings.discover') }}</div>
          <div v-for="a in dataDir.alternatives" :key="a.db_path"
            style="display:flex;align-items:center;gap:8px;margin-top:6px">
            <code class="fb-path" style="flex:1;min-width:0" :title="a.db_path">{{ a.dir }}</code>
            <n-text depth="3" style="font-size:12px;flex-shrink:0">{{ (a.size / 1e6).toFixed(0) }} MB</n-text>
            <n-button size="tiny" round type="primary" ghost @click="pendingDir = a.dir">
              {{ t('settings.switchHere') }}
            </n-button>
          </div>
        </n-alert>
        <n-text depth="3" style="font-size:12.5px">
          {{ t('settings.dbTotal', { size: (dataDir.total_size / 1e6).toFixed(1) }) }}
          {{ t('settings.switchHint') }}
        </n-text>
        <n-space>
          <n-button size="small" round @click="openDataDir">{{ t('settings.openDataDir') }}</n-button>
          <n-button size="small" round type="primary" ghost @click="pickNewDataDir">{{ t('settings.changeDir') }}</n-button>
          <n-button v-if="!dataDir.is_default || dataDir.pointer_issue"
            size="small" round @click="doResetDir">{{ t('settings.restoreDefault') }}</n-button>
        </n-space>
        <div v-if="pendingDir" class="fb-pending">
          <n-text style="font-size:13px">{{ t('settings.moveTo') }}</n-text>
          <code class="fb-path" style="border-style: solid;">{{ pendingDir }}</code>
          <n-button size="small" round type="primary" :loading="switching" @click="doSwitch(false)">{{ t('settings.startMove') }}</n-button>
          <n-button size="small" round quaternary @click="pendingDir = null">{{ t('settings.cancel') }}</n-button>
          <n-radio-group v-model:value="moveMode" size="small" style="margin-left:8px">
            <n-radio value="copy">{{ t('settings.copyRadio') }}</n-radio>
            <n-radio value="move">{{ t('settings.moveRadio') }}</n-radio>
          </n-radio-group>
        </div>
        <n-alert v-if="restartPending" type="warning" :bordered="false">
          {{ t('settings.switched') }}
          <n-button size="small" type="primary" style="margin-left:10px" @click="restartNow">{{ t('settings.restartNow') }}</n-button>
        </n-alert>
      </n-space>
    </n-card>

    <!-- 数据库维护与缓存 -->
    <n-card :title="t('settings.dbTitle')">
      <n-space vertical size="medium">
        <div class="fb-kv">
          <span class="fb-kv-label">{{ t('settings.dbSize') }}</span>
          <n-tag size="small" round>{{ fmtMB(dbMaint.db_size) }}</n-tag>
          <n-tag v-if="dbMaint.wal_size > 10 * 1e6" size="small" round type="warning">
            {{ t('settings.wal', { size: fmtMB(dbMaint.wal_size) }) }}
          </n-tag>
          <n-tag size="small" round depth="2">{{ t('settings.backups', { n: dbMaint.backups }) }}</n-tag>
          <n-tag v-if="diskInfo" size="small" round
            :type="diskInfo.level === 'critical' ? 'error' : (diskInfo.level === 'warn' ? 'warning' : 'success')">
            {{ t('settings.diskFreeTag', { drive: diskInfo.drive, free: diskInfo.free_gb }) }}
          </n-tag>
          <n-tag v-if="dbMaint.mem_index && dbMaint.mem_index.ready" size="small" round type="success">
            {{ t('settings.memIdxTag', { n: dbMaint.mem_index.count, mb: dbMaint.mem_index.estimated_mb }) }}
          </n-tag>
        </div>
        <n-alert v-if="dbMaint.suggest_vacuum" type="warning" :bordered="false">
          {{ t('settings.vacSuggest', {
            pct: Math.round((dbMaint.waste_ratio || 0) * 100),
            mb: ((dbMaint.waste_bytes || 0) / 1048576).toFixed(1),
          }) }}
        </n-alert>
        <n-text depth="3" style="font-size:12.5px">{{ t('settings.vacHint') }}</n-text>
        <n-space align="center">
          <n-button size="small" round type="primary" ghost :loading="dbMaint.vacuum_running"
            :disabled="dbMaint.vacuum_running" @click="doVacuum">
            {{ dbMaint.vacuum_running ? t('settings.vacuuming') : t('settings.vacuum') }}
          </n-button>
          <n-button size="small" round secondary :loading="compressingVec" @click="doCompressVectors">
            {{ t('settings.compressVec') }}
          </n-button>
          <n-button v-if="recDiskDir" size="small" round type="warning" secondary @click="useRecommendedDiskDir">
            {{ t('settings.diskRecBtn', { dir: recDiskDir }) }}
          </n-button>
          <n-button size="small" round @click="refreshDbAndDisk">{{ t('settings.refresh') }}</n-button>
        </n-space>
        <n-space align="center" size="small">
          <n-text depth="2" style="font-size:12.5px">{{ t('settings.thumbLimit') }}：</n-text>
          <n-select :value="thumbStats.limit_mb" :options="thumbLimitOpts" size="tiny" style="width:110px"
            @update:value="changeThumbLimit" />
          <n-text depth="3" style="font-size:12px">
            {{ t('settings.thumbStats', { mb: (thumbStats.bytes / 1048576).toFixed(1), n: thumbStats.count }) }}
          </n-text>
          <n-button size="tiny" quaternary :loading="clearingThumbs" @click="doClearThumbs">
            {{ t('settings.thumbClear') }}
          </n-button>
        </n-space>
      </n-space>
    </n-card>

    <!-- 备份与恢复 -->
    <n-card :title="t('settings.backupTitle')">
      <n-space vertical size="large">
        <n-space>
          <n-button type="primary" ghost size="small" :loading="backingUp" @click="backupNow">{{ t('settings.backupNow') }}</n-button>
          <n-text depth="3" style="font-size:12px;align-self:center">
            {{ t('settings.backupAuto', { keep: dbMaint.backup_keep || 5, gb: ((dbMaint.backup_max_total || 0) / 1e9).toFixed(1) }) }}
            <template v-if="dbMaint.backups">
              {{ t('settings.backupStat', { n: dbMaint.backups, size: fmtMB(dbMaint.backups_size || 0) }) }}
            </template>
          </n-text>
        </n-space>
        <n-alert v-if="backupRestored" type="warning" :bordered="false">
          {{ t('settings.restoredBanner') }}
          <n-button size="small" type="primary" style="margin-left:10px" @click="restartNow">{{ t('settings.restartNow') }}</n-button>
        </n-alert>
        <n-list v-if="backups.length" bordered size="small">
          <n-list-item v-for="b in backups" :key="b.file">
            <n-space justify="space-between" style="width:100%" align="center">
              <n-space>
                <n-text class="mono" style="font-size:12.5px">{{ b.file }}</n-text>
                <n-text depth="3" style="font-size:12px">
                  {{ (b.size / 1e6).toFixed(1) }} MB · {{ new Date(b.mtime * 1000).toLocaleString() }}
                </n-text>
              </n-space>
              <n-button size="tiny" type="warning" ghost @click="restoreBk(b)">{{ t('settings.restoreBk') }}</n-button>
            </n-space>
          </n-list-item>
        </n-list>
        <n-text v-else depth="3">{{ t('settings.noBackup') }}</n-text>
      </n-space>
    </n-card>

    <n-modal v-model:show="pendingOverwrite" preset="dialog" type="warning"
      :mask-closable="true" :close-on-esc="true"
      :title="t('settings.dbExistsTitle')" :positive-text="t('settings.dbExistsOk')" :negative-text="t('settings.cancel')"
      @positive-click="confirmOverwrite" @negative-click="pendingOverwrite = false">
      {{ t('settings.dbExistsBody', { p: pendingDir }) }}
    </n-modal>
  </n-space>
</template>

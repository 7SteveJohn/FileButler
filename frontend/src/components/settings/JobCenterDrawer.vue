<script setup>
import { ref, computed, watch, onUnmounted } from 'vue'
import {
  NDrawer, NDrawerContent, NSpace, NText, NTag, NProgress, NButton, NEmpty,
} from 'naive-ui'
import { on } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  show: { type: Boolean, default: false },
})
const emit = defineEmits(['update:show', 'active-count'])

const { t } = useI18n()

// 纯事件驱动的轻量任务中心（不调用任何不存在的后端 api 方法）
const jobs = ref([])
const MAX_HISTORY = 24

function upsertJob(id, patch) {
  const now = Date.now()
  const idx = jobs.value.findIndex((j) => j.id === id)
  if (idx >= 0) {
    const next = [...jobs.value]
    next[idx] = { ...next[idx], ...patch, updatedAt: now }
    jobs.value = next
  } else {
    jobs.value = [{ id, status: 'running', pct: 0, detail: '', updatedAt: now, ...patch }, ...jobs.value].slice(0, MAX_HISTORY)
  }
}

const activeJobs = computed(() => jobs.value.filter((j) => j.status === 'running'))
const finishedJobs = computed(() => jobs.value.filter((j) => j.status !== 'running'))

watch(() => activeJobs.value.length, (n) => emit('active-count', n), { immediate: true })

function clearFinished() {
  jobs.value = jobs.value.filter((j) => j.status === 'running')
}

function fmtClock(ts) {
  try { return new Date(ts).toLocaleTimeString() } catch (e) { return '' }
}

function statusTagType(st) {
  if (st === 'done') return 'success'
  if (st === 'error') return 'error'
  return 'info'
}

function statusLabel(st) {
  if (st === 'done') return t('settings.jobStatusDone')
  if (st === 'error') return t('settings.jobStatusError')
  return t('settings.jobStatusRunning')
}

function onUpdateShow(v) {
  emit('update:show', v)
}

const offs = []

// 1. Ollama 模型拉取
offs.push(on('pull_start', (p) => {
  const m = p?.model || ''
  upsertJob(`pull:${m}`, { title: `${t('settings.jobKindPull')} · ${m}`, status: 'running', pct: 0, detail: t('settings.m.starting') })
}))
offs.push(on('pull_progress', (p) => {
  const m = p?.model || ''
  const pct = Math.max(0, Math.min(99, Math.round(Number(p?.pct || 0))))
  upsertJob(`pull:${m}`, { title: `${t('settings.jobKindPull')} · ${m}`, status: 'running', pct, detail: p?.status || '' })
}))
offs.push(on('pull_done', (p) => {
  const m = p?.model || ''
  upsertJob(`pull:${m}`, { title: `${t('settings.jobKindPull')} · ${m}`, status: 'done', pct: 100, detail: '' })
}))
offs.push(on('pull_error', (e) => {
  const running = jobs.value.find((j) => j.id.startsWith('pull:') && j.status === 'running')
  upsertJob(running ? running.id : 'pull:error', {
    title: running ? running.title : t('settings.jobKindPull'),
    status: 'error',
    detail: String(e || ''),
  })
}))

// 2. Chinese-CLIP 搜图扫描
offs.push(on('clip_img_progress', (d) => {
  const i = Number(d?.i || 0)
  const n = Number(d?.n || 0)
  const pct = n > 0 ? Math.min(99, Math.round((i / n) * 100)) : 10
  upsertJob('clip_img', {
    title: t('settings.jobKindClip'),
    status: 'running',
    pct,
    detail: n > 0 ? `${i}/${n}${d?.name ? ' · ' + d.name : ''}` : (d?.name || ''),
  })
}))
offs.push(on('clip_img_done', (d) => {
  upsertJob('clip_img', {
    title: t('settings.jobKindClip'),
    status: d?.error ? 'error' : 'done',
    pct: d?.error ? 0 : 100,
    detail: d?.error ? String(d.error) : t('settings.clipDone', { n: d?.indexed || 0 }),
  })
}))

// 3. 文件库重扫（兼容 rescan_progress 与 lib_scan_*）
offs.push(on('rescan_progress', (p) => {
  const i = Number(p?.i ?? p?.done ?? 0)
  const n = Number(p?.n ?? p?.total ?? 0)
  const pct = p?.pct != null ? Math.round(Number(p.pct)) : (n > 0 ? Math.min(99, Math.round((i / n) * 100)) : 0)
  const finished = !!(p?.done_flag || p?.finished || p?.status === 'done')
  upsertJob('rescan', {
    title: t('settings.jobKindScan'),
    status: p?.error ? 'error' : (finished ? 'done' : 'running'),
    pct: finished ? 100 : pct,
    detail: p?.error ? String(p.error) : (p?.detail || p?.stage || (n > 0 ? `${i}/${n}` : '')),
  })
}))
offs.push(on('lib_scan_start', () => {
  upsertJob('rescan', { title: t('settings.jobKindScan'), status: 'running', pct: 0, detail: '' })
}))
offs.push(on('lib_scan_progress', (p) => {
  const i = Number(p?.i || 0)
  const n = Number(p?.n || 0)
  const pct = n > 0 ? Math.min(99, Math.round((i / n) * 100)) : 0
  upsertJob('rescan', { title: t('settings.jobKindScan'), status: 'running', pct, detail: p?.stage || '' })
}))
offs.push(on('lib_scan_done', () => {
  upsertJob('rescan', { title: t('settings.jobKindScan'), status: 'done', pct: 100, detail: '' })
}))
offs.push(on('lib_scan_error', (e) => {
  upsertJob('rescan', { title: t('settings.jobKindScan'), status: 'error', detail: String(e || '') })
}))

// 4. 全盘内容索引与视觉描述
offs.push(on('content_index_start', () => {
  upsertJob('content_index', { title: t('settings.jobKindCi'), status: 'running', pct: 0, detail: '' })
}))
offs.push(on('content_index_progress', (p) => {
  const total = Number(p?.total || 0)
  const done = Number(p?.done || 0)
  const pct = total > 0 ? Math.min(99, Math.round((done / total) * 100)) : 0
  upsertJob('content_index', { title: t('settings.jobKindCi'), status: 'running', pct, detail: total > 0 ? `${done}/${total}` : '' })
}))
offs.push(on('content_index_done', (s) => {
  upsertJob('content_index', {
    title: t('settings.jobKindCi'),
    status: 'done',
    pct: 100,
    detail: t('settings.m.ciDone', { ok: s?.ok || 0, f: s?.failed || 0 }),
  })
}))
offs.push(on('img_desc_start', (p) => {
  upsertJob('img_desc', { title: t('settings.jobKindImgDesc'), status: 'running', pct: 0, detail: `0/${p?.pending || 0}` })
}))
offs.push(on('img_desc_progress', (p) => {
  const i = Number(p?.i || 0)
  const n = Number(p?.n || 0)
  upsertJob('img_desc', {
    title: t('settings.jobKindImgDesc'),
    status: 'running',
    pct: n > 0 ? Math.min(99, Math.round((i / n) * 100)) : 0,
    detail: n > 0 ? `${i}/${n}${p?.name ? ' · ' + p.name : ''}` : '',
  })
}))
offs.push(on('img_desc_done', (r) => {
  upsertJob('img_desc', {
    title: t('settings.jobKindImgDesc'),
    status: 'done',
    pct: 100,
    detail: t('settings.m.descDone', { a: r?.described || 0, s: r?.skipped || 0 }),
  })
}))
offs.push(on('img_desc_error', (e) => {
  upsertJob('img_desc', { title: t('settings.jobKindImgDesc'), status: 'error', detail: String(e || '') })
}))

// 5. 统一调度器 job_update 通用事件
offs.push(on('job_update', (p) => {
  if (!p || typeof p !== 'object') return
  const id = String(p.id || p.job_id || p.kind || 'job')
  const rawSt = String(p.status || p.state || 'running').toLowerCase()
  const status = (rawSt === 'done' || rawSt === 'completed' || rawSt === 'succeeded')
    ? 'done'
    : (rawSt === 'failed' || rawSt === 'error' || rawSt === 'cancelled') ? 'error' : 'running'
  const rawPct = p.pct ?? (p.progress != null ? (p.progress <= 1 ? p.progress * 100 : p.progress) : null)
  const pct = status === 'done'
    ? 100
    : rawPct != null ? Math.max(0, Math.min(99, Math.round(Number(rawPct)))) : 0
  upsertJob(`sched:${id}`, {
    title: p.title || p.label || p.kind || t('settings.jobKindGeneric'),
    status,
    pct,
    detail: p.error ? String(p.error) : (p.detail || p.message || ''),
  })
}))

onUnmounted(() => offs.forEach((f) => f()))
</script>

<template>
  <n-drawer :show="show" :width="400" placement="right" @update:show="onUpdateShow">
    <n-drawer-content :title="t('settings.jobCenterTitle')" closable>
      <template #header-extra>
        <n-button v-if="finishedJobs.length" size="tiny" quaternary @click="clearFinished">
          {{ t('settings.jobCenterClear') }}
        </n-button>
      </template>

      <n-empty v-if="!jobs.length" :description="t('settings.jobCenterEmpty')" style="padding:56px 0" />

      <n-space v-else vertical size="large">
        <div v-if="activeJobs.length" class="job-section">
          <div class="job-section-hd">{{ t('settings.jobCenterActive') }} ({{ activeJobs.length }})</div>
          <div v-for="j in activeJobs" :key="j.id" class="job-card">
            <div class="job-row">
              <n-text strong class="job-title" :title="j.title">{{ j.title }}</n-text>
              <n-tag size="tiny" round :type="statusTagType(j.status)">{{ j.pct }}%</n-tag>
            </div>
            <n-progress type="line" :percentage="j.pct" :height="5" :show-indicator="false" processing />
            <n-text v-if="j.detail" depth="3" class="job-detail mono" :title="j.detail">{{ j.detail }}</n-text>
          </div>
        </div>

        <div v-if="finishedJobs.length" class="job-section">
          <div class="job-section-hd">{{ t('settings.jobCenterRecent') }} ({{ finishedJobs.length }})</div>
          <div v-for="j in finishedJobs" :key="j.id" class="job-card">
            <div class="job-row">
              <n-text class="job-title" :title="j.title">{{ j.title }}</n-text>
              <n-tag size="tiny" round :type="statusTagType(j.status)">{{ statusLabel(j.status) }}</n-tag>
            </div>
            <div class="job-row">
              <n-text v-if="j.detail" depth="3" class="job-detail mono" :title="j.detail">{{ j.detail }}</n-text>
              <n-text depth="3" style="font-size:11px;flex:none">{{ fmtClock(j.updatedAt) }}</n-text>
            </div>
          </div>
        </div>
      </n-space>
    </n-drawer-content>
  </n-drawer>
</template>

<style scoped>
.job-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.job-section-hd {
  font-size: 12px;
  font-weight: 600;
  color: var(--fb-text-dim, rgba(127, 127, 127, 0.9));
}

.job-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--fb-border, rgba(127, 127, 127, 0.16));
  background: var(--fb-card-bg, rgba(255, 255, 255, 0.72));
}

.job-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.job-title {
  flex: 1;
  min-width: 0;
  font-size: 12.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.job-detail {
  flex: 1;
  min-width: 0;
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>

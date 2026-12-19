<script setup>
import { ref, computed, onMounted, onUnmounted, onActivated } from 'vue'
import {
  NButton, NText, NSpin, NResult, NIcon, NSpace,
} from 'naive-ui'
import {
  FolderOpenOutline, BookOutline, SparklesOutline, TimeOutline,
  ChevronForwardOutline, DownloadOutline, SettingsOutline,
} from '@vicons/ionicons5'
import { api, resetBridge, on } from '../lib/bridge'
import { useMessage } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { catLabel, statusText } from '../lib/i18n'

const message = useMessage()
const { t, locale } = useI18n()
void locale
const status = ref(null)
const loading = ref(true)
const report = ref(null)
const space = ref(null)
const savingReport = ref(false)
// 渐进加载：三块数据各自独立到位，首屏壳不等于最慢的接口
const loadingStatus = ref(true)
const loadingReport = ref(true)
const loadingSpace = ref(true)
const rankTab = ref('dirs') // 'dirs' | 'big' | 'new'

async function saveReport() {
  savingReport.value = true
  try {
    const r = await api('save_weekly_report')
    if (r.ok) message.success(t('dashboard.weekSaved', { n: r.path.split(/[\\/]/).pop() }))
    else message.error(r.error || t('dashboard.saveFail'))
  } catch (e) {
    message.error(String(e))
  }
  savingReport.value = false
}

async function refresh() {
  loading.value = true
  loadingStatus.value = loadingReport.value = loadingSpace.value = true
  api('get_status')
    .then((r) => { status.value = r })
    .catch((e) => { status.value = { error: String(e) } })
    .finally(() => { loadingStatus.value = false; loading.value = false })
  api('weekly_report')
    .then((r) => { report.value = r })
    .catch(() => { report.value = null })
    .finally(() => { loadingReport.value = false })
  api('space_analysis')
    .then((r) => { space.value = r })
    .catch(() => { space.value = null })
    .finally(() => { loadingSpace.value = false })
}
async function retry() {
  resetBridge()
  await refresh()
}
const libStats = ref(null)
async function loadLib() {
  try { libStats.value = await api('lib_stats') } catch (e) { /* 忽略，稍后重试 */ }
}

let offOllamaReady = null
let lastLoadedAt = 0
onMounted(() => {
  offOllamaReady = on('ollama_ready', refresh)
  lastLoadedAt = Date.now()
  refresh()
  loadLib()
})
onActivated(() => {
  if (Date.now() - lastLoadedAt > 2500) {
    lastLoadedAt = Date.now()
    refresh()
    loadLib()
  }
})
onUnmounted(() => { if (offOllamaReady) offOllamaReady() })

const greeting = computed(() => {
  const h = new Date().getHours()
  if (h < 6) return t('dashboard.greet.night')
  if (h < 12) return t('dashboard.greet.morning')
  if (h < 14) return t('dashboard.greet.noon')
  if (h < 18) return t('dashboard.greet.afternoon')
  return t('dashboard.greet.evening')
})
const dateStr = computed(() => {
  const d = new Date()
  const wd = t('dashboard.weekNames').split(',')[d.getDay()]
  return t('dashboard.weekDay', { m: d.getMonth() + 1, d: d.getDate(), w: wd })
})

function fmtSize(n) {
  if (n == null) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let v = Number(n) || 0
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++ }
  return (v >= 100 ? v.toFixed(0) : v.toFixed(1)) + ' ' + units[i]
}

function fmtNum(n) {
  if (n == null) return '—'
  return Number(n).toLocaleString()
}

function goto(k, tab = '') {
  const detail = tab ? { view: k, tab } : k
  window.dispatchEvent(new CustomEvent('fb-goto', { detail }))
}

// 类别专属克制桌面色板（兼容后端中文分类原值与英文键）
const CAT_COLORS = {
  图片: '#4f8ff7', image: '#4f8ff7',
  视频: '#8b6cf6', video: '#8b6cf6',
  文档: '#2ea078', doc: '#2ea078',
  代码: '#e59a38', code: '#e59a38',
  数据: '#38a3b8', data: '#38a3b8',
  压缩包: '#d96b78', archive: '#d96b78',
  音频: '#6c8c9e', audio: '#6c8c9e',
  安装包: '#4f6d9a', installer: '#4f6d9a',
  字体: '#8e7cc3', font: '#8e7cc3',
  其他: '#9aa5b1', other: '#9aa5b1',
}
function catColor(cat) {
  return CAT_COLORS[cat] || '#9aa5b1'
}

const spaceSegments = computed(() => {
  const list = space.value?.by_category || []
  const total = Number(space.value?.total || 0)
  if (!list.length || !total) return []
  return list
    .filter((c) => Number(c.size || 0) > 0)
    .map((c) => {
      const ratio = (Number(c.size) / total) * 100
      return {
        category: c.category,
        label: catLabel(c.category),
        size: Number(c.size),
        pct: ratio,
        pctText: ratio >= 1 ? `${Math.round(ratio)}%` : '<1%',
        color: catColor(c.category),
      }
    })
})

const SYS_NOISE_FILES = new Set(['pagefile.sys', 'hiberfil.sys', 'swapfile.sys', 'dumpstack.log.tmp'])
const bigFiles = computed(() => {
  const raw = report.value?.data?.big_files || []
  const cleaned = raw.filter((f) => !SYS_NOISE_FILES.has(String(f.name || '').toLowerCase()))
  return (cleaned.length ? cleaned : raw).slice(0, 6)
})
const topDirs = computed(() => (space.value?.by_dir || []).slice(0, 6))
const newFiles = computed(() => (report.value?.data?.new_sample || []).slice(0, 6))

function rowPct(size, list) {
  const max = Math.max(...(list || []).map((x) => Number(x.size || 0)), 1)
  return Math.max(4, Math.min(100, Math.round((Number(size || 0) / max) * 100)))
}

const llmOnline = computed(() => !!status.value?.llm?.chat?.ok)
const llmNeedsFix = computed(() => !status.value?.llm?.chat?.ok || !status.value?.llm?.embed?.ok)
</script>

<template>
  <div class="fb-dash-root">
  <div class="fb-page fb-dash-page" v-if="status && !status.error">
    <n-spin :show="loading">
      <!-- 1. 画布级轻量页头（去卡片化，拉开呼吸感） -->
      <header class="fb-dash-header">
        <div class="fb-dash-header-left">
          <div class="fb-dash-title-row">
            <h1 class="fb-dash-title">{{ t('dashboard.hello', { g: greeting }) }}</h1>
            <span class="fb-dash-pill" :class="{ 'is-api': status.llm?.mode === 'api' }">
              {{ status.llm?.mode === 'api' ? t('dashboard.badgeApi') : t('dashboard.badgeLocal') }}
            </span>
          </div>
          <p class="fb-dash-sub">
            {{ dateStr }} ·
            {{ status.llm?.mode === 'api' ? t('dashboard.subApi') : t('dashboard.subLocal') }}
          </p>
        </div>
        <div class="fb-dash-actions">
          <n-button size="small" secondary round @click="goto('files')">
            {{ t('dashboard.openSearch') }}
          </n-button>
          <n-button size="small" quaternary round @click="goto('knowledge')">
            {{ t('nav.knowledge') }}
          </n-button>
        </div>
      </header>

      <!-- 2. 四列等高 KPI 指标条（单一口径，不重复不打架） -->
      <section class="fb-kpi-grid">
        <div class="fb-kpi-card is-clickable" @click="goto('files')">
          <div class="fb-kpi-head">
            <span class="fb-kpi-label">{{ t('dashboard.statFiles') }}</span>
            <n-icon :component="FolderOpenOutline" size="16" class="fb-kpi-ico" />
          </div>
          <div class="fb-kpi-val">{{ fmtNum(libStats?.files) }}</div>
          <div class="fb-kpi-sub">
            {{ t('dashboard.libSub', { size: fmtSize(libStats?.total_size), n: status.watching ?? 0 }) }}
          </div>
        </div>

        <div class="fb-kpi-card is-clickable" @click="goto('settings', 'models')">
          <div class="fb-kpi-head">
            <span class="fb-kpi-label">{{ t('dashboard.statModel') }}</span>
            <span class="fb-status-dot" :class="llmOnline ? 'is-on' : 'is-off'"></span>
          </div>
          <div class="fb-kpi-val" :class="llmOnline ? 'is-accent' : 'is-dim'">
            {{ llmOnline ? t('dashboard.online') : t('dashboard.offline') }}
          </div>
          <div class="fb-kpi-sub fb-ellipsis">
            {{ statusText(status.llm?.chat, t('dashboard.unknown')) }}
          </div>
        </div>

        <div class="fb-kpi-card is-clickable" @click="goto('knowledge')">
          <div class="fb-kpi-head">
            <span class="fb-kpi-label">{{ t('dashboard.statChunks') }}</span>
            <n-icon :component="BookOutline" size="16" class="fb-kpi-ico" />
          </div>
          <div class="fb-kpi-val">{{ fmtNum(status.kb?.chunks ?? 0) }}</div>
          <div class="fb-kpi-sub">{{ t('nav.knowledge') }}</div>
        </div>

        <div class="fb-kpi-card">
          <div class="fb-kpi-head">
            <span class="fb-kpi-label">{{ t('dashboard.statNew') }}</span>
            <n-icon :component="TimeOutline" size="16" class="fb-kpi-ico" />
          </div>
          <div class="fb-kpi-val">{{ fmtNum(report?.data?.new_count ?? 0) }}</div>
          <div class="fb-kpi-sub">
            +{{ fmtSize(report?.data?.new_size ?? 0) }}
            <template v-if="report?.week_start"> · {{ report.week_start }}</template>
          </div>
        </div>
      </section>

      <!-- 3. 核心视觉卡：存储空间多段堆叠分布（拉升到首屏） -->
      <section class="fb-panel fb-space-panel">
        <div class="fb-panel-head">
          <div class="fb-panel-title-wrap">
            <h2 class="fb-panel-title">{{ t('dashboard.spaceTitle') }}</h2>
            <span class="fb-panel-hint">{{ t('dashboard.byCategory') }}</span>
          </div>
          <span v-if="space && space.total" class="fb-space-total">
            {{ fmtSize(space.total) }}
          </span>
        </div>

        <n-spin v-if="loadingSpace" :show="true" size="small">
          <div style="height:56px"></div>
        </n-spin>
        <div v-else-if="!spaceSegments.length" class="fb-empty-hint">
          {{ t('dashboard.spacePending') }}
        </div>
        <template v-else>
          <div class="fb-stacked-bar">
            <div v-for="seg in spaceSegments" :key="seg.category"
              class="fb-stacked-seg"
              :style="{ width: Math.max(seg.pct, 0.8) + '%', background: seg.color }"
              :title="`${seg.label}: ${fmtSize(seg.size)} (${seg.pctText})`">
            </div>
          </div>
          <div class="fb-space-legend">
            <div v-for="seg in spaceSegments" :key="seg.category" class="fb-legend-item">
              <span class="fb-legend-dot" :style="{ background: seg.color }"></span>
              <span class="fb-legend-name">{{ seg.label }}</span>
              <span class="fb-legend-val">{{ fmtSize(seg.size) }}</span>
              <span class="fb-legend-pct">{{ seg.pctText }}</span>
            </div>
          </div>
        </template>
      </section>

      <!-- 4. 双列等高 Bento 区：左热点排行 / 右模型接入与周报 -->
      <section class="fb-bento-2">
        <!-- 左卡：目录 / 大文件 / 本周新增 -->
        <div class="fb-panel fb-bento-card">
          <div class="fb-panel-head">
            <h2 class="fb-panel-title">{{ t('dashboard.weekTitle') }}</h2>
            <div class="fb-seg-tabs">
              <button type="button" class="fb-seg-btn" :class="{ 'is-active': rankTab === 'dirs' }"
                @click="rankTab = 'dirs'">{{ t('dashboard.topDirs') }}</button>
              <button type="button" class="fb-seg-btn" :class="{ 'is-active': rankTab === 'big' }"
                @click="rankTab = 'big'">{{ t('dashboard.topSize') }}</button>
              <button type="button" class="fb-seg-btn" :class="{ 'is-active': rankTab === 'new' }"
                @click="rankTab = 'new'">{{ t('dashboard.newList') }}</button>
            </div>
          </div>

          <div class="fb-rank-body">
            <template v-if="rankTab === 'dirs'">
              <div v-if="!topDirs.length" class="fb-empty-hint">{{ t('dashboard.spacePending') }}</div>
              <div v-for="d in topDirs" :key="d.dir" class="fb-rank-row" @click="api('open_path', d.dir)">
                <div class="fb-rank-fill" :style="{ width: rowPct(d.size, topDirs) + '%' }"></div>
                <span class="fb-rank-name" :title="d.dir">{{ d.dir }}</span>
                <span class="fb-rank-meta">{{ fmtSize(d.size) }}</span>
                <n-icon :component="ChevronForwardOutline" size="13" class="fb-rank-arrow" />
              </div>
            </template>

            <template v-else-if="rankTab === 'big'">
              <div v-if="!bigFiles.length" class="fb-empty-hint">{{ t('dashboard.weekPending') }}</div>
              <div v-for="f in bigFiles" :key="f.path" class="fb-rank-row" @click="api('open_path', f.path)">
                <div class="fb-rank-fill" :style="{ width: rowPct(f.size, bigFiles) + '%' }"></div>
                <span class="fb-legend-dot" :style="{ background: catColor(f.category) }"></span>
                <span class="fb-rank-name" :title="f.path">{{ f.name }}</span>
                <span class="fb-rank-meta">{{ catLabel(f.category) }} · {{ fmtSize(f.size) }}</span>
                <n-icon :component="ChevronForwardOutline" size="13" class="fb-rank-arrow" />
              </div>
            </template>

            <template v-else>
              <div v-if="!newFiles.length" class="fb-empty-hint">{{ t('dashboard.newCount') }}: 0</div>
              <div v-for="f in newFiles" :key="f.path" class="fb-rank-row" @click="api('open_path', f.path)">
                <div class="fb-rank-fill" :style="{ width: rowPct(f.size, newFiles) + '%' }"></div>
                <span class="fb-legend-dot" :style="{ background: catColor(f.category) }"></span>
                <span class="fb-rank-name" :title="f.path">{{ f.name }}</span>
                <span class="fb-rank-meta">{{ catLabel(f.category) }} · {{ fmtSize(f.size) }}</span>
                <n-icon :component="ChevronForwardOutline" size="13" class="fb-rank-arrow" />
              </div>
            </template>
          </div>
        </div>

        <!-- 右卡：模型接入与周报工具（干净键值表 + 贴底操作栏） -->
        <div class="fb-panel fb-bento-card">
          <div class="fb-panel-head">
            <div class="fb-panel-title-wrap">
              <n-icon :component="SparklesOutline" size="15" class="fb-kpi-ico" />
              <h2 class="fb-panel-title">{{ t('dashboard.llmTitle') }}</h2>
            </div>
            <span class="fb-dash-pill" :class="{ 'is-api': status.llm?.mode === 'api' }">
              {{ status.llm?.mode === 'api' ? t('dashboard.llmCloud') : t('dashboard.llmLocal') }}
            </span>
          </div>

          <div class="fb-kv-list">
            <div class="fb-kv-row">
              <span class="fb-kv-k">{{ t('dashboard.chat', { v: '' }).replace(/[：:]\s*$/, '') }}</span>
              <span class="fb-kv-v">
                <span class="fb-status-dot" :class="status.llm?.chat?.ok ? 'is-on' : 'is-err'"></span>
                <span class="fb-ellipsis">{{ statusText(status.llm?.chat, t('dashboard.unknown')) }}</span>
              </span>
            </div>
            <div class="fb-kv-row">
              <span class="fb-kv-k">{{ t('dashboard.embed', { v: '' }).replace(/[：:]\s*$/, '') }}</span>
              <span class="fb-kv-v">
                <span class="fb-status-dot" :class="status.llm?.embed?.ok ? 'is-on' : 'is-warn'"></span>
                <span class="fb-ellipsis">{{ statusText(status.llm?.embed, t('dashboard.notSet')) }}</span>
              </span>
            </div>
            <div class="fb-kv-row">
              <span class="fb-kv-k">Endpoint</span>
              <span class="fb-kv-v mono fb-kv-dim fb-ellipsis">
                {{ status.llm?.mode === 'api' ? (status.llm.api_base || t('dashboard.noBase')) : (status.ollama?.host || '') }}
              </span>
            </div>
            <div v-if="report?.week_start" class="fb-kv-row">
              <span class="fb-kv-k">{{ t('dashboard.weekTitle') }}</span>
              <span class="fb-kv-v fb-kv-dim">{{ t('dashboard.weekStart', { d: report.week_start }) }}</span>
            </div>
          </div>

          <div class="fb-bento-foot">
            <n-button v-if="llmNeedsFix" type="primary" size="small" round @click="goto('settings', 'models')">
              <template #icon><n-icon :component="SettingsOutline" /></template>
              {{ t('dashboard.goFix') }}
            </n-button>
            <n-button v-else size="small" secondary round @click="goto('settings', 'models')">
              <template #icon><n-icon :component="SettingsOutline" /></template>
              {{ t('dashboard.switchMode') }}
            </n-button>
            <n-button v-if="report && report.data" size="small" quaternary round :loading="savingReport" @click="saveReport">
              <template #icon><n-icon :component="DownloadOutline" /></template>
              {{ t('dashboard.saveHtml') }}
            </n-button>
          </div>
        </div>
      </section>

      <div class="fb-footnote">
        {{ t('dashboard.audit', { n: status.kb?.operations ?? 0 }) }}
        {{ t('dashboard.dbLine', { p: status.kb?.db_path ?? '' }) }}
      </div>
    </n-spin>
  </div>
  <div class="fb-page" v-else-if="loading">
    <n-spin :show="true" size="large">
      <div class="fb-dash-loading">
        <div>{{ t('dashboard.loading') }}</div>
        <div class="fb-dash-loading-sub">{{ t('dashboard.loadingSub') }}</div>
      </div>
    </n-spin>
  </div>
  <div class="fb-page" v-else-if="status && status.error">
    <n-result status="error" :title="t('dashboard.failTitle')"
      :description="t('dashboard.failDesc', { llm: status.llm?.chat?.ok === false ? t('dashboard.ollamaOff') : t('dashboard.notReady'), err: status.error })">
      <template #footer>
        <n-space>
          <n-button type="primary" @click="retry">{{ t('dashboard.retry') }}</n-button>
          <n-button quaternary @click="goto('settings')">{{ t('dashboard.openSettings') }}</n-button>
        </n-space>
      </template>
    </n-result>
  </div>
  </div>
</template>

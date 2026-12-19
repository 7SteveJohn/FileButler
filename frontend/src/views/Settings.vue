<script setup>
import { ref, computed, onMounted, onUnmounted, onActivated } from 'vue'
import { NButton, NTag, useMessage } from 'naive-ui'
import { api, on } from '../lib/bridge'
import { useI18n } from 'vue-i18n'
import { useSwitchLock } from '../composables/useSwitchLock'
import GeneralTab from '../components/settings/GeneralTab.vue'
import AiModelsTab from '../components/settings/AiModelsTab.vue'
import StorageTab from '../components/settings/StorageTab.vue'
import AdvancedTab from '../components/settings/AdvancedTab.vue'
import JobCenterDrawer from '../components/settings/JobCenterDrawer.vue'

const message = useMessage()
const { t } = useI18n()
const { switchBusy, withSwitchLock } = useSwitchLock()

const generalTabRef = ref(null)
const aiTabRef = ref(null)
const storageTabRef = ref(null)

// ---------- 4 分区导航与任务中心抽屉 ----------
const activeTab = ref('general')
const storageDot = ref(false)
const showJobCenter = ref(false)
const activeJobCount = ref(0)

const navItems = computed(() => [
  { key: 'general', title: t('settings.navGeneral'), sub: t('settings.navGeneralSub'), dot: false },
  { key: 'models', title: t('settings.navModels'), sub: t('settings.navModelsSub'), dot: false },
  { key: 'search', title: t('settings.navSearch'), sub: t('settings.navSearchSub'), dot: false },
  { key: 'storage', title: t('settings.navStorage'), sub: t('settings.navStorageSub'), dot: storageDot.value },
  { key: 'advanced', title: t('settings.navAdvanced'), sub: t('settings.navAdvancedSub'), dot: false },
])

const _SETTINGS_TABS = ['general', 'models', 'search', 'storage', 'advanced']
function normalizeTab(key) {
  if (!key) return ''
  const mapped = key === 'ai' ? 'models' : key
  return _SETTINGS_TABS.includes(mapped) ? mapped : ''
}
function selectTab(key) {
  const mapped = normalizeTab(key)
  if (!mapped) return
  activeTab.value = mapped
  if (mapped === 'models' || mapped === 'search') {
    aiTabRef.value?.loadProvider?.()
    refresh()
  }
}
function consumePendingTab() {
  const mapped = normalizeTab(window.__fbPendingSettingsTab)
  if (mapped) {
    window.__fbPendingSettingsTab = ''
    selectTab(mapped)
  }
}
function onSettingsTabEvent(e) {
  const mapped = normalizeTab(e && e.detail)
  if (mapped) {
    window.__fbPendingSettingsTab = ''
    selectTab(mapped)
  }
}
window.addEventListener('fb-settings-tab', onSettingsTabEvent)

// ---------- 跨分区共享状态（AI / Storage 共用） ----------
const status = ref(null)
const recommend = ref(null)
const modelsDetail = ref([])
const pullState = ref(null)

async function refresh() {
  try { status.value = await api('get_status') } catch (e) { /* 忽略 */ }
}

async function loadModels() {
  try { modelsDetail.value = (await api('list_models_detail')).models } catch (e) { /* 忽略 */ }
}

async function pull(model) {
  if (!model) return
  pullState.value = { model, pct: 0, status: t('settings.m.preparing') }
  await api('pull_model', model)
}

// ---------- 本地轻量搜图（Chinese-CLIP ONNX，AI 与 Storage 总览共享） ----------
const clipImg = ref(null)
const clipProg = ref(null)
const clipStarting = ref(false)
let clipPollTimer = null

async function loadClipImg() {
  try {
    clipImg.value = await api('clip_img_status')
    // 切页返回时若后台仍在扫描，自动恢复进度条
    const idxSt = clipImg.value?.indexing
    if (idxSt && idxSt.running) {
      clipProg.value = { i: idxSt.i || 0, n: idxSt.n || 0, name: idxSt.name || '' }
    } else if (!clipStarting.value) {
      clipProg.value = null
    }
    if (clipImg.value?.download?.downloading && !clipPollTimer) {
      clipPollTimer = setInterval(async () => {
        try {
          clipImg.value = await api('clip_img_status')
          if (!clipImg.value?.download?.downloading) {
            clearInterval(clipPollTimer); clipPollTimer = null
          }
        } catch (e) { clearInterval(clipPollTimer); clipPollTimer = null }
      }, 1000)
    }
  } catch (e) { /* 忽略 */ }
}

async function toggleClipImg(v) {
  await withSwitchLock('clipImg', async () => {
    clipImg.value = { ...(clipImg.value || {}), enabled: !!v }
    try { clipImg.value = await api('clip_img_toggle', !!v) } catch (e) { /* 忽略 */ }
  })
}

async function downloadClipImg() {
  await api('clip_img_download')
  loadClipImg()
}

async function deleteClipImg() {
  clipImg.value = await api('clip_img_delete')
}

async function scanClipImgNow() {
  if (clipStarting.value || clipProg.value) return
  clipStarting.value = true
  clipProg.value = { i: 0, n: 0, name: t('settings.clipPreparing') }
  try {
    const r = await api('clip_img_index_now')
    if (r && r.error) { clipProg.value = null; message.warning(r.error); return }
    if (r && r.done) { clipProg.value = null; message.info(t('settings.clipDone', { n: 0 })); return }
  } finally {
    clipStarting.value = false
  }
}

async function stopClipImgScan() {
  await api('clip_img_stop')
}

// ---------- Rerank 检索精排（AI 与 Storage 总览共享） ----------
const rerank = ref(null)
let rerankTimer = null

async function refreshRerank() {
  try { rerank.value = await api('rerank_status') } catch (e) { /* 忽略 */ }
}

async function toggleRerank(v) {
  await withSwitchLock('rerank', async () => {
    rerank.value = await api('set_rerank_enabled', v)
    if (v && !rerank.value.active) message.warning(t('settings.m.rerankNotReady'))
  })
}

async function rerankDownload() {
  const r = await api('rerank_download')
  if (r && r.ok === false) { message.error(r.error || t('settings.m.dlFailShort')); return }
  await refreshRerank()
  if (rerankTimer) clearInterval(rerankTimer)
  rerankTimer = setInterval(async () => {
    await refreshRerank()
    if (!rerank.value?.download?.downloading) {
      clearInterval(rerankTimer); rerankTimer = null
      if (rerank.value?.download?.error) message.error(t('settings.m.rerankDlFail', { e: rerank.value.download.error }))
      else if (rerank.value?.downloaded) message.success(t('settings.m.rerankReady'))
    }
  }, 1000)
}

async function rerankDelete() {
  await api('rerank_delete')
  message.success(t('settings.m.rerankDeleted'))
  refreshRerank()
}

// ---------- 全局事件订阅统一纳入 offs 卸载 ----------
const offs = []
offs.push(on('ollama_ready', () => { refresh(); loadModels() }))
offs.push(on('pull_start', (p) => { pullState.value = { model: p.model, pct: 0, status: t('settings.m.starting') } }))
offs.push(on('pull_progress', (p) => { pullState.value = p }))
offs.push(on('pull_done', (p) => {
  message.success(t('settings.m.pullDone', { m: p.model }))
  pullState.value = null
  refresh()
  loadModels()
  aiTabRef.value?.loadImgSem?.()
  if (recommend.value?.local?.model === p.model) {
    aiTabRef.value?.applyRecommendedModel?.(p.model)
  }
  window.dispatchEvent(new CustomEvent('fb-refresh'))
}))
offs.push(on('pull_error', (e) => { message.error(String(e)); pullState.value = null }))
offs.push(on('clip_img_progress', (d) => { clipProg.value = d }))
offs.push(on('clip_img_done', (d) => {
  clipProg.value = null
  if (d?.error) message.warning(d.error)
  else message.success(t('settings.clipDone', { n: d?.indexed || 0 }))
  loadClipImg()
}))

onMounted(() => {
  consumePendingTab()
  refresh()
  loadModels()
  loadClipImg()
  refreshRerank()
  api('recommend_model').then((r) => { recommend.value = r }).catch(() => {})
})

onActivated(() => {
  consumePendingTab()
  generalTabRef.value?.syncOnActivate?.()
  storageTabRef.value?.loadDbMaint?.()
  aiTabRef.value?.loadImgSem?.()
  aiTabRef.value?.loadProvider?.()
  loadClipImg()
  loadModels()
  refresh()
})

onUnmounted(() => {
  window.removeEventListener('fb-settings-tab', onSettingsTabEvent)
  offs.forEach((f) => f())
  if (clipPollTimer) { clearInterval(clipPollTimer); clipPollTimer = null }
  if (rerankTimer) { clearInterval(rerankTimer); rerankTimer = null }
})
</script>

<template>
  <div class="fb-page">
    <div class="set-shell">
      <aside class="set-nav">
        <div v-for="it in navItems" :key="it.key" class="set-nav-item"
          :class="{ 'is-active': activeTab === it.key }"
          @click="selectTab(it.key)">
          <div class="set-nav-title">
            <span>{{ it.title }}</span>
            <span v-if="it.dot" class="set-nav-dot"></span>
          </div>
          <div class="set-nav-sub">{{ it.sub }}</div>
        </div>
        <div class="set-nav-foot">
          <n-button size="small" secondary block @click="showJobCenter = true">
            <span>{{ t('settings.jobCenterBtn') }}</span>
            <n-tag v-if="activeJobCount > 0" size="tiny" round type="info" style="margin-left:6px">
              {{ activeJobCount }}
            </n-tag>
          </n-button>
        </div>
      </aside>

      <div class="set-main">
        <GeneralTab v-show="activeTab === 'general'" ref="generalTabRef" />
        <AiModelsTab v-show="activeTab === 'models' || activeTab === 'search'" ref="aiTabRef"
          :section="activeTab === 'search' ? 'search' : 'models'"
          :status="status" :recommend="recommend" :pull-state="pullState"
          :models-detail="modelsDetail"
          :clip-img="clipImg" :clip-prog="clipProg" :clip-starting="clipStarting"
          :clip-busy="!!switchBusy.clipImg"
          :rerank="rerank" :rerank-busy="!!switchBusy.rerank"
          @refresh="refresh" @refresh-models="loadModels"
          @refresh-onnx="() => { loadClipImg(); refreshRerank() }"
          @pull="pull" @goto-storage="selectTab('models')"
          @toggle-clip="toggleClipImg" @download-clip="downloadClipImg" @delete-clip="deleteClipImg"
          @scan-clip="scanClipImgNow" @stop-clip="stopClipImgScan"
          @toggle-rerank="toggleRerank" @download-rerank="rerankDownload" @delete-rerank="rerankDelete" />
        <StorageTab v-show="activeTab === 'storage'" ref="storageTabRef"
          :status="status" :models-detail="modelsDetail" :clip-img="clipImg" :rerank="rerank"
          @refresh="refresh" @refresh-models="loadModels"
          @refresh-onnx="() => { loadClipImg(); refreshRerank() }"
          @dot-change="(v) => (storageDot = v)"
          @download-clip="downloadClipImg" @delete-clip="deleteClipImg"
          @download-rerank="rerankDownload" @delete-rerank="rerankDelete" />
        <AdvancedTab v-show="activeTab === 'advanced'" />
      </div>
    </div>

    <JobCenterDrawer v-model:show="showJobCenter" @active-count="(n) => (activeJobCount = n)" />
  </div>
</template>

<style scoped>
.set-shell {
  display: flex;
  gap: 24px;
  align-items: flex-start;
  max-width: 1120px;
  margin: 0 auto;
}

.set-nav {
  width: 212px;
  flex: none;
  position: sticky;
  top: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  border-radius: 14px;
  background: var(--fb-card-bg, rgba(255, 255, 255, 0.72));
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
}

.set-nav-item {
  position: relative;
  padding: 10px 12px 10px 14px;
  border-radius: 10px;
  cursor: pointer;
  border: 1px solid transparent;
  transition: background .16s ease, border-color .16s ease, transform .12s ease;
}

.set-nav-item:hover {
  background: color-mix(in srgb, var(--fb-accent, #0a7d54) 7%, transparent);
}

.set-nav-item.is-active {
  background: color-mix(in srgb, var(--fb-accent, #0a7d54) 11%, var(--fb-card-bg, #ffffff));
  border-color: color-mix(in srgb, var(--fb-accent, #0a7d54) 24%, transparent);
}

.set-nav-item.is-active::before {
  content: '';
  position: absolute;
  left: 4px;
  top: 10px;
  bottom: 10px;
  width: 3px;
  border-radius: 3px;
  background: var(--fb-accent, #0a7d54);
}

.set-nav-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--fb-text, inherit);
}

.set-nav-sub {
  margin-top: 3px;
  font-size: 11.5px;
  line-height: 1.35;
  color: var(--fb-text-dim, rgba(127, 127, 127, 0.85));
}

.set-nav-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #f0a020;
  flex: none;
  box-shadow: 0 0 0 3px rgba(240, 160, 32, 0.18);
}

.set-nav-foot {
  margin-top: 6px;
  padding-top: 8px;
  border-top: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
}

.set-main {
  flex: 1;
  min-width: 0;
  max-width: 860px;
}

.set-main :deep(.n-card) {
  border-radius: 14px;
}

.set-main :deep(.n-card-header__main) {
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
</style>

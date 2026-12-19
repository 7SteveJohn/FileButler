<script setup>
import { h, ref, computed, watch, watchEffect, nextTick, onUnmounted, onMounted, onErrorCaptured } from 'vue'
import {
  NConfigProvider, NMessageProvider, NLayout, NLayoutSider, NLayoutContent,
  NMenu, NText, NButton, NIcon, NDropdown, NModal, NSpace, NAlert, NProgress,
  NRadioGroup, NRadioButton, NCheckbox,
  zhCN, dateZhCN, enUS, dateEnUS, darkTheme,
} from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { HomeOutline, FolderOpenOutline, BookOutline, SettingsOutline, ImagesOutline } from '@vicons/ionicons5'
import { THEMES, AUTO_KEY, loadThemeKey, saveThemeKey, resolveThemeKey, systemPrefersDark, onSystemThemeChange } from './lib/theme'
import { setLocale } from './lib/i18n'
import logoUrl from './assets/logo.png'
import QuickLauncher from './components/QuickLauncher.vue'
import Dashboard from './views/Dashboard.vue'
import Organizer from './views/Organizer.vue'
import Knowledge from './views/Knowledge.vue'
import Files from './views/Files.vue'
import Settings from './views/Settings.vue'

const _VIEWS = ['dashboard', 'files', 'organizer', 'knowledge', 'settings']
const view = ref('dashboard')
const collapsed = ref(false)

// 界面语言：naive-ui 自带组件（日期、空状态等）跟着一起切
const { t, locale } = useI18n()
const naiveLocale = computed(() => (locale.value === 'en' ? enUS : zhCN))
const naiveDateLocale = computed(() => (locale.value === 'en' ? dateEnUS : dateZhCN))

// 侧栏版本号：从后端读取（不再硬编码，避免发版忘改）
import { api, on, migrationStatus } from './lib/bridge'
const appVer = ref('…')
api('app_version').then((r) => (appVer.value = r.version)).catch(() => (appVer.value = ''))

// ---------- 主题系统（支持「跟随系统」） ----------
// 注意：pywebview 每次启动随机端口 → localStorage origin 变化，偏好必须
// 存后端（ui_state）。localStorage 只作为本会话的即时缓存。
const themeKey = ref(loadThemeKey())
const sysDark = ref(systemPrefersDark())
onSystemThemeChange((e) => { sysDark.value = e.matches })
const themeDef = computed(() => THEMES[resolveThemeKey(themeKey.value, sysDark.value)])
const naiveTheme = computed(() => (themeDef.value.dark ? darkTheme : null))

// 后端恢复 + 变更持久化
function loadUiState() {
  return api('get_ui_state').then(({ state, migrating }) => {
    if (migrating || !state) return
    if (state.lang) setLocale(state.lang, false)
    if (state.theme) themeKey.value = state.theme
    if (state.last_view && _VIEWS.includes(state.last_view)) view.value = state.last_view
    if (state.sider_collapsed != null) collapsed.value = state.sider_collapsed === '1'
    if (state.index_mode === 'fast' || state.index_mode === 'detailed') {
      onboardIndexMode.value = state.index_mode
    }
    showOnboarding.value = state.onboarded !== '1'
  }).catch(() => {})
}
loadUiState()

// ---------- v1 → v2 无损分库升级进度 ----------
const v2Mig = ref({ active: false, pct: 0, message: '', error: '' })
migrationStatus().then((st) => {
  if (st && st.active) {
    v2Mig.value = { active: true, pct: Number(st.pct || 0), message: st.message || '', error: '' }
  } else if (st && st.error) {
    v2Mig.value = { active: false, pct: 0, message: '', error: String(st.error) }
  }
}).catch(() => {})
on('v2_migration_progress', (ev) => {
  if (!ev) return
  v2Mig.value = { active: true, pct: Number(ev.pct || 0), message: ev.message || '', error: '' }
})
on('v2_migration_done', () => {
  v2Mig.value = { active: false, pct: 100, message: '', error: '' }
  loadUiState()
  refreshKey.value += 1
})
on('v2_migration_error', (ev) => {
  v2Mig.value = { active: false, pct: 0, message: '', error: (ev && ev.error) || 'Migration failed' }
})

watch(themeKey, (k) => { saveThemeKey(k); api('set_ui_state', 'theme', k).catch(() => {}) })
watch(view, (v) => { localStorage.setItem('fb_last_view', v); api('set_ui_state', 'last_view', v).catch(() => {}) })
watch(collapsed, (c) => {
  localStorage.setItem('fb_sider_collapsed', c ? '1' : '0')
  api('set_ui_state', 'sider_collapsed', c ? '1' : '0').catch(() => {})
})

// 主题 CSS 变量挂在文档根节点：teleport 到 body 的组件（灯箱/弹窗）也能拿到主题色
watchEffect(() => {
  const root = document.documentElement
  for (const [k, v] of Object.entries(themeDef.value.vars)) {
    root.style.setProperty(k, v)
  }
})

// 窗口 background_color 与后端记住的启动底色同步（frameless 下用于窗口边缘/启动帧）
watchEffect(() => {
  const t = themeDef.value
  const cap = t.caption || { bg: t.vars['--fb-body-bg'], fg: t.vars['--fb-side-text'] }
  api('set_titlebar_theme', !!t.dark, cap.bg, cap.fg).catch(() => {})
})

function setTheme(k) {
  if (k === AUTO_KEY) sysDark.value = resolveThemeKey(AUTO_KEY) === 'cyber'
  if (themeKey.value !== k) {
    themeKey.value = k
    window.dispatchEvent(new CustomEvent('fb-theme', { detail: k }))
  }
}

function onThemeEvent(e) {
  const k = e.detail
  if (!k || themeKey.value === k) return
  if (k === AUTO_KEY) sysDark.value = resolveThemeKey(AUTO_KEY) === 'cyber'
  themeKey.value = k
}

// 设置页「外观」卡片 / 快速唤起也会改主题
window.addEventListener('fb-theme', onThemeEvent)

// ---------- 后台编目活动指示器（标题栏） ----------
const scanning = ref(false)
on('lib_scan_start', () => { scanning.value = true })
on('lib_scan_done', () => { scanning.value = false })
on('lib_scan_error', () => { scanning.value = false })

// ---------- 页面滚动位置记忆（每页独立） ----------
const scrollEl = ref(null)
const scrollMap = {}
watch(view, (nv, ov) => {
  if (ov && scrollEl.value) scrollMap[ov] = scrollEl.value.scrollTop
  nextTick(() => {
    if (scrollEl.value) scrollEl.value.scrollTop = scrollMap[nv] || 0
  })
})

// ---------- 首次运行引导（标记存后端，跨重启稳定） ----------
const themeList = Object.values(THEMES)
const showOnboarding = ref(false)
const onboardRecDir = ref('')
const onboardUseRecDir = ref(true)
const onboardPerf = ref('low')
const onboardIndexMode = ref('detailed')
const onboardSaving = ref(false)

async function loadOnboardingHints() {
  try {
    const dk = await api('system_disks')
    if (dk && dk.current_on_system && dk.recommended_dir) {
      onboardRecDir.value = dk.recommended_dir
      onboardUseRecDir.value = true
    }
  } catch (e) { /* 忽略 */ }
  try {
    const rec = await api('recommend_model')
    const hw = rec && rec.hardware
    // 显存 <= 8GB 或内存 <= 16GB 默认推荐低占用档，避免首次建库卡顿
    if (hw && (!hw.gpu || hw.vram_gb <= 8 || hw.ram_gb <= 16)) {
      onboardPerf.value = 'low'
    } else {
      onboardPerf.value = 'balanced'
    }
  } catch (e) { /* 忽略 */ }
}

watch(showOnboarding, (v) => { if (v) loadOnboardingHints() })

async function finishOnboarding() {
  onboardSaving.value = true
  try {
    await api('set_index_perf_settings', onboardPerf.value).catch(() => {})
    await api('set_ui_state', 'index_mode', onboardIndexMode.value).catch(() => {})
    if (onboardRecDir.value && onboardUseRecDir.value) {
      await api('switch_data_dir', onboardRecDir.value, false, 'copy').catch(() => {})
    }
    await api('set_ui_state', 'onboarded', '1').catch(() => {})
    // 全新启动立即触发一次后台文件名编目，做到打开即用
    api('rescan_library').catch(() => {})
    // 若选择「详细索引库」，同时启动后台正文索引，开箱体验全文检索
    if (onboardIndexMode.value === 'detailed') {
      api('content_index_start').catch(() => {})
    }
  } finally {
    onboardSaving.value = false
    showOnboarding.value = false
    loadDiskStatus()
  }
}

// ---------- 全局磁盘水位预警横幅 ----------
const diskBanner = ref(null)
const clearingBannerThumbs = ref(false)
async function loadDiskStatus() {
  try {
    const st = await api('disk_status')
    if (st && (st.level === 'warn' || st.level === 'critical')) {
      diskBanner.value = st
    } else {
      diskBanner.value = null
    }
  } catch (e) { /* 忽略 */ }
}
async function clearBannerThumbs() {
  clearingBannerThumbs.value = true
  try {
    await api('clear_thumb_cache')
    await loadDiskStatus()
  } finally {
    clearingBannerThumbs.value = false
  }
}
onMounted(() => { loadDiskStatus() })

// ---------- 自绘标题栏（frameless 窗口） ----------
// 整条栏是 pywebview 拖拽区；logo/文字 pointer-events:none 保证 mousedown
// 直接命中栏本身（pywebview 的 drag_region_direct_target_only 只认直接命中）。
const maximized = ref(false)

function refreshMaximized() {
  api('win_state').then((r) => { maximized.value = !!r.maximized }).catch(() => {})
}

function winMin() { api('win_minimize').catch(() => {}) }

function winToggleMax() {
  api('win_toggle_maximize').then((r) => { if (r.ok) maximized.value = !!r.maximized }).catch(() => {})
}

function winClose() { api('win_close').catch(() => {}) }

function onTitleDblclick(e) {
  if (e.target.closest('.fb-tb-right')) return
  winToggleMax()
}

onMounted(() => {
  refreshMaximized()
  window.addEventListener('resize', refreshMaximized)
})

// 自定义 render-label：当前主题前显示 ✓（n-dropdown 2.45 没有 show-check 属性）
function renderThemeLabel(option) {
  return h('span', { class: 'fb-theme-opt' }, [
    h('span', { class: 'fb-theme-dot', style: { background: option.swatch } }),
    h('span', { class: 'fb-theme-opt-text' }, `${option.name} · ${option.desc}`),
    h('span', { class: 'fb-theme-opt-check' }, option.key === themeKey.value ? '✓' : ' '),
  ])
}

const themeOptions = computed(() => [
  { key: AUTO_KEY, swatch: 'linear-gradient(135deg,#f4f6f4 50%,#0b0e13 50%)',
    name: t('theme.auto'), desc: t('theme.autoDesc') },
  ...Object.values(THEMES).map((th) => ({
    key: th.key,
    swatch: th.swatch,
    name: t(`theme.${th.key}`),
    desc: t(`theme.${th.key}Desc`),
  })),
])

function renderIcon(icon) {
  return () => h(NIcon, null, { default: () => h(icon) })
}

const menuOptions = computed(() => ([
  { label: t('nav.dashboard'), key: 'dashboard', icon: renderIcon(HomeOutline) },
  { label: t('nav.files'), key: 'files', icon: renderIcon(ImagesOutline) },
  { label: t('nav.organizer'), key: 'organizer', icon: renderIcon(FolderOpenOutline) },
  { label: t('nav.knowledge'), key: 'knowledge', icon: renderIcon(BookOutline) },
  { label: t('nav.settings'), key: 'settings', icon: renderIcon(SettingsOutline) },
]))

// 标题栏面包屑：当前页面名
const viewLabel = computed(() => _VIEWS.includes(view.value) ? t('nav.' + view.value) : 'FileButler')

const components = { dashboard: Dashboard, files: Files, organizer: Organizer, knowledge: Knowledge, settings: Settings }

// 全局状态刷新事件与视图级错误边界（防止单页异常导致整个窗口白屏）
const refreshKey = ref(0)
const viewError = ref('')
function onGlobalRefresh() { viewError.value = ''; refreshKey.value++ }
function recoverView() { viewError.value = ''; refreshKey.value++ }
function navigateTo(target, tab = '') {
  if (!target || !_VIEWS.includes(target)) return
  viewError.value = ''
  if (target === 'settings' && tab) {
    window.__fbPendingSettingsTab = tab
    window.dispatchEvent(new CustomEvent('fb-settings-tab', { detail: tab }))
  }
  view.value = target
}
function onGotoView(e) {
  const d = e && e.detail
  if (typeof d === 'string') navigateTo(d)
  else if (d && typeof d === 'object') navigateTo(d.view, d.tab || '')
}
watch(view, () => { viewError.value = '' })
onErrorCaptured((err, _instance, info) => {
  console.error('[FileButler View Boundary]', info, err)
  viewError.value = String(err?.message || err || 'Unknown error').slice(0, 200)
  return false
})
window.addEventListener('fb-refresh', onGlobalRefresh)
window.addEventListener('fb-goto', onGotoView)
onUnmounted(() => {
  window.removeEventListener('fb-refresh', onGlobalRefresh)
  window.removeEventListener('fb-goto', onGotoView)
  window.removeEventListener('fb-theme', onThemeEvent)
  window.removeEventListener('resize', refreshMaximized)
})

// 接收后端 SendTo/右键 文件入库通知：dispatch 事件让 Files.vue 处理
// （App.vue 顶层不能 useMessage——Provider 还没渲染会 inject 失败导致白屏）
window.__fbSendToIngest = (names) => {
  if (!Array.isArray(names) || !names.length) return
  window.dispatchEvent(new CustomEvent('fb-goto', { detail: 'files' }))
  const text = names.length === 1
    ? t('toast.addedOne') + names[0]
    : t('toast.addedMany', { n: names.length })
  window.dispatchEvent(new CustomEvent('fb-toast', { detail: { type: 'success', text } }))
}
</script>

<template>
  <n-config-provider :locale="naiveLocale" :date-locale="naiveDateLocale"
    :theme="naiveTheme" :theme-overrides="themeDef.naive" style="height:100%">
    <n-message-provider>
      <div class="fb-root" :class="{ 'fb-dark': themeDef.dark }">
        <!-- 自绘标题栏（ZCode 风格）：左活动指示 / 中面包屑标题 / 右工具图标 + 窗口控制。
             刻意不放 logo：侧栏品牌区已有同一个图标 + 应用名，frameless 窗口里两处并排会重复 -->
        <div class="fb-titlebar pywebview-drag-region" @dblclick="onTitleDblclick">
          <div class="fb-tb-left">
            <span v-if="scanning" class="fb-tb-activity" :title="t('scanning.background')">
              <span class="fb-tb-spin"></span>{{ t('scanning.short') }}
            </span>
          </div>
          <div class="fb-tb-center">
            <svg class="fb-tb-crumb-ico" width="15" height="15" viewBox="0 0 16 16" fill="none">
              <path d="M1.5 4.5a1.5 1.5 0 0 1 1.5-1.5h3l1.5 1.8h6A1.5 1.5 0 0 1 15 6.3v5.2a1.5 1.5 0 0 1-1.5 1.5h-10A1.5 1.5 0 0 1 2 11.5Z"
                    stroke="currentColor" stroke-width="1.2" stroke-linejoin="round" />
            </svg>
            <span class="fb-tb-crumb">{{ viewLabel }}</span>
          </div>
          <div class="fb-tb-right" @mousedown.stop>
            <n-dropdown :value="themeKey" :options="themeOptions" :render-label="renderThemeLabel"
              trigger="click" :show-arrow="false" @select="(k) => setTheme(k)">
              <button class="fb-tb-btn" :title="t('theme.label')">
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                  <path d="M8 1.8a6.2 6.2 0 1 0 0 12.4c.9 0 1.4-.6 1.4-1.3 0-.4-.2-.7-.4-1-.2-.3-.4-.6-.4-1 0-.7.6-1.3 1.4-1.3h1.6a2.9 2.9 0 0 0 2.9-2.9A6.2 6.2 0 0 0 8 1.8Z" stroke="currentColor" stroke-width="1.2" />
                  <circle cx="5.2" cy="6.4" r="1" fill="currentColor" />
                  <circle cx="8.6" cy="4.6" r="1" fill="currentColor" />
                  <circle cx="11.4" cy="6.9" r="1" fill="currentColor" />
                </svg>
              </button>
            </n-dropdown>
            <span class="fb-tb-sep"></span>
            <button class="fb-tb-btn fb-win-btn" :title="t('win.minimize')" @click="winMin">
              <svg width="10" height="10" viewBox="0 0 10 10"><path d="M0 5h10" stroke="currentColor" stroke-width="1" /></svg>
            </button>
            <button class="fb-tb-btn fb-win-btn" :title="maximized ? t('win.restore') : t('win.maximize')" @click="winToggleMax">
              <svg v-if="!maximized" width="10" height="10" viewBox="0 0 10 10">
                <rect x="0.5" y="0.5" width="9" height="9" rx="1" fill="none" stroke="currentColor" stroke-width="1" />
              </svg>
              <svg v-else width="10" height="10" viewBox="0 0 10 10">
                <rect x="0.5" y="2.5" width="7" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1" />
                <path d="M2.5 2.5v-2h7v7h-2" fill="none" stroke="currentColor" stroke-width="1" />
              </svg>
            </button>
            <button class="fb-tb-btn fb-win-btn fb-win-close" :title="t('win.hideToTray')" @click="winClose">
              <svg width="10" height="10" viewBox="0 0 10 10"><path d="M0 0l10 10M10 0L0 10" stroke="currentColor" stroke-width="1" /></svg>
            </button>
          </div>
        </div>

        <n-layout has-sider class="fb-shell">
          <n-layout-sider
            class="fb-sider"
            :bordered="false"
            collapse-mode="width"
            :collapsed-width="64"
            :width="200"
            :collapsed="collapsed"
            show-trigger
            @collapse="collapsed = true"
            @expand="collapsed = false"
          >
            <div class="fb-brand">
              <img :src="logoUrl" class="fb-logo-img" alt="FileButler" />
              <div v-if="!collapsed">
                <div class="fb-brand-name">FileButler</div>
                <div class="fb-brand-sub">{{ t('brand.tagline') }}</div>
              </div>
            </div>
            <n-menu
              :value="view"
              :options="menuOptions"
              :collapsed="collapsed"
              :collapsed-width="64"
              :collapsed-icon-size="20"
              :inverted="!!themeDef.menuInverted"
              @update:value="(k) => (view = k)"
            />
            <div class="fb-side-footer">
              <span v-if="!collapsed" class="fb-version">v{{ appVer }} · {{ t('brand.localOnly') }}</span>
            </div>
          </n-layout-sider>
          <n-layout-content content-style="height:100%;overflow:auto" style="background:transparent">
            <!-- KeepAlive 切页保留状态；入场动效由 .fb-page CSS keyframes 驱动，避免 out-in 在隐藏/遮挡 WebView2 中卡死 -->
            <div ref="scrollEl" class="fb-view-scroll">
              <div v-if="diskBanner" style="padding:10px 18px 0">
                <n-alert :type="diskBanner.level === 'critical' ? 'error' : 'warning'" :bordered="false" closable
                  @close="diskBanner = null">
                  <n-space align="center" justify="space-between" style="width:100%">
                    <span>
                      {{ diskBanner.level === 'critical'
                        ? t('diskBanner.critical', { drive: diskBanner.drive, free: diskBanner.free_gb })
                        : t('diskBanner.warn', { drive: diskBanner.drive, free: diskBanner.free_gb }) }}
                    </span>
                    <n-space size="small">
                      <n-button size="tiny" type="primary" secondary @click="navigateTo('settings', 'storage')">
                        {{ t('diskBanner.goMigrate') }}
                      </n-button>
                      <n-button size="tiny" secondary :loading="clearingBannerThumbs" @click="clearBannerThumbs">
                        {{ t('diskBanner.clearThumbs') }}
                      </n-button>
                    </n-space>
                  </n-space>
                </n-alert>
              </div>
              <div v-if="viewError" class="fb-page" style="max-width:560px;margin:48px auto">
                <n-alert type="warning" :title="t('common.viewError')" :bordered="false">
                  <div style="margin:6px 0 12px;font-size:12.5px;opacity:.85">{{ viewError }}</div>
                  <n-button size="small" type="primary" @click="recoverView">{{ t('common.reloadView') }}</n-button>
                </n-alert>
              </div>
              <KeepAlive v-else :max="10">
                <component :is="components[view]" :key="view + '-' + refreshKey" />
              </KeepAlive>
            </div>
          </n-layout-content>
        </n-layout>

        <!-- Ctrl+K 快速唤起（全局） -->
        <QuickLauncher />

        <!-- v1 → v2 无损分库升级遮罩（仅首次升级旧版数据库时展示） -->
        <n-modal :show="v2Mig.active || !!v2Mig.error" preset="card" style="width:480px"
          :mask-closable="false" :closable="!!v2Mig.error" :title="t('migration.title')"
          @close="v2Mig.error = ''">
          <n-space vertical size="medium">
            <n-alert v-if="v2Mig.error" type="error" :bordered="false">
              {{ v2Mig.error }}
            </n-alert>
            <template v-else>
              <n-text depth="2" style="font-size:13px">{{ t('migration.desc') }}</n-text>
              <n-progress type="line" :percentage="Math.round(v2Mig.pct || 0)" :indicator-placement="'inside'" processing />
              <n-text depth="3" style="font-size:12px">{{ v2Mig.message || t('migration.preparing') }}</n-text>
              <n-alert type="info" :bordered="false" style="font-size:12px">
                {{ t('migration.safeNote') }}
              </n-alert>
            </template>
          </n-space>
        </n-modal>

        <!-- 首次运行引导 -->
        <n-modal :show="showOnboarding" preset="card" style="width:520px"
          :mask-closable="false" :closable="false" :title="t('onboarding.title')">
          <n-space vertical size="large">
            <n-space align="center">
              <img :src="logoUrl" style="width:44px;height:44px;border-radius:12px" alt="" />
              <n-text style="font-size:14px">{{ t('onboarding.subtitle') }}</n-text>
            </n-space>
            <n-space vertical size="small">
              <n-text depth="2">· {{ t('onboarding.bullet1') }}</n-text>
              <n-text depth="2">· {{ t('onboarding.bullet2') }}</n-text>
              <n-text depth="2">· {{ t('onboarding.bullet3') }}</n-text>
            </n-space>
            <n-alert v-if="onboardRecDir" type="info" :bordered="false" :title="t('onboarding.diskRecTitle')">
              <n-checkbox v-model:checked="onboardUseRecDir">
                {{ t('onboarding.diskRecUse', { dir: onboardRecDir }) }}
              </n-checkbox>
            </n-alert>
            <div>
              <n-text depth="3" style="font-size:12px">{{ t('onboarding.indexModeTitle') }}</n-text>
              <div style="margin-top:8px">
                <n-radio-group v-model:value="onboardIndexMode" size="small">
                  <n-radio-button value="detailed">{{ t('onboarding.indexDetailed') }}</n-radio-button>
                  <n-radio-button value="fast">{{ t('onboarding.indexFast') }}</n-radio-button>
                </n-radio-group>
                <div style="margin-top:6px;font-size:12px;opacity:.68">
                  {{ onboardIndexMode === 'detailed' ? t('onboarding.indexDetailedDesc') : t('onboarding.indexFastDesc') }}
                </div>
              </div>
            </div>
            <div>
              <n-text depth="3" style="font-size:12px">{{ t('onboarding.perfTitle') }}</n-text>
              <div style="margin-top:8px">
                <n-radio-group v-model:value="onboardPerf" size="small">
                  <n-radio-button value="low">{{ t('onboarding.perfLow') }}</n-radio-button>
                  <n-radio-button value="balanced">{{ t('onboarding.perfBal') }}</n-radio-button>
                  <n-radio-button value="fast">{{ t('onboarding.perfFast') }}</n-radio-button>
                </n-radio-group>
              </div>
            </div>
            <div>
              <n-text depth="3" style="font-size:12px">{{ t('onboarding.pickTheme') }}</n-text>
              <n-space :size="10" style="margin-top:8px">
                <div v-for="th in themeList" :key="th.key" class="theme-card"
                  style="width:140px" :class="{ active: themeKey === th.key }" @click="setTheme(th.key)">
                  <div class="theme-preview" :style="{ background: th.naive.common.bodyColor }">
                    <div class="tp-side" :style="{ background: th.vars['--fb-sidebar-bg'] }">
                      <div class="tp-logo" :style="{ background: th.swatch }"></div>
                      <div class="tp-menu"></div>
                      <div class="tp-menu"></div>
                    </div>
                    <div class="tp-main">
                      <div class="tp-hero" :style="{ background: th.swatch }"></div>
                      <div class="tp-line"></div>
                    </div>
                  </div>
                  <div class="theme-card-body"><b>{{ t('theme.' + th.key) }}</b></div>
                </div>
              </n-space>
            </div>
            <n-button type="primary" block :loading="onboardSaving" @click="finishOnboarding">{{ t('onboarding.start') }}</n-button>
          </n-space>
        </n-modal>
      </div>
    </n-message-provider>
  </n-config-provider>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import {
  NCard, NButton, NSpace, NInput, NText, NTag, NSelect, NSwitch,
  NInputGroup, NPopconfirm, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { THEMES, AUTO_KEY, loadThemeKey, saveThemeKey } from '../../lib/theme'
import { useI18n } from 'vue-i18n'
import { LANGS, setLocale, currentLocale } from '../../lib/i18n'
import { useSwitchLock } from '../../composables/useSwitchLock'
import AboutUpdateCard from './AboutUpdateCard.vue'

const message = useMessage()
const { t } = useI18n()
const { switchBusy, withSwitchLock } = useSwitchLock()

// ---------- 界面语言 ----------
const lang = ref(currentLocale())
const langOptions = LANGS.map((l) => ({ label: l.label, value: l.key }))
function pickLang(k) {
  setLocale(k)
  lang.value = k
}

// ---------- 外观/主题（监听全局主题切换事件，防止从标题栏/Ctrl+K 切主题后本页卡片状态滞后） ----------
const themeKey = ref(loadThemeKey())
const themeList = Object.values(THEMES)

function pickTheme(k) {
  themeKey.value = k
  saveThemeKey(k)
  window.dispatchEvent(new CustomEvent('fb-theme', { detail: k }))
}

function syncThemeKey(e) {
  const k = e?.detail || loadThemeKey()
  if (k && themeKey.value !== k) themeKey.value = k
}

// ---------- 功能开关 ----------
const autoKb = ref(false)
const autostart = ref(false)
const autoStartOllama = ref(true)
const stopOllamaOnExit = ref(true)
const imagesByYear = ref(true)

async function loadToggles() {
  try {
    const st = await api('get_status')
    autoKb.value = st.auto_kb
    autoStartOllama.value = st.auto_start_ollama
    stopOllamaOnExit.value = st.stop_ollama_on_exit
    imagesByYear.value = st.images_by_year === '1'
  } catch (e) { /* 忽略 */ }
  try {
    const as = await api('autostart_status')
    autostart.value = as.enabled
  } catch (e) { /* 忽略 */ }
}

async function toggleAutoStartOllama(v) {
  await withSwitchLock('autoStartOllama', async () => {
    const prev = autoStartOllama.value
    autoStartOllama.value = v
    try {
      await api('set_auto_start_ollama', v)
      message.success(v ? t('settings.m.asoOn') : t('settings.m.asoOff'))
    } catch (e) {
      autoStartOllama.value = prev
      message.error(t('settings.m.setFail', { e: String(e) }))
    }
  })
}

async function toggleStopOllamaOnExit(v) {
  await withSwitchLock('stopOllamaOnExit', async () => {
    const prev = stopOllamaOnExit.value
    stopOllamaOnExit.value = v
    try {
      await api('set_stop_ollama_on_exit', v)
      message.success(v ? t('settings.m.sooOn') : t('settings.m.sooOff'))
    } catch (e) {
      stopOllamaOnExit.value = prev
      message.error(t('settings.m.setFail', { e: String(e) }))
    }
  })
}

async function toggleAutoKb(v) {
  await withSwitchLock('autoKb', async () => {
    const prev = autoKb.value
    autoKb.value = v
    try {
      await api('set_auto_kb', v)
      message.success(v ? t('settings.m.autoKbOn') : t('settings.m.autoKbOff'))
    } catch (e) {
      autoKb.value = prev
      message.error(t('settings.m.setFail', { e: String(e) }))
    }
  })
}

async function toggleAutostart(v) {
  await withSwitchLock('autostart', async () => {
    const r = await api('set_autostart', v)
    if (r.ok) {
      autostart.value = v
      message.success(v ? t('settings.m.autoStartOn') : t('settings.m.autoStartOff'))
    } else {
      message.error(t('settings.m.setFail', { e: r.error }))
    }
  })
}

async function toggleImagesByYear(v) {
  await withSwitchLock('imagesByYear', async () => {
    const prev = imagesByYear.value
    imagesByYear.value = v
    try {
      await api('set_images_by_year', v)
      message.success(v ? t('settings.m.yearOn') : t('settings.m.yearOff'))
    } catch (e) {
      imagesByYear.value = prev
      message.error(t('settings.m.setFail', { e: String(e) }))
    }
  })
}

// ---------- 全局热键 ----------
const hotkey = ref({ enabled: false, hotkey: 'Alt+Space' })

async function loadHotkey() {
  try { hotkey.value = await api('hotkey_status') } catch (e) { /* 忽略 */ }
}

async function toggleHotkey(v) {
  await withSwitchLock('hotkey', async () => {
    const r = await api('set_hotkey', v, hotkey.value.hotkey)
    if (r.ok) {
      hotkey.value.enabled = v
      message.success(v ? t('settings.m.hotkeyOn', { k: hotkey.value.hotkey }) : t('settings.m.hotkeyOff'))
    } else {
      message.error(t('settings.m.setFail', { e: r.error || '?' }))
    }
  })
}

async function saveHotkeyCombo() {
  if (!hotkey.value.hotkey.trim()) return message.warning(t('settings.m.hotkeyNeed'))
  const r = await api('set_hotkey', hotkey.value.enabled, hotkey.value.hotkey.trim())
  if (r.ok) message.success(t('settings.m.hotkeyApplied', { k: hotkey.value.hotkey.trim() }))
  else message.error(t('settings.m.setFail', { e: r.error || '?' }))
}

// ---------- 个人长期记忆（AI 偏好规则） ----------
const userMemoryEnabled = ref(true)
const userPrefList = ref([])
const newPrefText = ref('')
const prefAdding = ref(false)

async function loadUserMemory() {
  try {
    const [enRes, listRes] = await Promise.all([
      api('mem_get_enabled'),
      api('mem_list', 'active', '', ''),
    ])
    if (enRes && typeof enRes.enabled === 'boolean') userMemoryEnabled.value = enRes.enabled
    userPrefList.value = listRes?.facts || []
  } catch (e) { /* 忽略 */ }
}

async function toggleUserMemory(v) {
  await withSwitchLock('userMemory', async () => {
    const r = await api('mem_set_enabled', !!v)
    userMemoryEnabled.value = r ? !!r.enabled : !!v
    message.success(userMemoryEnabled.value ? t('settings.m.userMemoryOn') : t('settings.m.userMemoryOff'))
  })
}

async function addUserPref() {
  const txt = newPrefText.value.trim()
  if (!txt) return
  prefAdding.value = true
  try {
    const r = await api('mem_add', txt, 'hard', 'pref:output', true)
    if (r?.ok) {
      newPrefText.value = ''
      message.success(t('settings.m.prefAdded'))
      await loadUserMemory()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
  prefAdding.value = false
}

async function removeUserPref(fid) {
  if (!fid) return
  try {
    const r = await api('mem_forget', fid)
    if (r?.ok) {
      message.success(t('settings.m.prefRemoved'))
      await loadUserMemory()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
}

async function clearAllUserPrefs() {
  try {
    const r = await api('mem_forget_all')
    if (r?.ok) {
      message.success(t('settings.m.prefCleared'))
      await loadUserMemory()
    } else {
      message.warning(r?.error || 'Error')
    }
  } catch (e) { message.error(String(e)) }
}

// ---------- 自动整理（可选项） ----------
const autoOrganize = ref({ enabled: false, mode: 'report', root: '' })
const organizeModeOptions = computed(() => [
  { label: t('settings.orgReport'), value: 'report' },
  { label: t('settings.orgMove'), value: 'move' },
])

async function loadAutoOrganize() {
  try { autoOrganize.value = await api('auto_organize_status') } catch (e) { /* 忽略 */ }
}

async function toggleAutoOrganize(v) {
  await withSwitchLock('autoOrganize', async () => {
    const r = await api('set_auto_organize', v, autoOrganize.value.mode, autoOrganize.value.root)
    if (r.ok) {
      autoOrganize.value.enabled = v
      message.success(v ? t('settings.m.autoOrgOn') : t('settings.m.autoOrgOff'))
    } else message.error(t('settings.m.setFailShort'))
  })
}

async function changeOrganizeMode(mode) {
  await api('set_auto_organize', autoOrganize.value.enabled, mode, autoOrganize.value.root)
  autoOrganize.value.mode = mode
  message.success(mode === 'move' ? t('settings.m.orgModeMove') : t('settings.m.orgModeReport'))
}

async function pickOrganizeRoot() {
  const p = await api('pick_folder')
  if (p) {
    autoOrganize.value.root = p
    await api('set_auto_organize', autoOrganize.value.enabled, autoOrganize.value.mode, p)
    message.success(t('settings.m.orgRootSet'))
  }
}

function syncOnActivate() {
  themeKey.value = loadThemeKey()
  lang.value = currentLocale()
  loadUserMemory()
}

onMounted(() => {
  window.addEventListener('fb-theme', syncThemeKey)
  loadToggles()
  loadHotkey()
  loadAutoOrganize()
  loadUserMemory()
})
onUnmounted(() => window.removeEventListener('fb-theme', syncThemeKey))

defineExpose({ syncOnActivate })
</script>

<template>
  <n-space vertical size="large">
    <!-- 外观主题 -->
    <n-card :title="t('settings.appearanceTitle')">
      <n-space :size="14">
        <div class="theme-card" :class="{ active: themeKey === AUTO_KEY }" @click="pickTheme(AUTO_KEY)">
          <div class="theme-preview" style="background:#f4f6f4">
            <div class="tp-side" style="background:#1c2333">
              <div class="tp-logo" style="background:linear-gradient(135deg,#34d399,#818cf8)"></div>
              <div class="tp-menu"></div>
              <div class="tp-menu"></div>
            </div>
            <div class="tp-main">
              <div class="tp-hero" style="background:linear-gradient(135deg,#94a3b8,#334155)"></div>
              <div class="tp-line"></div>
            </div>
          </div>
          <div class="theme-card-body">
            <b>{{ t('theme.auto') }}</b>
            <span>{{ t('theme.autoDesc') }}</span>
            <n-tag v-if="themeKey === AUTO_KEY" size="tiny" round type="primary"
              style="margin-top:4px; width: fit-content;">{{ t('theme.current') }}</n-tag>
          </div>
        </div>
        <div v-for="th in themeList" :key="th.key" class="theme-card"
          :class="{ active: themeKey === th.key }" @click="pickTheme(th.key)">
          <div class="theme-preview" :style="{ background: th.naive.common.bodyColor }">
            <div class="tp-side" :style="{ background: th.vars['--fb-sidebar-bg'] }">
              <div class="tp-logo" :style="{ background: th.swatch }"></div>
              <div class="tp-menu"></div>
              <div class="tp-menu"></div>
              <div class="tp-menu"></div>
            </div>
            <div class="tp-main">
              <div class="tp-hero" :style="{ background: th.swatch }"></div>
              <div class="tp-line"></div>
              <div class="tp-line short"></div>
            </div>
          </div>
          <div class="theme-card-body">
            <b>{{ t('theme.' + th.key) }}</b>
            <span>{{ t('theme.' + th.key + 'Desc') }}</span>
            <n-tag v-if="themeKey === th.key" size="tiny" round type="primary"
              style="margin-top:4px; width: fit-content;">{{ t('theme.current') }}</n-tag>
          </div>
        </div>
      </n-space>
      <div style="border-top:1px solid var(--fb-border,#e8e8e8);margin:18px 0 14px"></div>
      <n-space align="center" :size="10">
        <n-text style="font-size:13px">{{ t('lang.label') }}</n-text>
        <n-select :value="lang" :options="langOptions" size="small" style="width:150px" @update:value="pickLang" />
        <n-text depth="3" style="font-size:12px">{{ t('lang.hint') }}</n-text>
      </n-space>
    </n-card>

    <!-- 常用行为与自动化 -->
    <n-card :title="t('settings.autoTitle')">
      <n-space vertical size="large">
        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="autostart" :loading="!!switchBusy.autostart" :disabled="!!switchBusy.autostart" @update:value="toggleAutostart" />
          <div>
            <n-text strong>{{ t('settings.autostart') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.autostartHint') }}</n-text>
          </div>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="hotkey.enabled" :loading="!!switchBusy.hotkey" :disabled="!!switchBusy.hotkey" @update:value="toggleHotkey" />
          <div>
            <n-text strong>{{ t('settings.hotkey') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.hotkeyHint', { k: hotkey.hotkey }) }}</n-text>
            <n-input-group style="margin-top:6px;max-width:300px">
              <n-input v-model:value="hotkey.hotkey" size="small" placeholder="Alt+Space" />
              <n-button size="small" @click="saveHotkeyCombo">{{ t('settings.hotkeyApply') }}</n-button>
            </n-input-group>
          </div>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="autoStartOllama" :loading="!!switchBusy.autoStartOllama" :disabled="!!switchBusy.autoStartOllama" @update:value="toggleAutoStartOllama" />
          <div>
            <n-text strong>{{ t('settings.autoStartOllama') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.autoStartOllamaHint') }}</n-text>
          </div>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="stopOllamaOnExit" :loading="!!switchBusy.stopOllamaOnExit" :disabled="!!switchBusy.stopOllamaOnExit" @update:value="toggleStopOllamaOnExit" />
          <div>
            <n-text strong>{{ t('settings.stopOllamaOnExit') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.stopOllamaOnExitHint') }}</n-text>
          </div>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="autoKb" :loading="!!switchBusy.autoKb" :disabled="!!switchBusy.autoKb" @update:value="toggleAutoKb" />
          <div>
            <n-text strong>{{ t('settings.autoKb') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.autoKbHint') }}</n-text>
          </div>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="imagesByYear" :loading="!!switchBusy.imagesByYear" :disabled="!!switchBusy.imagesByYear" @update:value="toggleImagesByYear" />
          <n-text>{{ t('settings.imgYear') }}</n-text>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="autoOrganize.enabled" :loading="!!switchBusy.autoOrganize" :disabled="!!switchBusy.autoOrganize" @update:value="toggleAutoOrganize" />
          <div style="flex:1">
            <n-text strong>{{ t('settings.autoOrg') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.autoOrgHint') }}</n-text>
            <n-space v-if="autoOrganize.enabled" style="margin-top:6px" size="small" align="center">
              <n-select :value="autoOrganize.mode" :options="organizeModeOptions" size="small"
                style="width:230px" @update:value="changeOrganizeMode" />
              <n-input :value="autoOrganize.root" :placeholder="t('settings.autoOrgPh')" readonly
                style="width:320px" class="mono">
                <template #suffix>
                  <n-button size="tiny" @click="pickOrganizeRoot">{{ t('settings.browse2') }}</n-button>
                </template>
              </n-input>
            </n-space>
          </div>
        </n-space>

        <n-space item-style="display:flex;align-items:center;gap:10px">
          <n-switch :value="userMemoryEnabled" :loading="!!switchBusy.userMemory" :disabled="!!switchBusy.userMemory" @update:value="toggleUserMemory" />
          <div>
            <n-text strong>{{ t('settings.userMemory') }}</n-text>
            <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.userMemoryHint') }}</n-text>
          </div>
        </n-space>

        <div class="pref-box">
          <div class="pref-head">
            <div>
              <n-text strong style="font-size:13px">{{ t('settings.aiPrefsTitle') }}</n-text>
              <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.aiPrefsHint') }}</n-text>
            </div>
            <n-popconfirm v-if="userPrefList.length > 0" @positive-click="clearAllUserPrefs">
              <template #trigger>
                <n-button size="tiny" type="error" quaternary>{{ t('settings.aiPrefsClearAll') }}</n-button>
              </template>
              {{ t('settings.aiPrefsClearConfirm') }}
            </n-popconfirm>
          </div>
          <div class="pref-input-row">
            <n-input v-model:value="newPrefText" size="small" clearable
              :placeholder="t('settings.aiPrefsPh')" @keyup.enter="addUserPref" />
            <n-button size="small" type="primary" secondary :loading="prefAdding"
              :disabled="!newPrefText.trim()" @click="addUserPref">
              {{ t('settings.add') }}
            </n-button>
          </div>
          <div v-if="userPrefList.length" class="pref-list">
            <div v-for="item in userPrefList" :key="item.fid" class="pref-row">
              <span class="pref-text">{{ item.text }}</span>
              <n-button size="tiny" quaternary type="error" @click="removeUserPref(item.fid)">×</n-button>
            </div>
          </div>
          <n-text v-else depth="3" style="font-size:12px">{{ t('settings.aiPrefsEmpty') }}</n-text>
        </div>
      </n-space>
    </n-card>

    <!-- 关于与更新 -->
    <AboutUpdateCard />
  </n-space>
</template>

<style scoped>
.pref-box {
  margin-left: 52px; padding: 12px 14px; border-radius: 10px;
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
  background: color-mix(in srgb, var(--fb-body-bg, #f4f6f4) 42%, var(--fb-card-bg, #ffffff));
  display: flex; flex-direction: column; gap: 10px;
}
.pref-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.pref-input-row { display: flex; align-items: center; gap: 8px; }
.pref-list { display: flex; flex-direction: column; gap: 6px; }
.pref-row {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 6px 10px; border-radius: 7px;
  background: var(--fb-card-bg, rgba(255, 255, 255, 0.78));
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.06));
}
.pref-text { flex: 1; min-width: 0; font-size: 12.5px; line-height: 1.5; word-break: break-word; }
</style>

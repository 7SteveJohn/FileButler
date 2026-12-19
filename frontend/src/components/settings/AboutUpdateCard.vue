<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import {
  NCard, NSpace, NText, NTag, NButton, NAlert, NProgress, NSelect, useMessage,
} from 'naive-ui'
import { api, on } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'

const message = useMessage()
const { t } = useI18n()

const about = ref(null)
const checkingUpdate = ref(false)
const updateInfo = ref(null)
const updateMirrorMode = ref('auto')
const updateMirrorOpts = computed(() => [
  { label: t('settings.updMirrorAuto'), value: 'auto' },
  { label: t('settings.updMirrorFast'), value: 'mirror' },
  { label: t('settings.updMirrorDirect'), value: 'direct' },
])

async function loadAbout() {
  try { about.value = await api('app_version') } catch (e) { /* 忽略 */ }
  try {
    const us = await api('get_update_settings')
    if (us && us.mode) updateMirrorMode.value = us.mode
  } catch (e) { /* 忽略 */ }
}

async function changeUpdateMirror(val) {
  updateMirrorMode.value = val
  try { await api('set_update_settings', val) } catch (e) { /* 忽略 */ }
}

async function checkUpdate() {
  checkingUpdate.value = true
  updateInfo.value = null
  try {
    updateInfo.value = await api('check_update')
    if (!updateInfo.value.outdated && !updateInfo.value.latest) {
      message.info(updateInfo.value.error || t('settings.m.checkFail'))
    }
  } catch (e) { message.error(t('settings.m.checkFailE', { e })) }
  checkingUpdate.value = false
}

// 下载 + 静默安装：下载进度走事件，装完由后端拉起安装器并退出本进程
const downloadingUpdate = ref(false)
const updatePct = ref(0)
const updateReady = ref(null)   // { path, version }
const updateOffs = []
updateOffs.push(on('update_progress', (p) => { updatePct.value = p.pct || 0 }))
updateOffs.push(on('update_done', (p) => {
  downloadingUpdate.value = false
  updateReady.value = p
  message.success(p.rollback
    ? t('settings.m.updReadyRb', { v: p.version })
    : t('settings.m.updReady', { v: p.version }))
}))
updateOffs.push(on('update_error', (e) => {
  downloadingUpdate.value = false
  updatePct.value = 0
  message.error(String(e))
}))
onUnmounted(() => updateOffs.forEach((f) => f()))

async function downloadUpdate() {
  downloadingUpdate.value = true
  updatePct.value = 0
  try {
    const r = await api('download_update')
    if (!r.ok) { downloadingUpdate.value = false; message.error(r.error || t('settings.m.dlFailShort')) }
  } catch (e) { downloadingUpdate.value = false; message.error(t('settings.m.dlFail', { e })) }
}

async function installUpdate() {
  if (!updateReady.value) return
  try {
    const r = await api('install_update', updateReady.value.path)
    if (!r.ok) message.error(r.error || t('settings.m.installFail', { e: '' }))
    else message.info(t('settings.m.installing'))
  } catch (e) { message.error(t('settings.m.installFail', { e })) }
}

// 回退：新版装坏了退回上一个正式版（复用同一套下载 + 静默安装）
const rollbackLoading = ref(false)
async function startRollback() {
  rollbackLoading.value = true
  try {
    const target = await api('rollback_target')
    if (!target.ok) { message.warning(target.error || t('settings.m.noRollback')); return }
    if (!window.confirm(t('settings.m.rollbackConfirm', { t: target.target, c: target.current }))) return
    const r = await api('download_rollback')
    if (!r.ok) { message.error(r.error || t('settings.m.dlFailShort')); return }
    downloadingUpdate.value = true
    updatePct.value = 0
  } catch (e) { message.error(t('settings.m.rollbackFail', { e })) }
  finally { rollbackLoading.value = false }
}

function openManualDownload() {
  if (updateInfo.value?.download) api('open_url', updateInfo.value.download)
}

onMounted(loadAbout)
</script>

<template>
  <n-card :title="t('settings.aboutTitle')">
    <n-space vertical>
      <n-space align="center">
        <n-text strong style="font-size:14px">{{ t('settings.aboutName') }}</n-text>
        <n-tag v-if="about" size="small" round type="info">v{{ about.version }}</n-tag>
        <n-button v-if="!checkingUpdate" size="tiny" secondary @click="checkUpdate">
          {{ t('settings.checkUpdate') }}
        </n-button>
        <n-button v-else size="tiny" secondary loading>{{ t('settings.checking') }}</n-button>
      </n-space>
      <n-alert v-if="updateInfo" :type="updateInfo.outdated ? 'warning' : 'success'" :bordered="false">
        <template #header>
          {{ updateInfo.outdated ? t('settings.updNew', { latest: updateInfo.latest, cur: updateInfo.current })
             : updateInfo.latest ? t('settings.updLatest', { cur: updateInfo.current }) : updateInfo.error }}
        </template>
        <template #default>
          <n-space v-if="updateInfo.outdated && updateInfo.download && !updateReady"
                   align="center" size="small">
            <n-button size="tiny" type="primary" :loading="downloadingUpdate"
                      @click="downloadUpdate">
              {{ downloadingUpdate ? t('settings.dlPct', { p: updatePct }) : t('settings.dlUpdate') }}
            </n-button>
            <n-button size="tiny" quaternary @click="openManualDownload">
              {{ t('settings.manual') }}
            </n-button>
          </n-space>
          <n-progress v-if="downloadingUpdate" :percentage="updatePct" :height="6"
                      :show-indicator="false" style="margin-top:8px" />
          <div v-if="updateInfo.notes" style="margin-top:6px">{{ updateInfo.notes }}</div>
        </template>
      </n-alert>
      <n-alert v-if="updateReady" type="success" :bordered="false">
        <n-space align="center" size="small">
          <n-text>{{ t('settings.ready', { v: updateReady.version }) }}</n-text>
          <n-button size="tiny" type="primary" @click="installUpdate">{{ t('settings.restartInstall') }}</n-button>
        </n-space>
      </n-alert>
      <n-space v-if="!updateReady" align="center" size="small">
        <n-button size="tiny" quaternary :loading="rollbackLoading" @click="startRollback">
          {{ t('settings.rollback') }}
        </n-button>
        <n-text depth="3" style="font-size:12px">{{ t('settings.rollbackHint') }}</n-text>
      </n-space>
      <n-space align="center" size="small">
        <n-text depth="3" style="font-size:12px">{{ t('settings.updMirrorLabel') }}：</n-text>
        <n-select :value="updateMirrorMode" :options="updateMirrorOpts" size="tiny"
          style="width:240px" @update:value="changeUpdateMirror" />
      </n-space>
      <n-text depth="3" style="font-size:12.5px">
        {{ t('settings.aboutDesc') }}
      </n-text>
    </n-space>
  </n-card>
</template>

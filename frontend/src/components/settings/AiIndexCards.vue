<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import {
  NSpace, NCard, NText, NSwitch, NTag, NButton, NProgress, NPopover, useMessage,
} from 'naive-ui'
import { api, on } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'
import { useSwitchLock } from '../../composables/useSwitchLock'

const message = useMessage()
const { t } = useI18n()
const { switchBusy, withSwitchLock } = useSwitchLock()

// ---------- AI 语义层精准圈地 ----------
const aiScope = ref(null)
const aiScopeBusy = ref(false)

async function loadAiScope() {
  try { aiScope.value = await api('get_ai_scope') } catch (e) { /* 忽略 */ }
}

async function toggleAiScopeDir(dirPath, checked) {
  await withSwitchLock(`scope:${dirPath}`, async () => {
    if (!aiScope.value || aiScopeBusy.value) return
    aiScopeBusy.value = true
    try {
      const next = (aiScope.value.dirs || [])
        .filter((d) => (d.path === dirPath ? checked : d.enabled))
        .map((d) => d.path)
      aiScope.value = await api('set_ai_scope', next)
      message.success(t('settings.aiScopeSaved'))
    } finally {
      aiScopeBusy.value = false
    }
  })
}

async function addAiScopeDir() {
  if (aiScopeBusy.value) return
  aiScopeBusy.value = true
  try {
    const r = await api('pick_ai_scope_dir')
    if (r && !r.cancelled && r.overview) {
      aiScope.value = r.overview
      message.success(t('settings.aiScopeSaved'))
    }
  } finally {
    aiScopeBusy.value = false
  }
}

async function resetAiScope() {
  if (aiScopeBusy.value) return
  aiScopeBusy.value = true
  try {
    aiScope.value = await api('reset_ai_scope')
    message.success(t('settings.aiScopeSaved'))
  } finally {
    aiScopeBusy.value = false
  }
}

// ---------- 全盘内容索引 ----------
const ci = ref(null)
const ciBusy = ref(false)
const ciRunning = computed(() => !!ci.value?.status?.running)
const ciPct = computed(() => ci.value?.status?.total
  ? Math.min(99.5, Math.round((ci.value.status.done || 0) / ci.value.status.total * 100))
  : 0)
const ciHasIndex = computed(() => !!ci.value?.status?.indexed?.docs)
const fmtMB = (n) => ((n || 0) / 1e6).toFixed(1) + ' MB'
const fmtBody = (n) => (n >= 1e6 ? fmtMB(n) : ((n || 0) / 1024).toFixed(0) + ' KB')

async function loadContentIndex() {
  try { ci.value = await api('content_index_status') } catch (e) { /* 忽略 */ }
}

async function ciStart() {
  ciBusy.value = true
  await api('content_index_start')
  await loadContentIndex()
  ciBusy.value = false
}

async function ciStop() {
  await api('content_index_stop')
  message.info(t('settings.m.stopReq'))
}

async function ciReset() {
  if (!window.confirm(t('settings.m.ciClearConfirm'))) return
  const r = await api('content_index_reset')
  if (r && r.ok === false) { message.error(r.error || t('settings.m.clearFail')); return }
  message.success(t('settings.m.ciCleared'))
  loadContentIndex()
}

const ciOffs = []
ciOffs.push(on('content_index_progress', (p) => {
  if (!ci.value) ci.value = { status: {}, plan: null }
  ci.value.status = { ...ci.value.status, ...p, running: true }
}))
ciOffs.push(on('content_index_done', (s) => {
  if (s.budget_hit) message.warning(t('settings.m.budgetHit'))
  else message.success(t('settings.m.ciDone', { ok: s.ok || 0, f: s.failed || 0 }))
  loadContentIndex()
}))
onUnmounted(() => ciOffs.forEach((f) => f()))

onMounted(() => {
  loadAiScope()
  loadContentIndex()
})
</script>

<template>
  <!-- AI 语义层精准圈地 -->
  <n-card :title="t('settings.aiScopeTitle')" v-if="aiScope">
    <n-space vertical size="medium">
      <n-text depth="3" style="font-size:12.5px">
        {{ t('settings.aiScopeHint', { kb: aiScope.min_img_kb, dim: aiScope.min_img_dim }) }}
      </n-text>
      <div class="set-scope-chips" v-if="aiScope.dirs && aiScope.dirs.length">
        <div v-for="d in aiScope.dirs" :key="d.path" class="set-scope-chip"
          :class="{ 'is-on': !!d.enabled }" :title="d.path"
          @click="toggleAiScopeDir(d.path, !d.enabled)">
          <n-switch size="small" :value="!!d.enabled"
            :loading="!!switchBusy['scope:' + d.path]"
            :disabled="aiScopeBusy || !!switchBusy['scope:' + d.path]"
            @click.stop @update:value="(v) => toggleAiScopeDir(d.path, v)" />
          <span class="set-scope-label">{{ d.label }}</span>
          <n-tag v-if="d.is_core" size="tiny" round type="success" :bordered="false">{{ t('settings.aiScopeCore') }}</n-tag>
          <n-text depth="3" style="font-size:11.5px">{{ d.doc_count }} / {{ d.img_count }}</n-text>
        </div>
      </div>
      <n-space align="center" justify="space-between" style="width:100%">
        <n-text depth="3" style="font-size:12px">
          {{ t('settings.aiScopeSummary', {
            docs: aiScope.total_docs,
            docMin: Math.max(1, Math.round((aiScope.est_doc_seconds || 0) / 60)),
            imgs: aiScope.total_imgs,
            imgMin: Math.max(1, Math.round((aiScope.est_img_seconds || 0) / 60)),
          }) }}
        </n-text>
        <n-space :size="8">
          <n-button size="tiny" round type="primary" ghost :loading="aiScopeBusy" @click="addAiScopeDir">
            {{ t('settings.aiScopeAdd') }}
          </n-button>
          <n-button size="tiny" round quaternary :loading="aiScopeBusy" @click="resetAiScope">
            {{ t('settings.aiScopeReset') }}
          </n-button>
        </n-space>
      </n-space>
    </n-space>
  </n-card>

  <!-- 全盘内容索引 -->
  <n-card>
    <template #header>
      {{ t('settings.ciTitle') }}<n-popover trigger="hover" placement="right-start" :style="{ maxWidth: '440px' }">
        <template #trigger>
          <n-button text size="tiny" style="font-size:12px;padding:0 0 0 4px;vertical-align:middle">ⓘ</n-button>
        </template>
        <div>{{ t('settings.ciHint') }}</div>
        <div style="margin-top:6px">{{ t('settings.ciHint2') }}</div>
      </n-popover>
    </template>
    <n-space vertical size="small">
      <n-space size="small" align="center" style="margin-top:4px">
        <n-button size="small" type="primary" ghost :disabled="ciRunning" :loading="ciBusy"
          @click="ciStart">{{ ciRunning ? t('settings.ciRunning') : t('settings.ciStart') }}</n-button>
        <n-button size="small" :disabled="!ciRunning" @click="ciStop">{{ t('settings.ciStop') }}</n-button>
        <n-button size="small" quaternary type="error" :disabled="ciRunning || !ciHasIndex"
          @click="ciReset">{{ t('settings.ciReset') }}</n-button>
        <n-button size="small" quaternary @click="loadContentIndex">{{ t('settings.refresh') }}</n-button>
      </n-space>
      <n-progress v-if="ciRunning && ci?.status?.total" type="line" :percentage="ciPct"
        :show-indicator="false" :height="5" :border-radius="3" processing />
      <n-text depth="3" style="font-size:12px">
        {{ t('settings.ciStat', { ok: ci?.status?.indexed?.ok ?? 0 }) }}
        {{ t('settings.ciBody', { b: fmtBody(ci?.status?.indexed?.body_bytes ?? 0) }) }}
        {{ t('settings.ciFail', { f: ci?.status?.indexed?.failed ?? 0 }) }}
        <span v-if="ciRunning && ci?.status?.total"> · {{ ciPct }}%</span>
      </n-text>
      <n-text v-if="ci?.plan" depth="3" style="font-size:12px">
        {{ t('settings.ciPlan', { c: ci.plan.candidates, w: ci.plan.will_index }) }}
        {{ t('settings.ciBudget', { d: ci.plan.budget.max_docs, b: (ci.plan.budget.max_body_bytes / 1e9).toFixed(1) }) }}
      </n-text>
      <n-text v-if="ci?.status?.budget_hit || (ci?.plan && ci.plan.budget.docs_left === 0)"
        type="warning" style="font-size:12px">
        {{ t('settings.ciBudgetHit') }}
      </n-text>
    </n-space>
  </n-card>
</template>

<style scoped>
.set-scope-chips { display: flex; flex-wrap: wrap; gap: 8px; }
.set-scope-chip {
  display: inline-flex; align-items: center; gap: 7px; padding: 6px 12px;
  border-radius: 999px; cursor: pointer;
  border: 1px solid var(--fb-border, rgba(127, 127, 127, 0.2));
  background: var(--fb-card-bg, transparent);
  transition: border-color .15s ease, background .15s ease, transform .12s ease;
}
.set-scope-chip:hover {
  transform: translateY(-1px);
  border-color: color-mix(in srgb, var(--fb-accent, #0a7d54) 36%, transparent);
}
.set-scope-chip.is-on {
  border-color: color-mix(in srgb, var(--fb-accent, #0a7d54) 42%, transparent);
  background: color-mix(in srgb, var(--fb-accent, #0a7d54) 9%, var(--fb-card-bg, #ffffff));
}
.set-scope-label { font-size: 12.5px; font-weight: 500; }
</style>

<script setup>
import { ref, computed, watch } from 'vue'
import {
  NCard, NSpace, NAlert, NButton, NPopover, NText, NTag, NInput, NSelect,
  NSwitch, NDescriptions, NDescriptionsItem, NCollapse, NCollapseItem, NProgress, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  status: { type: Object, default: null },
  recommend: { type: Object, default: null },
  pullState: { type: Object, default: null },
})
const emit = defineEmits(['refresh', 'pull'])

const message = useMessage()
const { t, te } = useI18n()

const ollamaMode = computed(() => props.status?.llm?.mode === 'ollama')
const ollamaDown = computed(() => ollamaMode.value && !props.status?.ollama?.running)
const apiNoKey = computed(() => props.status?.llm?.chat?.code === 'api_no_key')
const hasApiConfig = computed(() => {
  const l = props.status?.llm
  return !!(l && l.api_base && l.has_key && l.api_chat_model)
})
const apiSwitching = ref(false)

async function switchToApi() {
  const l = props.status?.llm
  if (!l) return
  apiSwitching.value = true
  const r = await api('save_llm_provider', 'api', l.api_base, '',
    l.api_chat_model, l.embed_source, l.api_embed_model)
  apiSwitching.value = false
  if (r.ok) {
    const embedOk = r.summary?.embed?.ok
    if (embedOk) message.success(t('settings.switchedApi'))
    else message.warning(t('settings.switchedApiNoEmbed'))
    emit('refresh')
  } else message.error(t('settings.m.setFail', { e: r.error || '?' }))
}

const host = ref('')
const chatModel = ref('')
const chatModelOptions = ref([])
const keepAlive = ref('30m')
const preload = ref(false)
const numCtx = ref('8192')
const ocrModel = ref('')
const modelsDir = ref('')
const showOcrFallback = ref(false)

watch(() => props.status, (st) => {
  if (!st) return
  host.value = st.ollama.host
  chatModel.value = st.chat_model
  keepAlive.value = st.ollama_keep_alive || '30m'
  preload.value = !!st.ollama_preload
  numCtx.value = st.ollama_num_ctx || '8192'
  ocrModel.value = st.ocr_model || ''
  modelsDir.value = st.ollama_models_dir || ''
  const opts = []
  for (const m of (st.ollama.models || [])) {
    if (!m.startsWith('bge') && !m.startsWith('qwen3-embedding')) {
      opts.push({ label: m, value: m })
    }
  }
  chatModelOptions.value = opts
}, { immediate: true })

const keepAliveOptions = computed(() => [
  { label: t('settings.keep5'), value: '5m' },
  { label: t('settings.keep30'), value: '30m' },
  { label: t('settings.keep60'), value: '1h' },
  { label: t('settings.keepForever'), value: '-1' },
])
const numCtxOptions = computed(() => [
  { label: t('settings.ctx4096'), value: '4096' },
  { label: t('settings.ctx8192'), value: '8192' },
  { label: '16384', value: '16384' },
  { label: '32768', value: '32768' },
  { label: t('settings.ctxDefault'), value: '0' },
])

const recLine = computed(() => {
  const r = props.recommend?.local
  if (!r) return ''
  const rk = r.reason_code ? 'settings.' + r.reason_code : ''
  const nk = r.tier ? 'settings.tier.' + r.tier : ''
  const reason = rk && te(rk) ? t(rk, r.reason_args || {}) : (r.reason || '')
  const note = nk && te(nk) ? t(nk) : (r.note || '')
  return [reason, note].filter(Boolean).join(' · ')
})

// 2026-12 优雅留白模型中心：默认仅展示 3 张主力轻卡，重型/进阶模型收进折叠区
const OCR_PULL_MODEL = 'longwayxu/xiaomi-ocr-0:bf16'
const OCR_FALLBACK_MODEL = 'glm-ocr:q8_0'

const primaryModelCards = computed(() => [
  { id: 'qwen3.5:2b', size: '~3 GB', role: t('settings.modelRole2b') },
  { id: 'qwen3.5:4b', size: '~4 GB', role: t('settings.modelRole4b') },
  { id: 'qwen3.5:9b', size: '~7 GB', role: t('settings.modelRole9b') },
])

const advancedModelCards = computed(() => [
  { id: 'qwen3.8:27b', size: '~18 GB', role: t('settings.advRole27b') },
  { id: 'qwen3.6:35b', size: '~22 GB MoE', role: t('settings.advRole35b') },
  { id: 'qwen3-embedding:0.6b', size: '~639 MB', role: t('settings.advRoleEmb06') },
  { id: 'qwen3-embedding:4b', size: '~2.5 GB', role: t('settings.advRoleEmb4') },
  { id: 'qwen3-vl:8b-instruct', size: '~6.2 GB', role: t('settings.advRoleVl8') },
])

function isInstalled(modelId, byBase = false) {
  const models = props.status?.ollama?.models || []
  if (byBase) {
    const base = modelId.split(':')[0]
    return models.some((m) => m === modelId || m.split(':')[0] === base)
  }
  return models.some((m) => m === modelId || (!modelId.includes(':') && m === `${modelId}:latest`))
}

const ocrModelInstalled = computed(() => {
  if (!ocrModel.value || !props.status) return true
  return isInstalled(ocrModel.value, true)
})
const ocrCardInstalled = computed(() => !!props.status && isInstalled(OCR_PULL_MODEL, true))
const ocrFallbackInstalled = computed(() => !!props.status && isInstalled(OCR_FALLBACK_MODEL, true))

async function saveOllama() {
  await api('save_ollama_settings', host.value, chatModel.value, keepAlive.value, preload.value, numCtx.value, ocrModel.value)
  message.success(t('settings.m.saved'))
  emit('refresh')
  window.dispatchEvent(new CustomEvent('fb-refresh'))
}

async function applyRecommendedModel(model) {
  chatModel.value = model
  await saveOllama()
}

async function useModelsDir(p) {
  modelsDir.value = p
  await saveModelsDir()
}

async function pickModelsDir() {
  const p = await api('pick_folder')
  if (p) await useModelsDir(p)
}

async function saveModelsDir() {
  const r = await api('set_ollama_models_dir', modelsDir.value)
  if (r && r.ok) {
    message.success(t('settings.m.saved'))
    emit('refresh')
    return
  }
  message.error(t('settings.m.dirFail', { e: (r && r.error) || '' }))
}

function pullModel(m) {
  emit('pull', m)
}

async function installOllama() {
  await api('open_url', 'https://ollama.com/download/windows')
  message.info(t('settings.m.ollamaOpened'))
}

const WINGET_CMD = 'winget install --id Ollama.Ollama -e'
async function copyWingetCmd() {
  try {
    await navigator.clipboard.writeText(WINGET_CMD)
    message.success(t('settings.m.wingetCopied'))
  } catch (e) { message.error(t('settings.m.wingetCopyFail')) }
}

function toggleOcrFallback() {
  showOcrFallback.value = !showOcrFallback.value
}

defineExpose({ applyRecommendedModel })
</script>

<template>
  <n-card :title="t('settings.ollamaTitle')">
    <!-- 保留动态 key（见 commit e0430cb）：Naive UI 异步切换 v-if 分支时防止重复插入子节点 -->
    <n-space vertical size="large" :key="'ollama-' + (status?.ollama ? (status.ollama.models?.length ?? 0) + '-' + (status.ollama.running ? 1 : 0) + '-' + (status.llm?.mode || '') : 'init')">
      <n-alert v-if="ollamaDown" :type="hasApiConfig ? 'warning' : 'error'">
        {{ hasApiConfig
          ? t('settings.ollamaDownHasApi', { m: status.llm.api_chat_model })
          : t('settings.ollamaMissing') }}
        <n-button v-if="hasApiConfig" style="margin-left:12px" type="primary" size="small"
          :loading="apiSwitching" @click="switchToApi">{{ t('settings.switchToApi') }}</n-button>
        <n-popover trigger="click" placement="bottom-start" :width="380">
          <template #trigger>
            <n-button style="margin-left:12px" :type="hasApiConfig ? 'default' : 'primary'" size="small">{{ t('settings.downloadInstall') }}</n-button>
          </template>
          <n-space vertical :size="10">
            <n-text strong>{{ t('settings.wingetLabel') }}</n-text>
            <n-text depth="3" style="font-size:12px">{{ t('settings.wingetHint') }}</n-text>
            <n-space align="center" :size="6">
              <code class="mono" style="padding:4px 8px;background:rgba(128,128,128,.14);border-radius:4px">{{ WINGET_CMD }}</code>
              <n-button size="tiny" tertiary @click="copyWingetCmd">{{ t('settings.copyCmd') }}</n-button>
            </n-space>
            <n-button size="small" tertiary @click="installOllama">{{ t('settings.openDownloadPage') }}</n-button>
          </n-space>
        </n-popover>
      </n-alert>
      <n-alert v-else-if="apiNoKey" type="warning">
        {{ t('settings.apiNoKey') }}
      </n-alert>
      <n-alert v-else-if="ollamaMode && status.ollama.model_dirs && status.ollama.model_dirs.length" type="warning">
        {{ t('settings.modelsDirMismatch') }}
        <div v-for="d in status.ollama.model_dirs" :key="d.path" style="margin-top:6px">
          <span class="mono">{{ d.path }}</span>
          <n-tag size="small" style="margin-left:6px">{{ t('settings.modelsFound', { n: d.n_models }) }}</n-tag>
          <n-button size="tiny" type="primary" style="margin-left:8px" @click="useModelsDir(d.path)">{{ t('settings.useThisDir') }}</n-button>
        </div>
      </n-alert>
      <n-alert v-else-if="ollamaMode && (!status.ollama.chat_ready || !status.ollama.embed_ready)" type="warning">
        {{ t('settings.ollamaNoModel') }}
        <n-tag v-if="!status.ollama.chat_ready" size="small">{{ t('settings.tagChat') }}</n-tag>
        <n-tag v-if="!status.ollama.embed_ready" size="small">{{ t('settings.tagEmbed') }}</n-tag>
        <span style="margin-left:8px">{{ t('settings.clickDownload') }}</span>
      </n-alert>

      <n-space item-style="display:flex;align-items:center;gap:8px">
        <n-text style="width:96px">{{ t('settings.host') }}</n-text>
        <n-input v-model:value="host" style="width:320px" class="mono" placeholder="http://127.0.0.1:11434" />
      </n-space>
      <n-space item-style="display:flex;align-items:center;gap:8px">
        <n-text style="width:96px">{{ t('settings.chatModel') }}</n-text>
        <n-select v-model:value="chatModel" :options="chatModelOptions" style="width:320px"
          :placeholder="t('settings.pickInstalled')" tag filterable />
        <n-button type="primary" @click="saveOllama">{{ t('settings.save') }}</n-button>
      </n-space>
      <n-space item-style="display:flex;align-items:center;gap:8px">
        <n-text style="width:96px;display:inline-flex;align-items:center;white-space:nowrap;flex:none">
          {{ t('settings.keepAlive') }}<n-popover trigger="hover" placement="top-start" :style="{ maxWidth: '420px' }">
            <template #trigger>
              <n-button text size="tiny" style="padding:0 0 0 3px;font-size:12px">ⓘ</n-button>
            </template>
            {{ t('settings.keepHint') }}
          </n-popover>
        </n-text>
        <n-select v-model:value="keepAlive" :options="keepAliveOptions" style="width:320px" />
        <n-switch v-model:value="preload" size="small">
          <template #suffix>{{ t('settings.preload') }}</template>
        </n-switch>
      </n-space>
      <n-space item-style="display:flex;align-items:center;gap:8px">
        <n-text style="width:96px;display:inline-flex;align-items:center;white-space:nowrap;flex:none">
          {{ t('settings.contextWin') }}<n-popover trigger="hover" placement="top-start" :style="{ maxWidth: '420px' }">
            <template #trigger>
              <n-button text size="tiny" style="padding:0 0 0 3px;font-size:12px">ⓘ</n-button>
            </template>
            {{ t('settings.ctxHint') }}
          </n-popover>
        </n-text>
        <n-select v-model:value="numCtx" :options="numCtxOptions" style="width:320px" />
      </n-space>
      <n-space item-style="display:flex;align-items:center;gap:8px">
        <n-text style="width:96px;display:inline-flex;align-items:center;white-space:nowrap;flex:none">
          {{ t('settings.ocrModel') }}<n-popover trigger="hover" placement="top-start" :style="{ maxWidth: '420px' }">
            <template #trigger>
              <n-button text size="tiny" style="padding:0 0 0 3px;font-size:12px">ⓘ</n-button>
            </template>
            {{ t('settings.ocrModelHint') }}
          </n-popover>
        </n-text>
        <n-select v-model:value="ocrModel" :options="chatModelOptions" style="width:320px"
          :placeholder="t('settings.ocrModelPh')" tag filterable clearable />
        <n-button type="primary" @click="saveOllama">{{ t('settings.save') }}</n-button>
      </n-space>
      <n-text v-if="!ocrModelInstalled" depth="3" style="font-size:12px">
        {{ t('settings.ocrModelMissing', { m: ocrModel }) }}
      </n-text>
      <n-space item-style="display:flex;align-items:center;gap:8px">
        <n-text style="width:96px;display:inline-flex;align-items:center;white-space:nowrap;flex:none">
          {{ t('settings.modelsDir') }}<n-popover trigger="hover" placement="top-start" :style="{ maxWidth: '420px' }">
            <template #trigger>
              <n-button text size="tiny" style="padding:0 0 0 3px;font-size:12px">ⓘ</n-button>
            </template>
            {{ t('settings.modelsDirHint') }}
          </n-popover>
        </n-text>
        <n-input v-model:value="modelsDir" style="width:320px" class="mono"
          :placeholder="t('settings.modelsDirPh')" />
        <n-button size="small" @click="pickModelsDir">{{ t('settings.browse') }}</n-button>
        <n-button type="primary" @click="saveModelsDir">{{ t('settings.save') }}</n-button>
      </n-space>

      <n-descriptions v-if="recommend" :column="3" bordered size="small" label-placement="left">
        <n-descriptions-item :label="t('settings.ram')">{{ recommend.config.ram_gb }} GB</n-descriptions-item>
        <n-descriptions-item :label="t('settings.gpu')">
          {{ recommend.config.gpu
            ? (recommend.config.gpu_name || recommend.config.vram_gb + ' GB')
            : t('settings.noGpu') }}
        </n-descriptions-item>
        <n-descriptions-item :label="t('settings.recModel')">
          <b class="mono">{{ recommend.local.model }}</b>{{ t('settings.approxGB', { n: recommend.local.size_gb }) }}
        </n-descriptions-item>
        <n-descriptions-item :label="t('settings.recReason')" :span="3">
          {{ recLine }}
        </n-descriptions-item>
      </n-descriptions>

      <n-text depth="3" style="font-size:12px;display:block">
        {{ t('settings.headroomTip') }}
      </n-text>

      <!-- 默认仅展示 3 张主力轻卡 + 向量模型 + 扫描件 OCR -->
      <div class="model-grid">
        <n-card v-for="mc in primaryModelCards" :key="mc.id" size="small" :title="mc.id">
          <template #header-extra>
            <n-space :size="4" align="center">
              <n-tag v-if="recommend && recommend.local.model === mc.id" size="tiny" type="success"
                :bordered="false">{{ t('settings.recTag') }}</n-tag>
              <n-tag v-if="isInstalled(mc.id)" type="success" size="small">{{ t('settings.installed') }}</n-tag>
              <n-button v-else size="small" type="primary" ghost @click="pullModel(mc.id)">
                {{ t('settings.downloadN', { size: mc.size }) }}
              </n-button>
            </n-space>
          </template>
          <n-text depth="3" style="font-size:12px">{{ mc.role }}</n-text>
        </n-card>
      </div>

      <div class="model-grid-two">
        <n-card size="small" :title="t('settings.embedTitle')">
          <template #header-extra>
            <n-tag v-if="status && status.ollama.embed_ready" type="success" size="small">{{ t('settings.installed') }}</n-tag>
            <n-button v-else size="small" type="primary" ghost @click="pullModel('bge-m3')">{{ t('settings.embedDownload') }}</n-button>
          </template>
        </n-card>
        <n-card size="small" :title="t('settings.ocrCardTitle')">
          <template #header-extra>
            <n-tag v-if="ocrCardInstalled" type="success" size="small">{{ t('settings.installed') }}</n-tag>
            <n-button v-else size="small" type="primary" ghost @click="pullModel(OCR_PULL_MODEL)">
              {{ t('settings.downloadN', { size: '~1.8 GB' }) }}
            </n-button>
          </template>
          <n-text depth="3" style="font-size:12px;display:block">{{ t('settings.ocrCardHint') }}</n-text>
          <div class="ocr-fallback-bar">
            <n-button text size="tiny" type="primary" @click="toggleOcrFallback">
              {{ showOcrFallback ? '▾' : '▸' }} {{ t('settings.ocrFallbackToggle') }}
            </n-button>
            <div v-if="showOcrFallback" class="ocr-fallback-body">
              <n-text depth="3" style="font-size:11.5px;flex:1;min-width:0">{{ t('settings.ocrFallbackHint') }}</n-text>
              <n-tag v-if="ocrFallbackInstalled" type="success" size="tiny">{{ t('settings.installed') }}</n-tag>
              <n-button v-else size="tiny" secondary @click="pullModel(OCR_FALLBACK_MODEL)">
                {{ t('settings.downloadN', { size: '~1.8 GB' }) }}
              </n-button>
            </div>
          </div>
        </n-card>
      </div>

      <!-- 进阶离线模型（默认收起） -->
      <n-collapse :default-expanded-names="[]" class="adv-collapse">
        <n-collapse-item :title="t('settings.advModelsTitle')" name="advanced">
          <n-text depth="3" style="font-size:12px;display:block;margin-bottom:10px">
            {{ t('settings.advModelsHint') }}
          </n-text>
          <div class="model-grid-two">
            <n-card v-for="am in advancedModelCards" :key="am.id" size="small" :title="am.id">
              <template #header-extra>
                <n-tag v-if="isInstalled(am.id)" type="success" size="small">{{ t('settings.installed') }}</n-tag>
                <n-button v-else size="tiny" type="primary" ghost @click="pullModel(am.id)">
                  {{ t('settings.downloadN', { size: am.size }) }}
                </n-button>
              </template>
              <n-text depth="3" style="font-size:12px">{{ am.role }}</n-text>
            </n-card>
          </div>
        </n-collapse-item>
      </n-collapse>

      <template v-if="pullState">
        <n-progress :percentage="Math.min(99, pullState.pct)" :show-indicator="false"
          :height="5" :border-radius="3" processing />
        <n-text depth="3" class="mono" style="font-size:12px">
          {{ pullState.model }} · {{ pullState.status }}
          {{ pullState.total ? '(' + (pullState.done / 1e9).toFixed(1) + ' / ' + (pullState.total / 1e9).toFixed(1) + ' GB)' : '' }}
          <span style="opacity:.7"> · {{ Math.min(99, pullState.pct) }}%</span>
        </n-text>
      </template>
    </n-space>
  </n-card>
</template>

<style scoped>
.model-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 10px;
}

.model-grid-two {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 10px;
}

.ocr-fallback-bar {
  margin-top: 8px;
  padding-top: 6px;
  border-top: 1px dashed var(--fb-border, rgba(127, 127, 127, 0.22));
}

.ocr-fallback-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 6px;
}

.adv-collapse {
  padding: 6px 12px;
  border-radius: 10px;
  border: 1px solid var(--fb-border, rgba(127, 127, 127, 0.16));
  background: color-mix(in srgb, var(--fb-body-bg, #f4f6f4) 36%, var(--fb-card-bg, #ffffff));
}
</style>

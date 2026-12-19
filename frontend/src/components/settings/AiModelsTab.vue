<script setup>
import { ref, computed, onMounted } from 'vue'
import {
  NSpace, NCard, NText, NSwitch, NButton, NTag, NProgress, NRadioGroup,
  NRadioButton, NInput, NIcon, NSelect, NPopover, NAlert, useMessage,
} from 'naive-ui'
import { EyeOutline, EyeOffOutline } from '@vicons/ionicons5'
import { api } from '../../lib/bridge'
import { statusText } from '../../lib/i18n'
import { useI18n } from 'vue-i18n'
import AiIndexCards from './AiIndexCards.vue'
import OllamaModelsCard from './OllamaModelsCard.vue'
import AiAdvancedCards from './AiAdvancedCards.vue'
import ModelHubCard from './ModelHubCard.vue'

const props = defineProps({
  section: { type: String, default: 'models' }, // 'models' | 'search'
  status: { type: Object, default: null },
  recommend: { type: Object, default: null },
  pullState: { type: Object, default: null },
  modelsDetail: { type: Array, default: () => [] },
  clipImg: { type: Object, default: null },
  clipProg: { type: Object, default: null },
  clipStarting: { type: Boolean, default: false },
  clipBusy: { type: Boolean, default: false },
  rerank: { type: Object, default: null },
  rerankBusy: { type: Boolean, default: false },
})
const emit = defineEmits([
  'refresh', 'refresh-models', 'refresh-onnx', 'pull', 'goto-storage',
  'toggle-clip', 'download-clip', 'delete-clip', 'scan-clip', 'stop-clip',
  'toggle-rerank', 'download-rerank', 'delete-rerank',
])

const message = useMessage()
const { t } = useI18n()

const ollamaCardRef = ref(null)
const advCardsRef = ref(null)
const ollamaModelsDir = computed(() => props.status?.ollama_models_dir || '')

const winOcrOk = computed(() => !!props.status?.winocr?.available)
const winOcrLangs = computed(() => (props.status?.winocr?.languages || []).join(' / ') || '-')

// ---------- 模型接入（本地 Ollama / 云端 API） ----------
const provider = ref(null)
const provMode = ref('ollama')
const provBase = ref('')
const provKey = ref('')
const provKeyMask = ref('')
const keyEditing = ref(false)
const keyInputRef = ref(null)
const keyRevealed = ref(false)
const savedKeyPlain = ref('')
const provChatModel = ref('')
const provEmbedSource = ref('follow')
const provEmbedModel = ref('')
const provPresets = ref([])
const provTesting = ref(false)
const provTestResult = ref(null)
const provSaving = ref(false)
const provModels = ref([])
const provFetching = ref(false)
const provDetecting = ref(false)

const embedSourceOptions = computed(() => [
  { label: t('settings.embFollow'), value: 'follow' },
  { label: t('settings.embLocal'), value: 'ollama' },
  { label: t('settings.embApi'), value: 'api' },
])

// Strata（本机 127.0.0.1:8080）无内置 /v1/embeddings，展示温和混搭提示
const isStrataSelected = computed(() => {
  const base = (provBase.value || '').trim().toLowerCase()
  const matched = provPresets.value.find((p) => p.value === provBase.value)
  if (matched?.no_embeddings) return true
  return /^https?:\/\/(127\.0\.0\.1|localhost):8080(\/|$)/.test(base)
})

const keyDisplay = computed(() => {
  if (keyEditing.value || provKey.value) return provKey.value
  if (keyRevealed.value) return savedKeyPlain.value
  return provKeyMask.value
})

function onKeyFocus() { keyInputRef.value?.select() }
function onKeyInput(v) {
  if (v.includes('****')) return
  keyEditing.value = true
  provKey.value = v
}
function onKeyBlur() {
  if (!provKey.value) keyEditing.value = false
}

async function toggleKeyReveal() {
  if (!keyRevealed.value && provKeyMask.value && !savedKeyPlain.value) {
    try {
      const r = await api('reveal_api_key')
      savedKeyPlain.value = r.key || ''
    } catch (e) { savedKeyPlain.value = '' }
  }
  keyRevealed.value = !keyRevealed.value
}

async function loadProvider() {
  try {
    provider.value = await api('llm_provider_status')
    const s = provider.value.summary
    provMode.value = s.mode
    provBase.value = s.api_base
    provKey.value = ''
    provKeyMask.value = s.api_key_masked || ''
    keyEditing.value = false
    savedKeyPlain.value = ''
    keyRevealed.value = false
    provChatModel.value = s.api_chat_model
    provEmbedSource.value = s.embed_source
    provEmbedModel.value = s.api_embed_model
    provPresets.value = provider.value.presets || []
  } catch (e) { /* 忽略 */ }
}

async function saveProvider() {
  provSaving.value = true
  const r = await api('save_llm_provider', provMode.value, provBase.value,
    provKey.value, provChatModel.value, provEmbedSource.value, provEmbedModel.value)
  provSaving.value = false
  if (r.ok) {
    message.success(t('settings.m.provSaved'))
    loadProvider()
    emit('refresh')
    window.dispatchEvent(new CustomEvent('fb-refresh'))
  } else {
    message.error(r.error || t('settings.saveFail2'))
  }
}

async function testProvider() {
  provTesting.value = true
  provTestResult.value = null
  provTestResult.value = await api('test_llm_provider')
  provTesting.value = false
}

async function fetchProvModels() {
  provFetching.value = true
  try {
    const r = await api('list_api_models', provBase.value, provKey.value)
    if (r.ok && r.models.length) {
      provModels.value = r.models
      message.info(t('settings.m.modelsGot', { n: r.models.length }))
    } else {
      provModels.value = []
      message.warning(r.error || t('settings.m.modelsEmpty'))
    }
  } catch (e) {
    message.error(String(e))
  } finally {
    provFetching.value = false
  }
}

async function detectLocal() {
  provDetecting.value = true
  try {
    const r = await api('detect_local_llm')
    const lm = r.lmstudio
    if (lm?.running) {
      provMode.value = 'api'
      provBase.value = lm.base
      provModels.value = lm.models || []
      if (lm.models?.length && !provChatModel.value) provChatModel.value = lm.models[0]
      message.success(t('settings.m.lmFound', { n: lm.models.length }))
      return
    }
    if (r.ollama?.running) {
      message.info(t('settings.ollamaLocal'))
      return
    }
    message.warning(t('settings.m.lmNotFound'))
  } finally {
    provDetecting.value = false
  }
}

function pickPreset(p) {
  provBase.value = p.value
  if (p.models && p.models.length) {
    provChatModel.value = p.models[0].name
    message.info(t('settings.m.filledModel', { m: p.models[0].name }))
  } else {
    message.info(t('settings.m.filledBase'))
  }
}

function setLocalEmbedSource() {
  provEmbedSource.value = 'ollama'
}

function onToggleClip(v) { emit('toggle-clip', v) }
function onDownloadClip() { emit('download-clip') }
function onScanClip() { emit('scan-clip') }
function onStopClip() { emit('stop-clip') }
function goStorage() { emit('goto-storage') }
function onRefresh() { emit('refresh') }
function onPull(m) { emit('pull', m) }
function onToggleRerank(v) { emit('toggle-rerank', v) }
function onDownloadRerank() { emit('download-rerank') }
function onDeleteRerank() { emit('delete-rerank') }

function loadImgSem() { advCardsRef.value?.loadImgSem?.() }
function applyRecommendedModel(m) { ollamaCardRef.value?.applyRecommendedModel?.(m) }

onMounted(loadProvider)

defineExpose({ loadProvider, loadImgSem, applyRecommendedModel })
</script>

<template>
  <div style="display:flex;flex-direction:column;gap:16px">
    <!-- 以图搜图（仅在「智能搜索」分区直接展示） -->
    <n-card v-if="section === 'search' && clipImg" :title="t('settings.clipTitle')">
      <n-space vertical size="small">
        <n-text depth="3" style="font-size:12.5px">{{ t('settings.clipHint') }}</n-text>
        <n-space align="center" :size="10" style="margin-top:4px">
          <n-switch :value="!!clipImg.enabled"
            :loading="clipBusy"
            :disabled="!clipImg.downloaded || clipBusy"
            @update:value="onToggleClip" />
          <template v-if="!clipImg.downloaded">
            <n-button size="small" type="primary" ghost :loading="clipImg.download?.downloading"
              @click="onDownloadClip">
              {{ clipImg.download?.downloading ? t('settings.clipDownloading') : t('settings.clipDownload') }}
            </n-button>
            <n-text v-if="clipImg.download?.downloading" depth="3" style="font-size:12px">
              {{ clipImg.download.pct }}% · {{ ((clipImg.download.done_bytes || 0) / 1048576).toFixed(0) }} MB
            </n-text>
            <n-text v-else-if="clipImg.download?.error" type="error" style="font-size:12px">
              {{ clipImg.download.error }}
            </n-text>
          </template>
          <template v-else>
            <n-tag size="small" round type="success">{{ t('settings.clipIndexed', { n: clipImg.indexed }) }}</n-tag>
            <n-tag v-if="clipImg.pending > 0" size="small" round>{{ t('settings.clipPending', { n: clipImg.pending }) }}</n-tag>
            <n-button v-if="!clipProg" size="small" type="primary" ghost
              :loading="clipStarting" :disabled="clipStarting" @click="onScanClip">
              {{ t('settings.clipScanNow') }}
            </n-button>
            <n-button v-else size="small" type="error" ghost @click="onStopClip">
              {{ t('settings.clipStop') }}
            </n-button>
            <n-button size="tiny" quaternary @click="goStorage">
              {{ t('settings.modelHubTitle') }} →
            </n-button>
          </template>
        </n-space>
        <n-text v-if="winOcrOk" depth="3" style="font-size:12px">
          {{ t('settings.ocrOk', { langs: winOcrLangs }) }}
        </n-text>
        <n-progress v-if="clipImg.download?.downloading" type="line" :percentage="clipImg.download.pct || 0"
          :height="6" processing />
        <template v-if="clipProg">
          <n-progress type="line"
            :percentage="clipProg.n > 0 ? Math.min(99, Math.round((clipProg.i / clipProg.n) * 100)) : 15"
            :height="6" processing />
          <n-text depth="3" style="font-size:12px">
            {{ clipProg.n > 0
              ? t('settings.clipScanning', { i: clipProg.i, n: clipProg.n, name: clipProg.name })
              : t('settings.clipPreparing') }}
          </n-text>
        </template>
      </n-space>
    </n-card>

    <!-- AI 模型接入（仅在「AI 模型」分区直接展示） -->
    <n-card v-if="section === 'models'" :title="t('settings.modeTitle')">
      <n-space vertical size="medium">
        <n-radio-group :value="provMode" @update:value="(v) => (provMode = v)">
          <n-radio-button value="ollama">{{ t('settings.modeLocal') }}</n-radio-button>
          <n-radio-button value="api">{{ t('settings.modeApi') }}</n-radio-button>
        </n-radio-group>

        <template v-if="provMode === 'api'">
          <n-space :size="8" :wrap="true">
            <n-tag v-for="p in provPresets" :key="p.value" size="small" round
              style="cursor:pointer" :type="provBase === p.value ? 'primary' : 'default'"
              @click="pickPreset(p)">{{ p.label }}</n-tag>
          </n-space>
          <n-alert v-if="isStrataSelected" type="info" :bordered="false" size="small">
            <n-space align="center" justify="space-between" style="width:100%">
              <span style="font-size:12.5px">{{ t('settings.strataEmbedHint') }}</span>
              <n-button v-if="provEmbedSource !== 'ollama'" size="tiny" type="primary" ghost @click="setLocalEmbedSource">
                {{ t('settings.strataUseLocalEmbed') }}
              </n-button>
            </n-space>
          </n-alert>
          <div class="fb-kv">
            <span class="fb-kv-label">{{ t('settings.base') }}</span>
            <n-input v-model:value="provBase" :placeholder="t('settings.basePh')"
              style="flex:1;min-width:280px" class="mono" />
          </div>
          <div class="fb-kv">
            <span class="fb-kv-label">{{ t('settings.apiKey') }}</span>
            <n-input ref="keyInputRef" :value="keyDisplay"
              @update:value="onKeyInput"
              @focus="onKeyFocus" @blur="onKeyBlur"
              :type="keyRevealed ? 'text' : 'password'"
              :placeholder="provKeyMask ? t('settings.keyPhNew') : t('settings.keyPhEmpty')"
              style="flex:1;min-width:280px" class="mono">
              <template #suffix>
                <n-button quaternary circle size="tiny" tabindex="-1"
                  @click="toggleKeyReveal" :title="keyRevealed ? t('settings.hideKey') : t('settings.showKey')">
                  <n-icon :size="16" :depth="3">
                    <component :is="keyRevealed ? EyeOffOutline : EyeOutline" />
                  </n-icon>
                </n-button>
              </template>
            </n-input>
          </div>
          <div class="fb-kv">
            <span class="fb-kv-label">{{ t('settings.chatModel') }}</span>
            <n-select v-if="provModels.length" v-model:value="provChatModel"
              :options="provModels.map(m => ({ label: m, value: m }))" tag filterable
              :placeholder="t('settings.pickFromServer')" style="flex:1;min-width:280px" class="mono" />
            <n-input v-else v-model:value="provChatModel" :placeholder="t('settings.modelPh')"
              style="flex:1;min-width:280px" class="mono" />
            <n-button size="small" round :loading="provFetching" @click="fetchProvModels">{{ t('settings.fetchModels') }}</n-button>
          </div>
          <div class="fb-kv">
            <span class="fb-kv-label">{{ t('settings.embed') }}</span>
            <n-select v-model:value="provEmbedSource" :options="embedSourceOptions" style="width:220px" />
            <n-select v-if="provEmbedSource === 'api' && provModels.length"
              v-model:value="provEmbedModel" :options="provModels.map(m => ({ label: m, value: m }))"
              tag filterable :placeholder="t('settings.vecModelPh')" style="flex:1;min-width:240px" class="mono" />
            <n-input v-else-if="provEmbedSource === 'api'" v-model:value="provEmbedModel"
              :placeholder="t('settings.vecModelPh2')" style="flex:1;min-width:240px" class="mono" />
          </div>
          <n-text depth="3" style="font-size:12px;display:block;margin-top:4px">
            <n-popover trigger="hover" placement="top-start" :style="{ maxWidth: '420px' }">
              <template #trigger>
                <n-button text size="tiny" style="padding:0;font-size:12px">ⓘ {{ t('settings.provHintLabel') }}</n-button>
              </template>
              {{ t('settings.provHint') }}
            </n-popover>
          </n-text>
        </template>

        <n-space>
          <n-button type="primary" size="small" round :loading="provSaving" @click="saveProvider">{{ t('settings.saveProvider') }}</n-button>
          <n-button size="small" round :loading="provTesting" @click="testProvider">{{ t('settings.testConn') }}</n-button>
          <n-button size="small" round :loading="provDetecting" @click="detectLocal">{{ t('settings.detectLocal') }}</n-button>
          <n-tag v-if="provider" size="small" round :type="provider.summary.chat.ok ? 'success' : 'error'">
            {{ t('settings.chatReason', { v: statusText(provider.summary.chat) }) }}
          </n-tag>
          <n-tag v-if="provider" size="small" round :type="provider.summary.embed.ok ? 'success' : 'warning'">
            {{ t('settings.embedReason', { v: statusText(provider.summary.embed) }) }}
          </n-tag>
        </n-space>
        <n-alert v-if="provTestResult" :bordered="false" :type="provTestResult.ok ? 'success' : 'error'">
          <template v-if="provTestResult.ok">
            {{ t('settings.testOk', { ms: provTestResult.latency_ms, reply: provTestResult.reply }) }}
          </template>
          <template v-else><span style="white-space:pre-line">✗ {{ provTestResult.error }}</span></template>
        </n-alert>
      </n-space>
    </n-card>

    <!-- 本地 Ollama 推荐模型 + 已安装模型（仅在「AI 模型」分区直接展示） -->
    <template v-if="section === 'models'">
      <OllamaModelsCard ref="ollamaCardRef"
        :status="status" :recommend="recommend" :pull-state="pullState"
        @refresh="onRefresh" @pull="onPull" />
      <ModelHubCard
        :ollama-models-dir="ollamaModelsDir" :models-detail="modelsDetail"
        :clip-img="clipImg" :rerank="rerank"
        @refresh="onRefresh" @refresh-models="emit('refresh-models')" @refresh-onnx="emit('refresh-onnx')"
        @download-clip="onDownloadClip" @delete-clip="emit('delete-clip')"
        @download-rerank="onDownloadRerank" @delete-rerank="onDeleteRerank" />
    </template>

    <!-- 搜索范围、文档内容搜索、后台索引速度、识图与精排（仅在「智能搜索」分区直接展示） -->
    <template v-if="section === 'search'">
      <AiIndexCards />
      <AiAdvancedCards ref="advCardsRef"
        :win-ocr-ok="winOcrOk" :rerank="rerank" :rerank-busy="rerankBusy"
        @goto-storage="goStorage" @pull="onPull"
        @toggle-rerank="onToggleRerank" @download-rerank="onDownloadRerank" @delete-rerank="onDeleteRerank" />
    </template>
  </div>
</template>

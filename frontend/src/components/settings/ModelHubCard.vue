<script setup>
import { ref, computed, onMounted } from 'vue'
import {
  NSpace, NCard, NTag, NText, NButton, NList, NListItem, NPopconfirm, NAlert, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  ollamaModelsDir: { type: String, default: '' },
  modelsDetail: { type: Array, default: () => [] },
  clipImg: { type: Object, default: null },
  rerank: { type: Object, default: null },
})
const emit = defineEmits([
  'refresh', 'refresh-models', 'refresh-onnx',
  'download-clip', 'delete-clip', 'download-rerank', 'delete-rerank',
])

const message = useMessage()
const { t } = useI18n()
const deleting = ref(false)
const onnxDir = ref(null)
const movingOnnx = ref(false)

async function loadOnnxDir() {
  try { onnxDir.value = await api('onnx_models_dir_status') } catch (e) { /* 忽略 */ }
}

async function applyOnnxDir(targetPath) {
  movingOnnx.value = true
  try {
    const r = await api('set_onnx_models_dir', targetPath, true)
    if (r && r.ok) {
      onnxDir.value = r
      const movedN = (r.migrated || []).length
      message.success(movedN
        ? t('settings.modelHubDirMoved', { n: movedN })
        : t('settings.modelHubDirSaved'))
      emit('refresh-onnx')
      emit('refresh')
    } else {
      message.error((r && r.error) || t('settings.modelHubDirFail'))
    }
  } catch (e) {
    message.error(String(e))
  } finally {
    movingOnnx.value = false
  }
}

async function pickOnnxDir() {
  const p = await api('pick_folder')
  if (!p) return
  await applyOnnxDir(p)
}

async function followOllamaDir() {
  await applyOnnxDir('')
}

async function migrateLegacyOnnx() {
  const target = onnxDir.value?.custom ? (onnxDir.value?.dir || '') : ''
  await applyOnnxDir(target)
}

onMounted(() => { loadOnnxDir() })

const modelHubStats = computed(() => {
  let count = 0
  let bytes = 0
  for (const m of (props.modelsDetail || [])) {
    count += 1
    bytes += Number(m.size || 0)
  }
  if (props.clipImg?.downloaded) {
    count += 1
    bytes += Number(props.clipImg.size_bytes || 0)
  }
  if (props.rerank?.downloaded) {
    count += 1
    bytes += Number(props.rerank.size_bytes || 0)
  }
  const size = bytes >= 1e9 ? (bytes / 1e9).toFixed(2) + ' GB' : (bytes / 1048576).toFixed(0) + ' MB'
  return { count, bytes, size }
})

function openPath(p) { if (p) api('open_path', p) }
function onDownloadClip() { emit('download-clip') }
function onDeleteClip() { emit('delete-clip') }
function onDownloadRerank() { emit('download-rerank') }
function onDeleteRerank() { emit('delete-rerank') }

async function deleteModel(m) {
  deleting.value = true
  const r = await api('delete_model', m)
  deleting.value = false
  if (r.ok) {
    message.success(t('settings.m.modelDeleted', { m }))
    emit('refresh-models')
    emit('refresh')
    window.dispatchEvent(new CustomEvent('fb-refresh'))
  } else {
    message.error(t('settings.m.deleteFail', { e: r.error }))
  }
}
</script>

<template>
  <n-card :title="t('settings.modelHubTitle')">
    <template #header-extra>
      <n-tag size="small" round type="info">
        {{ t('settings.modelHubSummary', { n: modelHubStats.count, size: modelHubStats.size }) }}
      </n-tag>
    </template>
    <n-space vertical size="small" style="margin-bottom:12px" v-if="onnxDir">
      <n-space justify="space-between" align="center" style="width:100%">
        <div style="min-width:0;flex:1">
          <n-space align="center" :size="6">
            <n-text depth="2" style="font-size:12.5px;font-weight:600">{{ t('settings.modelHubOnnxDirLabel') }}</n-text>
            <n-tag v-if="onnxDir.same_as_ollama" size="tiny" round type="success">{{ t('settings.modelHubWithOllamaTag') }}</n-tag>
          </n-space>
          <n-text depth="3" class="mono" style="display:block;font-size:11.5px;margin-top:2px;word-break:break-all">
            {{ onnxDir.dir }}
          </n-text>
        </div>
        <n-space :size="6" style="flex:none">
          <n-button v-if="onnxDir.ollama_models_dir && !onnxDir.same_as_ollama"
            size="tiny" type="primary" secondary :loading="movingOnnx" @click="followOllamaDir">
            {{ t('settings.modelHubFollowOllama') }}
          </n-button>
          <n-button size="tiny" secondary :loading="movingOnnx" @click="pickOnnxDir">
            {{ t('settings.modelHubChangeDir') }}
          </n-button>
          <n-button size="tiny" quaternary @click="openPath(onnxDir.dir)">
            {{ t('settings.modelHubOpenDir') }}
          </n-button>
        </n-space>
      </n-space>
      <n-alert v-if="onnxDir.has_legacy_models" type="info" :bordered="false" style="font-size:12px">
        <n-space justify="space-between" align="center" style="width:100%">
          <span>{{ t('settings.modelHubLegacyHint', { dir: onnxDir.legacy_dir, mb: ((onnxDir.legacy_bytes || 0) / 1048576).toFixed(0) }) }}</span>
          <n-button size="tiny" type="primary" :loading="movingOnnx" @click="migrateLegacyOnnx">
            {{ t('settings.modelHubMigrateNow') }}
          </n-button>
        </n-space>
      </n-alert>
    </n-space>

    <n-list bordered size="small">
      <n-list-item v-if="clipImg">
        <n-space justify="space-between" align="center" style="width:100%">
          <div style="min-width:0;flex:1">
            <n-space align="center" :size="8">
              <n-text strong>Chinese-CLIP (ONNX)</n-text>
              <n-tag size="tiny" round :type="clipImg.downloaded ? 'success' : 'default'">
                {{ clipImg.downloaded ? t('settings.modelHubInstalled') : t('settings.modelHubNotDl') }}
              </n-tag>
              <n-text depth="3" style="font-size:12px">
                {{ clipImg.downloaded ? ((clipImg.size_bytes || 0) / 1048576).toFixed(0) + ' MB' : '~182 MB' }}
              </n-text>
            </n-space>
            <n-text depth="3" style="display:block;font-size:12px;margin-top:2px">{{ t('settings.modelHubClipRole') }}</n-text>
            <n-text depth="3" class="mono" style="display:block;font-size:11.5px;margin-top:2px;word-break:break-all">{{ clipImg.model_dir }}</n-text>
          </div>
          <n-space :size="6" style="flex:none">
            <n-button v-if="clipImg.downloaded" size="tiny" quaternary @click="openPath(clipImg.model_dir)">
              {{ t('settings.modelHubOpenDir') }}
            </n-button>
            <n-button v-if="!clipImg.downloaded" size="tiny" type="primary" ghost
              :loading="clipImg.download?.downloading" @click="onDownloadClip">
              {{ clipImg.download?.downloading ? (clipImg.download.pct + '%') : t('settings.clipDownload') }}
            </n-button>
            <n-button v-else size="tiny" type="error" ghost @click="onDeleteClip">{{ t('settings.del') }}</n-button>
          </n-space>
        </n-space>
      </n-list-item>

      <n-list-item v-if="rerank">
        <n-space justify="space-between" align="center" style="width:100%">
          <div style="min-width:0;flex:1">
            <n-space align="center" :size="8">
              <n-text strong>bge-reranker-v2-m3 (ONNX)</n-text>
              <n-tag size="tiny" round :type="rerank.downloaded ? 'success' : 'default'">
                {{ rerank.downloaded ? t('settings.modelHubInstalled') : t('settings.modelHubNotDl') }}
              </n-tag>
              <n-text depth="3" style="font-size:12px">
                {{ rerank.downloaded ? ((rerank.size_bytes || 0) / 1048576).toFixed(0) + ' MB' : '~544 MB' }}
              </n-text>
            </n-space>
            <n-text depth="3" style="display:block;font-size:12px;margin-top:2px">{{ t('settings.modelHubRerankRole') }}</n-text>
            <n-text depth="3" class="mono" style="display:block;font-size:11.5px;margin-top:2px;word-break:break-all">{{ rerank.model_dir }}</n-text>
          </div>
          <n-space :size="6" style="flex:none">
            <n-button v-if="rerank.downloaded" size="tiny" quaternary @click="openPath(rerank.model_dir)">
              {{ t('settings.modelHubOpenDir') }}
            </n-button>
            <n-button v-if="!rerank.downloaded && rerank.runtime" size="tiny" type="primary" ghost
              :loading="rerank.download?.downloading" @click="onDownloadRerank">
              {{ rerank.download?.downloading ? (rerank.download.pct + '%') : t('settings.rkDownload') }}
            </n-button>
            <n-button v-if="rerank.downloaded" size="tiny" type="error" ghost @click="onDeleteRerank">{{ t('settings.del') }}</n-button>
          </n-space>
        </n-space>
      </n-list-item>

      <n-list-item v-for="m in modelsDetail" :key="'hub-' + m.name">
        <n-space justify="space-between" align="center" style="width:100%">
          <div style="min-width:0;flex:1">
            <n-space align="center" :size="8">
              <n-text class="mono" strong>{{ m.name }}</n-text>
              <n-tag size="tiny" round type="info">Ollama</n-tag>
              <n-tag size="tiny" type="success" v-if="m.is_chat">{{ t('settings.tagCurrent') }}</n-tag>
              <n-tag size="tiny" type="info" v-if="m.is_embed">{{ t('settings.tagEmbedM') }}</n-tag>
              <n-tag size="tiny" type="warning" v-if="m.is_vl">{{ t('settings.tagVl') }}</n-tag>
              <n-text depth="3" style="font-size:12px">{{ (m.size / 1e9).toFixed(2) }} GB</n-text>
            </n-space>
            <n-text v-if="ollamaModelsDir" depth="3" class="mono"
              style="display:block;font-size:11.5px;margin-top:2px;word-break:break-all">
              {{ ollamaModelsDir }}
            </n-text>
          </div>
          <n-space :size="6" style="flex:none">
            <n-button v-if="ollamaModelsDir" size="tiny" quaternary @click="openPath(ollamaModelsDir)">
              {{ t('settings.modelHubOpenDir') }}
            </n-button>
            <n-popconfirm @positive-click="deleteModel(m.name)">
              <template #trigger>
                <n-button size="tiny" type="error" ghost :loading="deleting">{{ t('settings.del') }}</n-button>
              </template>
              {{ t('settings.delConfirm', { name: m.name, size: (m.size / 1e9).toFixed(1) }) }}
              {{ t('settings.delWarn') }}
              <template v-if="m.is_chat || m.is_embed"><br/><b>{{ t('settings.delWarn2') }}</b></template>
            </n-popconfirm>
          </n-space>
        </n-space>
      </n-list-item>
    </n-list>
  </n-card>
</template>

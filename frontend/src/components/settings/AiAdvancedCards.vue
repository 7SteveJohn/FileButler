<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import {
  NCard, NSpace, NText, NRadioGroup, NRadioButton, NSwitch, NSelect,
  NTag, NButton, NProgress, NPopover, NPopconfirm, useMessage,
} from 'naive-ui'
import { api, on } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'
import { useSwitchLock } from '../../composables/useSwitchLock'

const props = defineProps({
  winOcrOk: { type: Boolean, default: false },
  rerank: { type: Object, default: null },
  rerankBusy: { type: Boolean, default: false },
})
const emit = defineEmits(['goto-storage', 'pull', 'toggle-rerank', 'download-rerank', 'delete-rerank'])

const message = useMessage()
const { t } = useI18n()
const { switchBusy, withSwitchLock } = useSwitchLock()

// ---------- 索引性能与空闲调度 ----------
const perfCfg = ref({
  profile: 'balanced',
  batch: 16,
  sleep_ms: 50,
  embed_cpu_only: false,
  idle_only: false,
  idle_seconds: 120,
})
const idleSecOpts = [
  { label: '60 s', value: 60 },
  { label: '120 s', value: 120 },
  { label: '300 s', value: 300 },
]

async function loadPerf() {
  try {
    const p = await api('get_index_perf_settings')
    if (p && p.profile) perfCfg.value = p
  } catch (e) { /* 忽略 */ }
}

async function savePerfProfile(profile) {
  try {
    const r = await api('set_index_perf_settings', profile)
    if (r && r.ok) perfCfg.value = r
  } catch (e) { message.error(String(e)) }
}

async function toggleEmbedCpuOnly(val) {
  await withSwitchLock('embedCpuOnly', async () => {
    try {
      const r = await api('set_index_perf_settings', null, !!val)
      if (r && r.ok) perfCfg.value = r
    } catch (e) { message.error(String(e)) }
  })
}

async function toggleIdleOnly(val) {
  await withSwitchLock('idleOnly', async () => {
    try {
      const r = await api('set_index_perf_settings', null, null, !!val)
      if (r && r.ok) perfCfg.value = r
    } catch (e) { message.error(String(e)) }
  })
}

async function changeIdleSeconds(sec) {
  try {
    const r = await api('set_index_perf_settings', null, null, null, sec)
    if (r && r.ok) perfCfg.value = r
  } catch (e) { message.error(String(e)) }
}

// ---------- 进阶视觉模型文字描述 ----------
const imgSem = ref(null)
const imgDescProgress = ref(null)
const vlTargetModel = computed(() => imgSem.value?.vl_model || 'qwen3-vl:4b-instruct')

let imgSemSeq = 0
async function loadImgSem() {
  const seq = ++imgSemSeq
  try {
    const res = await api('img_semantic_status')
    if (seq === imgSemSeq) imgSem.value = res
  } catch (e) { /* 忽略 */ }
}

async function toggleImgSem(v) {
  await withSwitchLock('imgSem', async () => {
    imgSem.value = { ...(imgSem.value || {}), enabled: !!v }
    const r = await api('set_img_semantic', v)
    imgSem.value = { ...(imgSem.value || {}), enabled: !!v }
    if (!v) {
      message.info(t('settings.m.imgSemOff'))
      loadImgSem()
      return
    }
    if (r.model_ready) message.success(t('settings.m.imgSemOn'))
    else if (r.winocr_ready) message.info(t('settings.m.imgSemOcrOnly', { m: r.vl_model }))
    else message.warning(t('settings.m.imgSemNoModel', { m: r.vl_model }))
    loadImgSem()
  })
}

// 修复硬编码：优先拉取后端返回的 vl_model，缺省为 qwen3-vl:4b-instruct
function pullVl() {
  emit('pull', imgSem.value?.vl_model || 'qwen3-vl:4b-instruct')
}

function startBackfill() { api('describe_backlog') }
function stopDescribe() { api('stop_img_describe') }
function goStorage() { emit('goto-storage') }
function onToggleRerank(v) { emit('toggle-rerank', v) }
function onDownloadRerank() { emit('download-rerank') }
function onDeleteRerank() { emit('delete-rerank') }

const imgOffs = []
imgOffs.push(on('img_desc_start', (p) => { imgDescProgress.value = { i: 0, n: p.pending } }))
imgOffs.push(on('img_desc_progress', (p) => { imgDescProgress.value = p }))
imgOffs.push(on('img_desc_done', (r) => {
  imgDescProgress.value = null
  message.success(t('settings.m.descDone', { a: r.described || 0, s: r.skipped || 0 }))
  loadImgSem()
}))
imgOffs.push(on('img_desc_error', (e) => { imgDescProgress.value = null; message.error(String(e)) }))
onUnmounted(() => imgOffs.forEach((f) => f()))

onMounted(() => {
  loadPerf()
  loadImgSem()
})

defineExpose({ loadImgSem, loadPerf })
</script>

<template>
  <!-- 索引性能与空闲调度 -->
  <n-card :title="t('settings.perfTitle')">
    <n-space vertical size="medium">
      <n-space align="center">
        <n-text strong>{{ t('settings.perfProfile') }}：</n-text>
        <n-radio-group :value="perfCfg.profile" size="small" @update:value="savePerfProfile">
          <n-radio-button value="low">{{ t('settings.perfLow') }}</n-radio-button>
          <n-radio-button value="balanced">{{ t('settings.perfBal') }}</n-radio-button>
          <n-radio-button value="fast">{{ t('settings.perfFast') }}</n-radio-button>
        </n-radio-group>
      </n-space>
      <n-text depth="3" style="font-size:12.5px">
        {{ perfCfg.profile === 'low' ? t('settings.perfLowDesc')
          : perfCfg.profile === 'fast' ? t('settings.perfFastDesc')
          : t('settings.perfBalDesc') }}
      </n-text>
      <n-space item-style="display:flex;align-items:center;gap:10px">
        <n-switch :value="!!perfCfg.embed_cpu_only" :loading="!!switchBusy.embedCpuOnly" :disabled="!!switchBusy.embedCpuOnly" @update:value="toggleEmbedCpuOnly" />
        <div>
          <n-text strong>{{ t('settings.embedCpuOnly') }}</n-text>
          <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.embedCpuOnlyHint') }}</n-text>
        </div>
      </n-space>
      <n-space item-style="display:flex;align-items:center;gap:10px">
        <n-switch :value="!!perfCfg.idle_only" :loading="!!switchBusy.idleOnly" :disabled="!!switchBusy.idleOnly" @update:value="toggleIdleOnly" />
        <div>
          <n-text strong>{{ t('settings.idleOnly') }}</n-text>
          <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.idleOnlyHint') }}</n-text>
        </div>
        <n-select v-if="perfCfg.idle_only" :value="perfCfg.idle_seconds" :options="idleSecOpts"
          size="tiny" style="width:96px" @update:value="changeIdleSeconds" />
      </n-space>
    </n-space>
  </n-card>

  <!-- 进阶：视觉模型文字描述 -->
  <n-card :title="t('settings.imgSem')" size="small">
    <n-space item-style="display:flex;align-items:center;gap:10px">
      <n-switch :value="!!imgSem?.enabled"
        :loading="!!switchBusy.imgSem" :disabled="!!switchBusy.imgSem"
        @update:value="toggleImgSem" />
      <div>
        <n-text depth="3" style="display:block;font-size:12px">{{ t('settings.imgSemHint') }}</n-text>
        <n-space v-if="imgSem" style="margin-top:6px" size="small">
          <n-tag size="small" :type="imgSem.model_ready ? 'success' : 'warning'">
            {{ imgSem.model_ready ? t('settings.imgReady', { m: vlTargetModel }) : t('settings.imgNotReady', { m: vlTargetModel }) }}
          </n-tag>
          <n-tag v-if="imgSem.described" size="small">{{ t('settings.imgDescribed', { n: imgSem.described }) }}</n-tag>
          <n-tag v-if="imgSem.pending" size="small">{{ t('settings.imgPending', { n: imgSem.pending }) }}</n-tag>
          <n-button v-if="!imgSem.model_ready" size="tiny" type="primary" ghost @click="pullVl">
            {{ t('settings.imgDownloadModel', { m: vlTargetModel }) }}
          </n-button>
          <n-button v-if="!imgDescProgress && imgSem.pending && (imgSem.model_ready || winOcrOk)" size="tiny" @click="startBackfill">
            {{ t('settings.imgBackfill') }}
          </n-button>
          <n-button v-if="imgDescProgress" size="tiny" type="error" ghost @click="stopDescribe">
            {{ t('settings.imgStop') }}
          </n-button>
        </n-space>
        <n-progress v-if="imgDescProgress"
          :percentage="imgDescProgress.n ? Math.round(imgDescProgress.i / imgDescProgress.n * 100) : 0"
          style="margin-top:6px" processing>
          {{ t('settings.imgProgress', { i: imgDescProgress.i, n: imgDescProgress.n, name: imgDescProgress.name }) }}
        </n-progress>
      </div>
    </n-space>
  </n-card>

  <!-- 跳转本地模型总览 -->
  <n-card size="small">
    <n-space align="center" justify="space-between" style="width:100%">
      <n-text depth="3" style="font-size:12.5px">{{ t('settings.modelHubGoManage') }}</n-text>
      <n-button size="tiny" round type="primary" ghost @click="goStorage">
        {{ t('settings.modelHubTitle') }} →
      </n-button>
    </n-space>
  </n-card>

  <!-- Rerank 检索精排 -->
  <n-card>
    <template #header>
      {{ t('settings.rerankTitle') }}<n-popover trigger="hover" placement="right-start" :style="{ maxWidth: '440px' }">
        <template #trigger>
          <n-button text size="tiny" style="font-size:12px;padding:0 0 0 4px;vertical-align:middle">ⓘ</n-button>
        </template>
        {{ t('settings.rerankHint') }}
      </n-popover>
    </template>
    <n-space vertical size="small">
      <n-space size="small" align="center" style="margin-top:4px">
        <n-switch
          :value="rerank?.enabled || false"
          :loading="rerankBusy"
          :disabled="!rerank?.runtime || !rerank?.downloaded || rerankBusy"
          @update:value="onToggleRerank" />
        <n-text style="font-size:12.5px">
          {{ !rerank?.runtime ? t('settings.rkNoRuntime')
              : !rerank?.downloaded ? t('settings.rkNoModel')
              : rerank.enabled ? t('settings.rkOn') : t('settings.rkOff') }}
        </n-text>
        <template v-if="rerank?.runtime && !rerank?.downloaded">
          <n-button size="small" type="primary" ghost :loading="rerank?.download?.downloading"
            @click="onDownloadRerank">
            {{ rerank?.download?.downloading ? t('settings.rkDownloading') : t('settings.rkDownload') }}
          </n-button>
          <n-text depth="3" style="font-size:12px">
            {{ rerank?.download?.downloading
                ? (rerank.download.pct + '% · ' + ((rerank.download.done_bytes || 0) / 1048576).toFixed(0) + ' MB')
                : t('settings.rkSize') }}
          </n-text>
        </template>
        <template v-if="rerank?.downloaded">
          <n-popconfirm @positive-click="onDeleteRerank">
            <template #trigger>
              <n-button size="small" quaternary type="error">{{ t('settings.rkDel') }}</n-button>
            </template>
            {{ t('settings.rkDelHint') }}
          </n-popconfirm>
          <n-text depth="3" style="font-size:12px">
            {{ t('settings.rkReady', { size: ((rerank.size_bytes || 0) / 1048576).toFixed(0) }) }}
          </n-text>
        </template>
      </n-space>
      <n-text v-if="rerank?.failed" type="warning" style="font-size:12px">
        {{ t('settings.rkFail', { e: rerank.error }) }}
      </n-text>
    </n-space>
  </n-card>
</template>

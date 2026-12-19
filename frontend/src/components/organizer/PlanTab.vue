<script setup>
import { ref, computed, watch, h, onMounted, onUnmounted } from 'vue'
import {
  NButton, NSpace, NInput, NText, NTag, NDataTable, NProgress,
  NSelect, NModal, NEmpty, NAlert, useMessage,
} from 'naive-ui'
import { api, on } from '../../lib/bridge'
import { catLabel } from '../../lib/i18n'
import { useI18n } from 'vue-i18n'
import { fmtSize } from './format'

const emit = defineEmits(['scan-change', 'step-change', 'executed'])

const message = useMessage()
const { t } = useI18n()

const rootPath = ref('')
const scanning = ref(false)
const scanInfo = ref(null)
const aiRunning = ref(false)
const aiProgress = ref(null)
const targetRoot = ref('')
const planData = ref(null)
const checkedKeys = ref([])
const executing = ref(false)
const overrides = ref({})

const CATEGORIES = ['文档', '图片', '视频', '音频', '压缩包', '安装包', '代码', '数据', '字体', '其他']
const categoryOptions = computed(() => CATEGORIES.map((c) => ({ label: catLabel(c), value: c })))

const orgStep = computed(() => {
  if (planData.value) return 3
  if (scanInfo.value) return 2
  return 1
})
watch(orgStep, (v) => emit('step-change', v), { immediate: true })
watch(scanInfo, (v) => emit('scan-change', v))

const offs = []
offs.push(on('ai_classify_start', () => { aiRunning.value = true }))
offs.push(on('ai_classify_progress', (p) => { aiProgress.value = p }))
offs.push(on('ai_classify_done', (p) => {
  if (scanInfo.value) scanInfo.value.files = p.files
  aiRunning.value = false
  aiProgress.value = null
  message.success(t('org.aiDone'))
}))
offs.push(on('ai_classify_error', (e) => { aiRunning.value = false; message.error(String(e)) }))
onUnmounted(() => offs.forEach((f) => f()))

async function pickFolder() {
  const p = await api('pick_folder')
  if (p) rootPath.value = p
}

async function pickTargetFolder() {
  const p = await api('pick_folder')
  if (p) targetRoot.value = p
}

async function scan() {
  if (!rootPath.value) return message.warning(t('org.msgNeedFolder'))
  scanning.value = true
  scanInfo.value = null
  planData.value = null
  overrides.value = {}
  try {
    scanInfo.value = await api('scan_folder', rootPath.value)
    targetRoot.value = rootPath.value
    if (scanInfo.value.files.length === 0) message.info(t('org.msgNoFiles'))
  } catch (e) {
    message.error(t('org.msgScanFail', { e }))
  }
  scanning.value = false
}

const ambiguousFiles = computed(() => (scanInfo.value?.files || []).filter((f) => !f.rule_hit))

const previewFiles = computed(() => {
  const files = scanInfo.value?.files || []
  return files.map((f) => {
    const cat = overrides.value[f.path] || f.ai_category || f.category
    return { ...f, final_category: cat }
  })
})

const scanColumns = computed(() => [
  { title: t('org.colName'), key: 'name', ellipsis: true, render: (r) => h('span', { title: r.ai_reason || r.name }, r.name) },
  {
    title: t('org.colCategory'),
    key: 'category',
    width: 132,
    render: (r) => h(NSelect, {
      size: 'tiny',
      value: r.final_category || r.category,
      options: categoryOptions.value,
      style: 'width:112px',
      onUpdateValue: (v) => { overrides.value[r.path] = v },
    }),
  },
  { title: t('org.colExt'), key: 'ext', width: 90, render: (r) => h('span', { class: 'mono' }, r.ext || '-') },
  { title: t('org.colSize'), key: 'size', width: 100, render: (r) => fmtSize(r.size) },
])

async function runAiClassify() {
  if (ambiguousFiles.value.length === 0) return message.info(t('org.msgNoAmbiguous'))
  const r = await api('ai_classify', JSON.parse(JSON.stringify(ambiguousFiles.value)))
  if (r.started) aiRunning.value = true
}

async function buildPlan() {
  if (!scanInfo.value) return
  const map = {}
  for (const f of previewFiles.value) {
    if (f.final_category !== (f.ai_category || f.category)) map[f.path] = [f.final_category, '']
  }
  executing.value = true
  try {
    const imagesByYear = (await api('get_status')).images_by_year === '1'
    planData.value = await api('build_plan',
      JSON.parse(JSON.stringify(previewFiles.value)), targetRoot.value,
      Object.keys(map).length ? map : null, imagesByYear)
    checkedKeys.value = planData.value.plan
      .filter((r) => r.action === 'move')
      .map((r) => r.src)
    if (checkedKeys.value.length === 0) message.info(t('org.msgAllInPlace'))
  } catch (e) {
    message.error(t('org.msgPlanFail', { e }))
  }
  executing.value = false
}

const planColumns = computed(() => [
  { type: 'selection' },
  { title: t('org.colSrc'), key: 'src', ellipsis: true, render: (r) => h('span', { class: 'mono', title: r.src }, r.src) },
  { title: t('org.colDst'), key: 'dst', ellipsis: true, render: (r) => h('span', { class: 'mono', title: r.dst || r.src }, r.dst || r.src) },
  {
    title: t('org.colCategory'),
    key: 'category',
    width: 110,
    render: (r) => h(NTag, { size: 'small', bordered: false }, { default: () => catLabel(r.category) }),
  },
])

const planRows = computed(() => planData.value?.plan || [])

async function execute() {
  if (checkedKeys.value.length === 0) return message.warning(t('org.msgNeedCheck'))
  executing.value = true
  try {
    const rows = planRows.value.filter((r) => checkedKeys.value.includes(r.src))
    const result = await api('execute_plan', JSON.parse(JSON.stringify(rows)))
    const ok = result.results.filter((r) => r.ok).length
    const fail = result.results.length - ok
    if (fail === 0) message.success(t('org.msgDoneMove', { ok }))
    else message.warning(t('org.msgDonePartial', { ok, fail }))
    emit('executed')
    scan()
  } catch (e) {
    message.error(t('org.msgExecFail', { e }))
  }
  executing.value = false
}

// ---------- 整理模板 ----------
const templates = ref([])
const showSaveTpl = ref(false)
const tplName = ref('')

async function loadTemplates() {
  try { templates.value = (await api('list_templates')).templates } catch (e) { /* 忽略 */ }
}

function applyTemplate(tp) {
  if (!tp) return
  targetRoot.value = tp.target_root
  if (tp.images_by_year != null) {
    api('set_images_by_year', !!tp.images_by_year).catch(() => {})
  }
  message.info(t('org.msgTplApplied', { name: tp.name }))
}

async function saveTemplateNow() {
  if (!tplName.value.trim()) return message.warning(t('org.msgNeedTplName'))
  const byYear = (await api('get_status')).images_by_year === '1'
  await api('save_template', tplName.value.trim(), targetRoot.value, byYear)
  message.success(t('org.msgTplSaved'))
  showSaveTpl.value = false
  tplName.value = ''
  loadTemplates()
}

onMounted(loadTemplates)
defineExpose({ scan, loadTemplates })
</script>

<template>
  <div class="fb-org-stack">
    <div class="fb-org-row">
      <n-input v-model:value="rootPath" :placeholder="t('org.pickPh')" style="flex:1;max-width:520px;min-width:220px" readonly>
        <template #suffix>
          <n-button size="tiny" @click="pickFolder">{{ t('org.browse') }}</n-button>
        </template>
      </n-input>
      <n-button type="primary" :loading="scanning" @click="scan">{{ t('org.scan') }}</n-button>
      <n-button v-if="scanInfo && ambiguousFiles.length > 0" :loading="aiRunning" type="warning" ghost @click="runAiClassify">
        {{ t('org.aiClassify', { n: ambiguousFiles.length }) }}
      </n-button>
    </div>

    <n-progress v-if="aiRunning && aiProgress" :percentage="Math.round(aiProgress.i / aiProgress.n * 100)" processing>
      <span class="mono">{{ t('org.aiProgress', { i: aiProgress.i, n: aiProgress.n, name: aiProgress.name }) }}</span>
    </n-progress>

    <n-empty v-if="!scanInfo && !scanning" :description="t('org.pickPh')" style="padding:56px 0" />

    <template v-if="scanInfo">
      <div class="fb-org-row">
        <n-text>{{ t('org.filesN', { n: scanInfo.files.length }) }}</n-text>
        <n-tag v-if="scanInfo.ambiguous" size="small" type="warning" :bordered="false">
          {{ t('org.ambiguous', { n: scanInfo.ambiguous }) }}
        </n-tag>
      </div>

      <n-data-table :columns="scanColumns" :data="previewFiles" :max-height="320" size="small"
        :row-key="(r) => r.path" virtual-scroll />

      <div class="fb-org-row">
        <n-text style="flex-shrink:0">{{ t('org.toDir') }}</n-text>
        <n-input v-model:value="targetRoot" style="flex:1;max-width:440px;min-width:200px" class="mono">
          <template #suffix>
            <n-button size="tiny" @click="pickTargetFolder">{{ t('org.browse') }}</n-button>
          </template>
        </n-input>
        <n-select v-if="templates.length"
          :options="templates.map(tp => ({ label: t('org.tplPrefix') + tp.name, value: tp.id }))"
          :placeholder="t('org.tplPh')" size="small" style="width:170px"
          @update:value="(id) => applyTemplate(templates.find(tp => tp.id === id))" />
        <n-button size="small" @click="showSaveTpl = true">{{ t('org.saveTpl') }}</n-button>
        <n-button type="primary" :loading="executing" @click="buildPlan">{{ t('org.buildPlan') }}</n-button>
      </div>
    </template>

    <template v-if="planData">
      <n-alert v-if="Object.keys(planData.summary).length" type="success" :bordered="false">
        <n-space>
          <span v-for="(v, cat) in planData.summary" :key="cat">
            <n-tag size="small">{{ catLabel(cat) }}</n-tag> {{ v.count }} {{ t('files.batch.unit') }} · {{ fmtSize(v.size) }}
          </span>
        </n-space>
      </n-alert>
      <n-data-table v-model:checked-row-keys="checkedKeys" :columns="planColumns" :data="planRows"
        :max-height="360" size="small" :row-key="(r) => r.src" virtual-scroll />
      <div class="fb-org-row">
        <n-button type="error" :loading="executing" :disabled="checkedKeys.length === 0" @click="execute">
          {{ t('org.confirmRun', { n: checkedKeys.length }) }}
        </n-button>
        <n-text depth="3">{{ t('org.undoHint') }}</n-text>
      </div>
    </template>

    <n-modal v-model:show="showSaveTpl" preset="dialog" :title="t('org.saveTplTitle')"
      :mask-closable="true" :close-on-esc="true"
      :positive-text="t('org.save')" :negative-text="t('org.cancel')" @positive-click="saveTemplateNow">
      {{ t('org.tplNameLabel') }}<n-input v-model:value="tplName" :placeholder="t('org.tplNamePh')" style="width:280px" />
      <br><n-text depth="3" style="font-size:12px">{{ t('org.tplNameHint') }}</n-text>
    </n-modal>
  </div>
</template>

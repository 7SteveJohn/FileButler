<script setup>
import { ref, computed, h } from 'vue'
import {
  NButton, NText, NDataTable, NSelect, NEmpty, NAlert, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'
import { fmtSize } from './format'

const props = defineProps({
  scanInfo: { type: Object, default: null },
  keepRule: { type: String, default: 'newest' },
  keepRuleOptions: { type: Array, default: () => [] },
  simThumbBase: { type: String, default: '' },
})
const emit = defineEmits([
  'update:keepRule', 'update:simThumbBase',
  'open-preview', 'open-compare', 'cleaned',
])

const message = useMessage()
const { t } = useI18n()

const similar = ref(null)
const similarRunning = ref(false)
const selectedSimGroups = ref([])
const cleaning = ref(false)

async function runSimilar() {
  if (!props.scanInfo) return message.warning(t('org.msgNeedScan'))
  similarRunning.value = true
  similar.value = null
  selectedSimGroups.value = []
  try {
    const st = await api('get_status')
    if (st.thumb_base) emit('update:simThumbBase', st.thumb_base)
    similar.value = await api('find_similar_images', JSON.parse(JSON.stringify(props.scanInfo.files)))
    if (similar.value.groups.length === 0) message.info(t('org.msgNoSimilar'))
  } catch (e) {
    message.error(t('org.msgDetectFail', { e }))
  }
  similarRunning.value = false
}

const columns = computed(() => [
  { type: 'selection' },
  {
    title: t('org.colSimPaths'),
    key: 'paths',
    render: (r) => h('div', null, r.paths.map((p, i) => h('div', {
      style: 'display:flex;align-items:center;gap:10px;padding:3px 0',
      title: p,
    }, [
      h('img', {
        src: props.simThumbBase ? props.simThumbBase + '/thumb?p=' + encodeURIComponent(p) : '',
        style: 'width:96px;height:68px;object-fit:cover;border-radius:6px;background:rgba(127,127,127,.15);flex:none;cursor:zoom-in;border:1px solid var(--fb-border,rgba(127,127,127,.2))',
        alt: '',
        title: t('org.previewImg'),
        onClick: (e) => { e.stopPropagation(); emit('open-preview', p) },
      }),
      h('span', {
        class: 'mono',
        style: 'flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px;cursor:pointer;color:'
          + (i === 0 ? '#18a058' : '#888'),
        onClick: () => emit('open-preview', p),
      }, (i === 0 ? t('org.keepSuggest') : t('org.simMark')) + p),
      h(NButton, {
        size: 'tiny',
        secondary: true,
        onClick: (e) => { e.stopPropagation(); emit('open-preview', p) },
      }, { default: () => t('org.previewImg') }),
      h(NButton, {
        size: 'tiny',
        quaternary: true,
        onClick: (e) => { e.stopPropagation(); api('open_path', p) },
      }, { default: () => t('org.open') }),
    ]))),
  },
  {
    title: '',
    key: 'cmp',
    width: 78,
    render: (r) => h(NButton, {
      size: 'tiny',
      quaternary: true,
      type: 'primary',
      onClick: () => emit('open-compare', r, 'sim'),
    }, { default: () => t('org.compare') }),
  },
])

async function cleanupSimilar() {
  const groups = (similar.value?.groups || []).filter((g) => selectedSimGroups.value.includes(g.hash))
  if (!groups.length) return message.warning(t('org.msgNeedSimGroups'))
  const toMove = groups.reduce((n, g) => n + g.paths.length - 1, 0)
  if (!window.confirm(t('org.confirmSim', { n: toMove }))) return
  cleaning.value = true
  try {
    const r = await api('dedupe_cleanup', JSON.parse(JSON.stringify(groups)), props.keepRule, false)
    if (r.failed === 0) message.success(t('org.msgMovedClean', { moved: r.moved, kept: r.kept, id: r.batch_id }))
    else message.warning(t('org.msgMovePartial', { moved: r.moved, failed: r.failed }))
    emit('cleaned')
  } catch (e) { message.error(String(e)) }
  cleaning.value = false
}

function removeGroup(hash) {
  if (similar.value) {
    similar.value.groups = similar.value.groups.filter((g) => g.hash !== hash)
  }
  selectedSimGroups.value = selectedSimGroups.value.filter((k) => k !== hash)
}

defineExpose({ removeGroup })
</script>

<template>
  <div class="fb-org-stack">
    <div class="fb-org-row">
      <n-button type="primary" :loading="similarRunning" :disabled="!scanInfo" @click="runSimilar">
        {{ t('org.detectSim') }}
      </n-button>
      <n-text v-if="!scanInfo" depth="3">{{ t('org.needScanFirst') }}</n-text>
      <n-text v-else depth="3">{{ t('org.simHint') }}</n-text>
    </div>
    <template v-if="similar">
      <n-alert v-if="similar.groups.length" type="warning" :bordered="false">
        {{ t('org.simFound', { n: similar.groups.length, size: fmtSize(similar.total_waste) }) }}
        {{ t('org.simHint2') }}
      </n-alert>
      <div v-if="similar.groups.length" class="fb-org-row">
        <n-button size="small" @click="selectedSimGroups = similar.groups.map(g => g.hash)">{{ t('org.selectAll') }}</n-button>
        <n-button size="small" @click="selectedSimGroups = []">{{ t('org.clearAll') }}</n-button>
        <n-select :value="keepRule" :options="keepRuleOptions" size="small" style="width:150px"
          @update:value="(v) => emit('update:keepRule', v)" />
        <n-button size="small" type="warning" :loading="cleaning"
          :disabled="!selectedSimGroups.length" @click="cleanupSimilar">
          {{ t('org.moveToClean', { n: selectedSimGroups.length }) }}
        </n-button>
      </div>
      <n-data-table :columns="columns" :data="similar.groups" size="small" :row-key="(r) => r.hash"
        :checked-row-keys="selectedSimGroups"
        @update:checked-row-keys="(keys) => (selectedSimGroups = keys)" />
    </template>
    <n-empty v-else-if="!similarRunning" :description="t('org.notDetected')" style="padding:48px 0" />
  </div>
</template>

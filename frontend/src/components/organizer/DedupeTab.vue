<script setup>
import { ref, computed, h } from 'vue'
import {
  NButton, NText, NDataTable, NSelect, NEmpty, NAlert, useMessage,
} from 'naive-ui'
import { api } from '../../lib/bridge'
import { useI18n } from 'vue-i18n'
import { fmtSize, isImgExt } from './format'

const props = defineProps({
  scanInfo: { type: Object, default: null },
  keepRule: { type: String, default: 'newest' },
  keepRuleOptions: { type: Array, default: () => [] },
  thumbBase: { type: String, default: '' },
  brokenThumbs: { type: Object, default: () => new Set() },
})
const emit = defineEmits([
  'update:keepRule', 'update:thumbBase', 'mark-broken',
  'open-preview', 'open-compare', 'cleaned',
])

const message = useMessage()
const { t } = useI18n()

const dedupe = ref(null)
const dedupeRunning = ref(false)
const selectedDupGroups = ref([])
const cleaning = ref(false)

const isImgPath = (p) => isImgExt(p) && !props.brokenThumbs.has(p)

function thumbUrl(p) {
  if (!props.thumbBase) return ''
  const ext = (p.split('.').pop() || '').toLowerCase()
  return isImgPath(p)
    ? `${props.thumbBase}/thumb?p=${encodeURIComponent(p)}`
    : `${props.thumbBase}/icon?ext=${encodeURIComponent(ext)}`
}

async function runDedupe() {
  if (!props.scanInfo) return message.warning(t('org.msgNeedScan'))
  dedupeRunning.value = true
  dedupe.value = null
  selectedDupGroups.value = []
  try {
    if (!props.thumbBase) {
      try {
        const tb = (await api('thumb_base')).base
        if (tb) emit('update:thumbBase', tb)
      } catch (e) { /* 忽略 */ }
    }
    dedupe.value = await api('find_duplicates', JSON.parse(JSON.stringify(props.scanInfo.files)))
    if (dedupe.value.groups.length === 0) message.info(t('org.msgNoDup'))
  } catch (e) {
    message.error(t('org.msgDetectFail', { e }))
  }
  dedupeRunning.value = false
}

const columns = computed(() => [
  { type: 'selection' },
  { title: t('org.colHash'), key: 'hash', width: 130, render: (r) => h('span', { class: 'mono' }, r.hash) },
  { title: t('org.colSize'), key: 'size', width: 90, render: (r) => fmtSize(r.size) },
  {
    title: t('org.colPaths'),
    key: 'paths',
    render: (r) => h('div', null, r.paths.map((p, i) => {
      const showThumb = isImgPath(p) && !!props.thumbBase
      return h('div', { style: 'display:flex;align-items:center;gap:10px;padding:3px 0' }, [
        showThumb ? h('img', {
          src: thumbUrl(p),
          style: 'width:84px;height:60px;object-fit:cover;border-radius:6px;background:rgba(127,127,127,.15);flex:none;cursor:zoom-in;border:1px solid var(--fb-border,rgba(127,127,127,.2))',
          alt: '',
          title: t('org.previewImg'),
          onClick: (e) => { e.stopPropagation(); emit('open-preview', p) },
          onError: () => emit('mark-broken', p),
        }) : null,
        h('span', {
          class: 'mono',
          style: 'flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer;color:'
            + (i === 0 ? 'var(--fb-accent, #18a058)' : 'var(--fb-text-dim, #888)'),
          onClick: () => (showThumb ? emit('open-preview', p) : api('open_path', p)),
          title: p,
        }, (i === 0 ? t('org.keepSuggest') : t('org.dupMark')) + p),
        showThumb ? h(NButton, {
          size: 'tiny',
          secondary: true,
          onClick: (e) => { e.stopPropagation(); emit('open-preview', p) },
        }, { default: () => t('org.previewImg') }) : null,
        h(NButton, {
          size: 'tiny',
          quaternary: true,
          onClick: (e) => { e.stopPropagation(); api('open_path', p) },
        }, { default: () => t('org.open') }),
      ])
    })),
  },
  {
    title: '',
    key: 'cmp',
    width: 78,
    render: (r) => h(NButton, {
      size: 'tiny',
      quaternary: true,
      type: 'primary',
      onClick: () => emit('open-compare', r, 'dup'),
    }, { default: () => t('org.compare') }),
  },
])

async function cleanupDuplicates() {
  const groups = (dedupe.value?.groups || []).filter((g) => selectedDupGroups.value.includes(g.hash))
  if (!groups.length) return message.warning(t('org.msgNeedDupGroups'))
  const toMove = groups.reduce((n, g) => n + g.paths.length - 1, 0)
  if (!window.confirm(t('org.confirmDup', { n: toMove }))) return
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
  if (dedupe.value) {
    dedupe.value.groups = dedupe.value.groups.filter((g) => g.hash !== hash)
  }
  selectedDupGroups.value = selectedDupGroups.value.filter((k) => k !== hash)
}

defineExpose({ removeGroup })
</script>

<template>
  <div class="fb-org-stack">
    <div class="fb-org-row">
      <n-button type="primary" :loading="dedupeRunning" :disabled="!scanInfo" @click="runDedupe">
        {{ t('org.detect') }}
      </n-button>
      <n-text v-if="!scanInfo" depth="3">{{ t('org.needScanFirst') }}</n-text>
    </div>
    <template v-if="dedupe">
      <n-alert v-if="dedupe.groups.length" type="warning" :bordered="false">
        {{ t('org.dupFound', { n: dedupe.groups.length, size: fmtSize(dedupe.total_waste) }) }}
        {{ t('org.dupHint') }}
      </n-alert>
      <div v-if="dedupe.groups.length" class="fb-org-row">
        <n-button size="small" @click="selectedDupGroups = dedupe.groups.map(g => g.hash)">{{ t('org.selectAll') }}</n-button>
        <n-button size="small" @click="selectedDupGroups = []">{{ t('org.clearAll') }}</n-button>
        <n-select :value="keepRule" :options="keepRuleOptions" size="small" style="width:150px"
          @update:value="(v) => emit('update:keepRule', v)" />
        <n-button size="small" type="warning" :loading="cleaning"
          :disabled="!selectedDupGroups.length" @click="cleanupDuplicates">
          {{ t('org.moveToClean', { n: selectedDupGroups.length }) }}
        </n-button>
      </div>
      <n-data-table :columns="columns" :data="dedupe.groups" size="small" :row-key="(r) => r.hash"
        :checked-row-keys="selectedDupGroups"
        @update:checked-row-keys="(keys) => (selectedDupGroups = keys)" />
    </template>
    <n-empty v-else-if="!dedupeRunning" :description="t('org.notDetected')" style="padding:48px 0" />
  </div>
</template>

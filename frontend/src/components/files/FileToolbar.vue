<script setup>
import { ref, computed, h } from 'vue'
import {
  NAutoComplete, NIcon, NInput, NButton, NSelect, NPopover, NText, NEmpty,
  NRadioGroup, NRadioButton, NProgress, NTag, NSpace,
} from 'naive-ui'
import { SearchOutline } from '@vicons/ionicons5'
import { useI18n } from 'vue-i18n'
import { catLabel } from '../../lib/i18n'
import { CLEAR_HIST_VAL } from '../../composables/useFileSearch'
import { CATEGORIES, baseName } from './fileHelpers'

const props = defineProps({
  query: { type: String, default: '' },
  searchHistory: { type: Array, default: () => [] },
  contentLoading: { type: Boolean, default: false },
  dirExpanded: { type: Boolean, default: true },
  sortBy: { type: String, default: 'mtime' },
  sortOrder: { type: String, default: 'desc' },
  tagFilter: { type: Array, default: () => [] },
  tagOptions: { type: Array, default: () => [] },
  tagList: { type: Array, default: () => [] },
  favList: { type: Array, default: () => [] },
  exporting: { type: Boolean, default: false },
  viewMode: { type: String, default: 'list' },
  scanning: { type: Object, default: null },
  scanPct: { type: Number, default: 0 },
  scanStageText: { type: String, default: '' },
  parsedChips: { type: Array, default: () => [] },
  parsedText: { type: String, default: '' },
  aiParsing: { type: Boolean, default: false },
  savedSearches: { type: Array, default: () => [] },
  category: { type: String, default: null },
  currentDir: { type: String, default: null },
  total: { type: Number, default: 0 },
  totalCapped: { type: Boolean, default: false },
  lastEvent: { type: Object, default: null },
  checkedCount: { type: Number, default: 0 },
  transferring: { type: Boolean, default: false },
})

const emit = defineEmits([
  'query-input', 'pick-history', 'delete-history', 'search-enter', 'search-content',
  'toggle-dir-tree', 'update:sortBy', 'update:sortOrder', 'update:tagFilter',
  'rename-tag', 'delete-tag', 'open-fav', 'edit-fav-note', 'remove-fav',
  'export-csv', 'set-view-mode', 'dismiss-chip', 'ai-deep-parse',
  'apply-saved', 'remove-saved', 'save-search',
  'pick-category', 'reset-all',
  'transfer', 'open-rename', 'trash-selected', 'copy-paths', 'clear-checked',
])

const { t } = useI18n()

const searchInput = ref(null)
const showTagMgr = ref(false)
const showSaveSearch = ref(false)
const saveSearchName = ref('')

const sortOptions = computed(() => [
  { label: t('files.sort.mtime'), value: 'mtime' },
  { label: t('files.sort.name'), value: 'name' },
  { label: t('files.sort.size'), value: 'size' },
  { label: t('files.sort.ext'), value: 'ext' },
  { label: t('files.sort.relevance'), value: 'relevance' }, // 仅文本 FTS 搜索有效，其余场景后端安全回退 mtime
])

const orderOptions = computed(() => [
  { label: t('files.sort.desc'), value: 'desc' },
  { label: t('files.sort.asc'), value: 'asc' },
])

const historyOptions = computed(() => {
  const list = props.searchHistory.map((item) => ({ label: item, value: item }))
  if (list.length) {
    list.push({ label: t('files.toolbar.clearHistory'), value: CLEAR_HIST_VAL, isClear: true })
  }
  return list
})

function renderHistoryOption(opt) {
  if (opt.isClear) {
    return h('div', {
      style: 'text-align:center;font-size:12px;color:var(--fb-text-dim,#888);padding:2px 0',
    }, opt.label)
  }
  return h('div', {
    style: 'display:flex;align-items:center;justify-content:space-between;gap:8px;width:100%',
  }, [
    h('span', { style: 'flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' }, opt.label),
    h('span', {
      style: 'font-size:13px;opacity:.55;padding:0 4px;cursor:pointer',
      title: t('files.toolbar.delHistory'),
      onMousedown: (e) => { e.preventDefault(); e.stopPropagation() },
      onClick: (e) => { e.preventDefault(); e.stopPropagation(); emit('delete-history', opt.value) },
    }, '×'),
  ])
}

function submitSaveSearch() {
  emit('save-search', saveSearchName.value, () => {
    showSaveSearch.value = false
    saveSearchName.value = ''
  })
}

function focusSearch() {
  searchInput.value?.focus()
  try { searchInput.value?.select?.() } catch (e) { /* 部分版本无 select */ }
}

defineExpose({ focusSearch })
</script>

<template>
  <!-- 搜索栏（使用多根节点 Fragment 直接融入 .fb-files-top 的 gap: 10px 纵向布局） -->
  <div class="fb-toolbar">
    <div class="fb-toolbar-search">
      <n-auto-complete ref="searchInput" :value="query" :options="historyOptions" size="large"
        clearable round
        :render-label="renderHistoryOption"
        :placeholder="t('files.ph.search')"
        @select="(v) => emit('pick-history', v)"
        @update:value="(v) => emit('query-input', v)"
        @keydown.enter="(e) => emit('search-enter', e)">
        <template #prefix>
          <n-icon :component="SearchOutline" size="15" style="opacity:.45" />
        </template>
      </n-auto-complete>
    </div>
    <div class="fb-toolbar-controls">
      <n-button v-if="(query || '').trim()" size="small" type="primary" secondary
        :loading="contentLoading" title="Shift + Enter" @click="emit('search-content')">
        {{ t('files.toolbar.searchContentBtn') }}
      </n-button>
      <n-button size="small" :type="dirExpanded ? 'primary' : 'default'"
        :secondary="dirExpanded" :quaternary="!dirExpanded" @click="emit('toggle-dir-tree')">
        {{ t('files.stat.tree') }}
      </n-button>
      <n-select :value="sortBy" :options="sortOptions" size="small" style="width:112px"
        @update:value="(v) => emit('update:sortBy', v)" />
      <n-select :value="sortOrder" :options="orderOptions" size="small" style="width:88px"
        @update:value="(v) => emit('update:sortOrder', v)" />
      <n-select :value="tagFilter" :options="tagOptions" multiple size="small"
        style="width:146px" :placeholder="t('files.ph.tagFilter')" clearable
        @update:value="(v) => emit('update:tagFilter', v)" />
      <n-popover trigger="click" placement="bottom" :width="300" v-model:show="showTagMgr">
        <template #trigger>
          <n-button size="small" secondary>🏷</n-button>
        </template>
        <div v-if="tagList.length" style="max-height:300px;overflow:auto">
          <div v-for="tg in tagList" :key="tg.id"
            style="display:flex;align-items:center;gap:8px;padding:6px 4px;border-bottom:1px dashed rgba(127,127,127,.2)">
            <span style="flex:1;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
              {{ tg.name }}<n-text depth="3" style="font-size:11px">（{{ tg.c }}）</n-text>
            </span>
            <n-button size="tiny" quaternary @click="emit('rename-tag', tg)">{{ t('files.tag.rename') }}</n-button>
            <n-button size="tiny" quaternary type="error" @click="emit('delete-tag', tg)">{{ t('files.tag.del') }}</n-button>
          </div>
        </div>
        <n-empty v-else size="small" :description="t('files.tag.empty')" style="padding:14px 0" />
      </n-popover>
      <n-popover trigger="click" placement="bottom-end" :width="460">
        <template #trigger>
          <n-button size="small" secondary>
            {{ t('files.fav.title') }}{{ favList.length ? ' ' + favList.length : '' }}
          </n-button>
        </template>
        <div v-if="favList.length" style="max-height:320px;overflow:auto">
          <div v-for="f in favList" :key="f.path"
            style="display:flex;align-items:center;gap:8px;padding:6px 4px;border-bottom:1px dashed rgba(127,127,127,.2)">
            <div style="flex:1;min-width:0">
              <div class="mono" style="cursor:pointer;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
                :title="f.path" @click="emit('open-fav', f.path)">{{ f.path }}</div>
              <div v-if="f.note" style="font-size:11.5px;opacity:.72;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
                :title="f.note">{{ f.note }}</div>
            </div>
            <n-button size="tiny" quaternary @click="emit('edit-fav-note', f)">{{ t('files.fav.note') }}</n-button>
            <n-button size="tiny" quaternary @click="emit('remove-fav', f.path)">{{ t('files.fav.remove') }}</n-button>
          </div>
        </div>
        <n-empty v-else size="small" :description="t('files.fav.empty')" style="padding:18px 0" />
      </n-popover>
      <n-button size="small" secondary :loading="exporting" @click="emit('export-csv')">
        {{ t('files.toolbar.exportCsv') }}
      </n-button>
      <n-radio-group :value="viewMode" size="small" @update:value="(m) => emit('set-view-mode', m)">
        <n-radio-button value="list">{{ t('files.toolbar.list') }}</n-radio-button>
        <n-radio-button value="grid">{{ t('files.toolbar.grid') }}</n-radio-button>
        <n-radio-button value="timeline">{{ t('files.toolbar.timeline') }}</n-radio-button>
      </n-radio-group>
    </div>
  </div>

  <!-- v1.6.0 扫描进度（含未知总数流动条） -->
  <div v-if="scanning" class="fb-scanbar">
    <div class="fb-scanbar-row">
      <span class="fb-scanbar-dot"></span>
      <span class="fb-scanbar-stage">{{ scanStageText }}</span>
      <span class="fb-scanbar-detail mono">{{ scanning.detail }}</span>
      <span class="fb-scanbar-num mono">
        {{ !scanning.n
          ? (scanning.i > 0 ? (scanning.i + ' …') : '…')
          : (scanning.i >= scanning.n && scanning.stage !== 'done')
            ? (scanning.i + ' …')
            : (scanning.i + '/' + scanning.n + ' · ' + scanPct + '%') }}
      </span>
    </div>
    <n-progress type="line" :percentage="scanPct" :show-indicator="false"
      :height="5" :border-radius="3" processing />
  </div>

  <!-- 自然语言理解胶囊（实时反馈，支持点击 × 剔除条件） -->
  <div class="nlq-bar" v-if="parsedChips.length || ((query || '').trim().length >= 8)">
    <template v-if="parsedChips.length">
      <n-text depth="3" style="font-size:12px">{{ t('files.toolbar.understood') }}：</n-text>
      <n-tag v-for="ch in parsedChips" :key="ch.key" size="small" round closable
        type="info" :bordered="false" @close="emit('dismiss-chip', ch.key)">
        {{ ch.label }}
      </n-tag>
      <n-tag v-if="parsedText" size="small" round :bordered="false">
        {{ t('files.toolbar.contentKey') }}: {{ parsedText }}
      </n-tag>
    </template>
    <n-button v-if="(query || '').trim().length >= 8" size="tiny" round quaternary
      type="primary" :loading="aiParsing" @click="emit('ai-deep-parse')">
      {{ t('files.toolbar.aiDeepSearch') }}
    </n-button>
  </div>

  <!-- 保存的智能筛选 -->
  <div class="fb-saved" v-if="savedSearches.length || (query || '').trim()">
    <n-tag v-for="s in savedSearches" :key="s.name" size="small" round closable
      :bordered="false" :title="s.query" @click="emit('apply-saved', s)" @close="emit('remove-saved', s)">
      {{ s.name }}
    </n-tag>
    <n-popover trigger="click" :width="300" v-model:show="showSaveSearch">
      <template #trigger>
        <n-tag size="small" round :bordered="false" style="cursor:pointer">{{ t('files.toolbar.saveFilter') }}</n-tag>
      </template>
      <n-space vertical size="small">
        <n-input v-model:value="saveSearchName" size="small" :placeholder="t('files.ph.saveName')"
          @keyup.enter="submitSaveSearch" />
        <n-button size="tiny" type="primary" block @click="submitSaveSearch">
          {{ t('files.toolbar.saveSearch') }}
        </n-button>
      </n-space>
    </n-popover>
  </div>

  <!-- 视觉匹配图片条插槽（保持原 DOM 顺序：位于保存筛选与类别筛选之间） -->
  <slot name="visual-strip" />

  <!-- 类别筛选 -->
  <n-space class="fb-chips">
    <n-tag v-for="c in CATEGORIES" :key="c" size="medium" round
      :type="category === c ? 'primary' : 'default'" style="cursor:pointer"
      @click="emit('pick-category', c)">{{ catLabel(c) }}</n-tag>
    <n-tag size="medium" round :type="!category && !currentDir ? 'primary' : 'default'"
      style="cursor:pointer" @click="emit('reset-all')">{{ t('files.stat.all') }}</n-tag>
    <n-text depth="3" style="align-self:center">
      {{ t('files.stat.count', { n: total + (totalCapped ? '+' : '') }) }}{{ category ? ' · ' + catLabel(category) : '' }}{{ currentDir ? ' · ' + currentDir : '' }}
      <template v-if="lastEvent">
        {{ t('files.stat.recent') }}{{ lastEvent.kind === 'added' ? t('files.stat.added') : t('files.stat.removed') }} {{ baseName(lastEvent.path) }}
      </template>
    </n-text>
  </n-space>

  <!-- 批量操作栏（列表/网格/时间线多选后出现） -->
  <n-space v-if="checkedCount" align="center" class="fb-batchbar">
    <n-text>{{ t('files.batch.selected') }} <b>{{ checkedCount }}</b> {{ t('files.batch.unit') }}</n-text>
    <n-button size="small" type="primary" ghost :loading="transferring" @click="emit('transfer', 'move')">
      {{ t('files.batch.moveTo') }}
    </n-button>
    <n-button size="small" type="primary" ghost :loading="transferring" @click="emit('transfer', 'copy')">
      {{ t('files.batch.copyTo') }}
    </n-button>
    <n-button size="small" type="primary" ghost @click="emit('open-rename')">
      {{ t('files.batch.rename') }}
    </n-button>
    <n-button size="small" type="error" ghost @click="emit('trash-selected')">
      {{ t('files.batch.trash') }}
    </n-button>
    <n-button size="small" @click="emit('copy-paths')">
      {{ t('files.batch.copyPath') }}
    </n-button>
    <n-button size="small" quaternary @click="emit('clear-checked')">
      {{ t('files.batch.clear') }}
    </n-button>
    <n-text depth="3" style="font-size:11.5px">{{ t('files.batch.hint') }}</n-text>
  </n-space>
</template>

<style scoped>
.nlq-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  margin-bottom: 8px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--fb-accent, #0a7d54) 6%, var(--fb-card-bg, #ffffff));
  border: 1px solid color-mix(in srgb, var(--fb-accent, #0a7d54) 18%, transparent);
}
</style>

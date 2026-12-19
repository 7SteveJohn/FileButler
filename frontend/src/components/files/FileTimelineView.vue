<script setup>
import { computed } from 'vue'
import { NSpace, NTag, NDatePicker, NText, NSpin, NEmpty } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { CATEGORY_HUES, isImg, fmtSize, fmtClock, startOfDay } from './fileHelpers'

const props = defineProps({
  items: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  timeRange: { type: String, default: 'all' },
  customRange: { type: Array, default: null },
  checkedRows: { type: Array, default: () => [] },
  canThumb: { type: Function, required: true },
  thumbUrl: { type: Function, required: true },
})

const emit = defineEmits([
  'pick-time-range', 'custom-range', 'toggle-check',
  'open-preview', 'preview-file', 'open-item', 'thumb-error',
])

const { t } = useI18n()

const checkedSet = computed(() => new Set(props.checkedRows))

const timeChips = computed(() => [
  { key: 'all', label: t('files.time.all') },
  { key: 'today', label: t('files.time.today') },
  { key: 'week', label: t('files.time.week') },
  { key: 'month', label: t('files.time.month') },
  { key: 'custom', label: t('files.time.custom') },
])

const weekNames = computed(() => t('files.week').split(','))

function dayLabel(d, todayStartMs) {
  const s = startOfDay(d)
  const diff = Math.round((todayStartMs - +s) / 86400000)
  const date = t('files.dayMd', { m: s.getMonth() + 1, d: s.getDate() })
  const w = weekNames.value[s.getDay()] || ''
  if (diff === 0) return t('files.dayToday', { date, w })
  if (diff === 1) return t('files.dayYesterday', { date, w })
  if (diff > 1 && diff <= 7) return t('files.dayAgo', { n: diff, date, w })
  return t('files.dayYear', { y: s.getFullYear(), date, w })
}

// 按本地日期分组（时间线视图用；图片优先用 EXIF photo_time）
const groupedByDay = computed(() => {
  const out = []
  const map = new Map()
  const todayStartMs = +startOfDay(new Date())
  for (const it of props.items) {
    const d = new Date(((it.photo_time || it.mtime) || 0) * 1000)
    const key = `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`
    if (!map.has(key)) {
      const g = { key, label: dayLabel(d, todayStartMs), items: [] }
      map.set(key, g)
      out.push(g)
    }
    map.get(key).items.push(it)
  }
  return out
})

function onRowClick(e, r) {
  if (e.detail === 1) {
    isImg(r) ? emit('open-preview', r) : emit('preview-file', r)
  }
}
</script>

<template>
  <!-- 时间线：按修改时间区间筛选，结果按天分组 -->
  <div>
    <n-space align="center" size="small" style="margin-bottom:10px">
      <n-tag v-for="c in timeChips" :key="c.key" size="small" round
        :type="timeRange === c.key ? 'primary' : 'default'" style="cursor:pointer"
        @click="emit('pick-time-range', c.key)">{{ c.label }}</n-tag>
      <n-date-picker v-if="timeRange === 'custom'" :value="customRange" type="daterange"
        size="small" :clearable="false" style="width:262px"
        @update:value="(v) => emit('custom-range', v)" />
      <n-text depth="3" style="font-size:11.5px">{{ t('files.timeline.byMtime') }}</n-text>
    </n-space>
    <n-spin :show="loading">
      <div class="fb-timeline" style="min-height:180px">
        <div v-for="g in groupedByDay" :key="g.key" class="fb-tlday">
          <div class="fb-tlday-head">
            <span class="fb-tldot"></span>
            <b>{{ g.label }}</b>
            <n-text depth="3" style="font-size:12px">{{ g.items.length }} {{ t('files.batch.unit') }}</n-text>
          </div>
          <div
            v-for="r in g.items"
            :key="r.path"
            v-memo="[r.path, r.name, r.size, r.photo_time || r.mtime, r.category, r.ext, checkedSet.has(r.path), canThumb(r)]"
            class="fb-tlrow"
            :class="{ sel: checkedSet.has(r.path) }"
            :title="r.path"
            @click="(e) => onRowClick(e, r)"
            @dblclick="emit('open-item', r)"
          >
            <!-- 纯 div + CSS 勾选框，避免吃焦点与 Space 快捷键冲突 -->
            <div
              class="fb-grid-check"
              :class="{ on: checkedSet.has(r.path) }"
              :title="t('files.grid.select')"
              @click.stop="emit('toggle-check', r.path)"
            >{{ checkedSet.has(r.path) ? '✓' : '' }}</div>
            <span class="fb-tltime mono">{{ fmtClock(r.photo_time || r.mtime) }}</span>
            <img v-if="canThumb(r)" :src="thumbUrl(r)" class="fb-tlthumb" loading="lazy" alt=""
              @error="emit('thumb-error', r.path)" />
            <span v-else class="fb-ext-badge fb-tlbadge"
              :style="{ '--h': String(CATEGORY_HUES[r.category] || 220) }">
              {{ (r.ext || 'file').slice(0, 3).toUpperCase() }}
            </span>
            <span class="fb-tlname">{{ r.name }}</span>
            <span class="mono fb-tlsize">{{ fmtSize(r.size) }}</span>
          </div>
        </div>
        <n-empty v-if="!items.length" :description="t('files.timeline.empty')" style="padding:40px 0" />
      </div>
    </n-spin>
  </div>
</template>

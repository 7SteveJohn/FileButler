<script setup>
import { computed } from 'vue'
import { NSpin, NEmpty } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { CATEGORY_HUES, isImg, fmtSize } from './fileHelpers'

const props = defineProps({
  items: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  checkedRows: { type: Array, default: () => [] },
  canThumb: { type: Function, required: true },
  thumbUrl: { type: Function, required: true },
})

const emit = defineEmits(['toggle-check', 'open-preview', 'preview-file', 'open-item', 'thumb-error'])
const { t } = useI18n()

// O(1) 勾选判定，避免 120+ 卡片反复线性 includes()
const checkedSet = computed(() => new Set(props.checkedRows))

function onCardClick(e, r) {
  if (e.detail === 1) {
    isImg(r) ? emit('open-preview', r) : emit('preview-file', r)
  }
}
</script>

<template>
  <n-spin :show="loading">
    <div class="thumb-grid" style="min-height:220px">
      <div
        v-for="r in items"
        :key="r.path"
        v-memo="[r.path, r.name, r.size, r.category, r.ext, checkedSet.has(r.path), canThumb(r)]"
        class="thumb-card"
        :class="{ sel: checkedSet.has(r.path) }"
        :title="r.path"
        @click="(e) => onCardClick(e, r)"
        @dblclick="emit('open-item', r)"
      >
        <!-- 纯 div + CSS 勾选框：不用 n-checkbox，避免吃焦点与 Space 预览快捷键冲突 -->
        <div
          class="fb-grid-check"
          :class="{ on: checkedSet.has(r.path) }"
          :title="t('files.grid.select')"
          @click.stop="emit('toggle-check', r.path)"
        >{{ checkedSet.has(r.path) ? '✓' : '' }}</div>
        <img v-if="canThumb(r)" :src="thumbUrl(r)" loading="lazy" alt=""
          @error="emit('thumb-error', r.path)" />
        <div v-else class="fb-ext-badge fb-grid-badge"
          :style="{ '--h': String(CATEGORY_HUES[r.category] || 220) }">
          {{ (r.ext || 'file').slice(0, 4).toUpperCase() }}
        </div>
        <div class="thumb-name" style="display:flex;justify-content:space-between;gap:6px">
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ r.name }}</span>
          <span class="mono" style="opacity:.55;flex-shrink:0">{{ fmtSize(r.size) }}</span>
        </div>
      </div>
      <n-empty v-if="!items.length" :description="t('files.grid.empty')"
        style="grid-column:1/-1;padding:40px 0" />
    </div>
  </n-spin>
</template>

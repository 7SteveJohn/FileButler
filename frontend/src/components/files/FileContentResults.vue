<script setup>
import { NCard, NButton, NText, NEmpty } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { baseName } from './fileHelpers'

defineProps({
  results: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  query: { type: String, default: '' },
  brokenThumbs: { type: Object, required: true },
  contentThumb: { type: Function, required: true },
})

const emit = defineEmits(['close', 'preview-image', 'open-file', 'thumb-error'])
const { t } = useI18n()
</script>

<template>
  <!-- 内容搜索结果（文档 + 图片语义，融合展示） -->
  <n-card
    v-if="results && (results.results.length || results.images.length)"
    size="small"
    :title="t('files.content.title')"
    style="margin-top:12px"
  >
    <template #header-extra>
      <n-button size="tiny" quaternary @click="emit('close')">×</n-button>
    </template>
    <div v-if="results.images.length" class="content-imgs">
      <div
        v-for="(img, i) in results.images"
        :key="img.file_path + i"
        class="thumb-card"
        style="width:150px"
        :title="img.descr || img.text"
        @click="emit('preview-image', img.file_path)"
      >
        <img v-if="!brokenThumbs.has(img.file_path)" :src="contentThumb(img)" loading="lazy" alt=""
          @error="emit('thumb-error', img.file_path)" />
        <div v-else class="fb-ext-badge fb-grid-badge" style="--h:152">IMG</div>
        <div class="thumb-name">{{ baseName(img.file_path) }}</div>
      </div>
    </div>
    <div style="max-height:300px;overflow:auto">
      <div
        v-for="(r, i) in results.results"
        :key="r.file_path + ':' + i"
        style="padding:6px 0;border-bottom:1px dashed var(--fb-border, rgba(127,127,127,.22))"
      >
        <n-text class="mono" style="cursor:pointer;color:var(--fb-accent, #5a9cf8)"
          @click="emit('open-file', r.file_path, r.text)">
          📄 {{ r.file_path }}
        </n-text>
        <div style="color:var(--fb-text-dim, rgba(127,127,127,.78));font-size:12px;margin-top:2px">
          {{ (r.text || '').slice(0, 160) }}…
        </div>
      </div>
    </div>
  </n-card>
  <n-card v-else-if="results && loading === false && query" size="small" style="margin-top:12px">
    <n-empty :description="results.fulltext_reason || t('files.content.empty')" />
  </n-card>
</template>

<style scoped>
.content-imgs {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
</style>

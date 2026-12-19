<script setup>
import { NButton } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { baseName } from './fileHelpers'

defineProps({
  hits: { type: Array, default: () => [] },
  brokenThumbs: { type: Object, required: true },
  contentThumb: { type: Function, required: true },
})

const emit = defineEmits(['close', 'preview', 'thumb-error'])
const { t } = useI18n()
</script>

<template>
  <div v-if="hits.length" class="vis-strip">
    <div class="vis-strip-hd">
      <span class="vis-strip-title">{{ t('files.toolbar.visualHitsTitle') }} · {{ hits.length }}</span>
      <n-button size="tiny" quaternary @click="emit('close')">×</n-button>
    </div>
    <div class="vis-grid">
      <div v-for="(img, i) in hits" :key="img.file_path + i" class="vis-card"
        :title="img.file_path" @click="emit('preview', img.file_path)">
        <div class="vis-img-wrap">
          <img v-if="!brokenThumbs.has(img.file_path)" :src="contentThumb(img)" loading="lazy" alt=""
            @error="emit('thumb-error', img.file_path)" />
          <div v-else class="fb-ext-badge fb-grid-badge" style="--h:152">IMG</div>
          <span v-if="img.score" class="vis-score">{{ Math.round(img.score * 100) }}%</span>
        </div>
        <div class="vis-name">{{ baseName(img.file_path) }}</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.vis-strip {
  margin-bottom: 10px;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--fb-card-bg, rgba(255, 255, 255, 0.85));
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
}
.vis-strip-hd {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.vis-strip-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--fb-text, inherit);
}
.vis-grid {
  display: flex;
  gap: 10px;
  overflow-x: auto;
  padding-bottom: 2px;
}
.vis-card {
  width: 144px;
  flex: none;
  border-radius: 10px;
  overflow: hidden;
  cursor: zoom-in;
  background: var(--fb-body-bg, rgba(127, 127, 127, 0.06));
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
  transition: transform .15s ease, border-color .15s ease, box-shadow .15s ease;
}
.vis-card:hover {
  transform: translateY(-2px);
  border-color: color-mix(in srgb, var(--fb-accent, #0a7d54) 45%, transparent);
  box-shadow: 0 6px 16px rgba(15, 23, 42, 0.08);
}
.vis-img-wrap {
  position: relative;
  width: 100%;
  aspect-ratio: 16 / 10;
  overflow: hidden;
  background: rgba(127, 127, 127, 0.12);
}
.vis-img-wrap img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.vis-score {
  position: absolute;
  top: 6px;
  right: 6px;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  color: #ffffff;
  background: rgba(15, 23, 42, 0.65);
  backdrop-filter: blur(4px);
}
.vis-name {
  padding: 5px 8px;
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--fb-text, inherit);
}
</style>

<script setup>
import { ref, computed } from 'vue'
import { NModal, NSpin, NAlert, NSpace, NButton, NEmpty, useMessage } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api } from '../../lib/bridge'
import { renderMd as renderMdCore, onMdClick as handleMdClick } from '../../lib/markdown'
import { baseName, isContentImg } from './fileHelpers'

const props = defineProps({
  imgItems: { type: Array, default: () => [] },
  thumbBase: { type: String, default: null },
  previewUrl: { type: Function, required: true },
})

const { t } = useI18n()
const message = useMessage()

// ---------- 大图预览灯箱（←/→ 在本页图片列表中循环） ----------
const preview = ref(null)         // {path, url, index}

function openPreview(it) {
  const idx = props.imgItems.findIndex((x) => x.path === it.path)
  preview.value = { path: it.path, url: props.previewUrl(it), index: Math.max(0, idx) }
}

function openPreviewByPath(p) {
  const idx = props.imgItems.findIndex((x) => x.path === p)
  preview.value = {
    path: p,
    url: `${props.thumbBase}/preview?p=${encodeURIComponent(p)}`,
    index: Math.max(0, idx),
  }
}

function stepPreview(delta) {
  const list = props.imgItems
  if (!preview.value || !list.length) return
  const cur = preview.value.index ?? 0
  const ni = (cur + delta + list.length) % list.length
  const it = list[ni]
  preview.value = { path: it.path, url: props.previewUrl(it), index: ni }
}

// ---------- 内置预览（文本/Markdown/PDF/视频/音频/图片） ----------
const filePreview = ref(null)     // {type, content?, url?, name?, path?}
const previewQuery = ref('')      // 从内容搜索进来时的关键词，用于文本高亮
const previewLoading = ref(false)
const summarizing = ref(false)
const summaryText = ref(null)     // {ok, summary?, error?}

// 旧版 .doc 不支持预览与解析，给一句能照做的提示，而不是泛泛的「该格式不支持」
const isLegacyDoc = (name) => /\.doc$/i.test(name || '')

// AI 总结仅对"可文本提取"格式开放（与 backend/knowledge/parsers.py SUPPORTED 对齐）。
// png/jpg/mp4 等二进制/媒体文件不显示该按钮，避免误导用户。
const SUMMARY_EXTS = new Set([
  'pdf', 'docx', 'pptx', 'xlsx', 'txt', 'md', 'markdown', 'rst', 'log',
  'csv', 'tsv', 'json', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'xml', 'html', 'htm', 'eml',
  'py', 'js', 'ts', 'vue', 'java', 'go', 'rs', 'c', 'cpp', 'h', 'cs', 'sql', 'sh', 'ps1', 'bat',
])

const canSummarize = computed(() => {
  const p = filePreview.value?.path
  if (!p) return false
  const ext = (p.split('.').pop() || '').toLowerCase()
  return SUMMARY_EXTS.has(ext)
})

async function summarizeFile() {
  const p = filePreview.value?.path
  if (!p) return
  summarizing.value = true
  summaryText.value = null
  try {
    summaryText.value = await api('summarize_file', p)
  } catch (e) {
    summaryText.value = { ok: false, error: String(e) }
  }
  summarizing.value = false
}

async function copySummary() {
  if (!summaryText.value?.summary) return
  try {
    await navigator.clipboard.writeText(summaryText.value.summary)
    message.success(t('files.msg.clipCopied'))
  } catch (e) {
    message.error(t('files.msg.exportFailed', { e: String(e) }))
  }
}

async function previewFile(it, opts = {}) {
  previewLoading.value = true
  summaryText.value = null            // 切换文件时清空上一份文档的 AI 摘要
  previewQuery.value = opts.q || ''   // 只有从内容搜索进来才高亮，普通打开不留旧词
  try {
    const r = await api('preview_file', it.path)
    if ((r.type === 'image' || r.type === 'pdf') && !r.url && props.thumbBase) {
      r.url = `${props.thumbBase}/preview?p=${encodeURIComponent(it.path)}`
    }
    if (r.type === 'pdf' && r.url && opts.page) {
      // PDF 命中页码：Chromium 内置阅读器认 #page=N（片断不发往服务端）
      r.url += `#page=${opts.page}`
    }
    r.path = it.path
    filePreview.value = r
  } catch (e) {
    message.error(String(e))
  }
  previewLoading.value = false
}

// 内容命中：图片走灯箱，其余走内置预览；PDF 按命中块的 [第N页] 直接定位
function openContentFile(p, hint, queryText = '') {
  if (isContentImg({ file_path: p })) {
    openPreviewByPath(p)
    return
  }
  const m = /\[第(\d+)页\]/.exec(hint || '')
  return previewFile({ path: p }, { page: m ? Number(m[1]) : 0, q: (queryText || '').trim() })
}

// 文本预览的命中高亮：拆成片段渲染，不走 v-html，避免把文件内容当 HTML 解析
const previewHits = computed(() => {
  const text = filePreview.value?.type === 'text' ? filePreview.value.content : ''
  const q = previewQuery.value
  if (!text || !q) return null
  const lower = text.toLowerCase()
  const lq = q.toLowerCase()
  const out = []
  let i = 0
  while (out.length < 400) {
    const at = lower.indexOf(lq, i)
    if (at === -1) break
    if (at > i) out.push({ t: text.slice(i, at) })
    out.push({ t: text.slice(at, at + q.length), hit: true })
    i = at + q.length
  }
  if (!out.length) return null
  if (i < text.length) out.push({ t: text.slice(i) })
  return out
})

function renderMd(src) {
  return renderMdCore(src, { copyLabel: t('files.preview.copy') })
}

function onMdClick(e) {
  return handleMdClick(e, {
    onOpenUrl: (href) => api('open_url', href),
    copiedText: '✓',
  })
}

function closeLightbox() {
  preview.value = null
}

function closeFilePreview() {
  filePreview.value = null
  summaryText.value = null
}

function closeAll() {
  preview.value = null
  filePreview.value = null
  summaryText.value = null
}

function openPath(p) {
  if (p) api('open_path', p)
}

function openLocation(p) {
  if (p) api('open_location', p)
}

defineExpose({
  openPreview,
  openPreviewByPath,
  stepPreview,
  previewFile,
  openContentFile,
  closeLightbox,
  closeFilePreview,
  closeAll,
  isLightboxOpen: () => !!preview.value,
  isFilePreviewOpen: () => !!filePreview.value,
})
</script>

<template>
  <!-- 大图预览灯箱：点空白处/ESC 关闭，右上角关闭钮，底部悬浮操作条 -->
  <teleport to="body">
    <transition name="fade">
      <div v-if="preview" class="lightbox" :title="t('files.lightbox.closeHint')" @click.self="closeLightbox">
        <img :src="preview.url" class="lightbox-img" alt="" />
        <button class="lightbox-close" :title="t('files.lightbox.closeEsc')" @click="closeLightbox">✕</button>
        <div class="lightbox-bar">
          <button class="lightbox-btn" @click.stop="stepPreview(-1)">{{ t('files.lightbox.prev') }}</button>
          <span class="lightbox-name" :title="preview.path">
            {{ baseName(preview.path) }}
            <span v-if="imgItems.length" class="lightbox-count">
              {{ (preview.index ?? 0) + 1 }} / {{ imgItems.length }}
            </span>
          </span>
          <button class="lightbox-btn" @click.stop="stepPreview(1)">{{ t('files.lightbox.next') }}</button>
          <button class="lightbox-btn" @click="openPath(preview.path)">
            {{ t('files.lightbox.open') }}
          </button>
          <button class="lightbox-btn primary" @click="closeLightbox">{{ t('files.lightbox.close') }}</button>
        </div>
      </div>
    </transition>
  </teleport>

  <!-- 文件预览（文本/Markdown/PDF/音视频/图片） -->
  <n-modal
    :show="!!filePreview"
    preset="card"
    style="width:860px"
    :title="filePreview?.name || t('files.preview.title')"
    :mask-closable="true"
    :close-on-esc="true"
    @update:show="(v) => { if (!v) closeFilePreview() }"
  >
    <n-spin :show="previewLoading">
      <n-alert v-if="summaryText" :type="summaryText.ok ? 'success' : 'error'" style="margin-bottom:12px">
        <template #header>
          <n-space align="center" :wrap="false">
            <span>{{ summaryText.ok ? t('files.preview.aiSummary') : t('files.preview.summaryFail') }}</span>
            <n-button v-if="summaryText.ok" size="tiny" quaternary @click="copySummary">
              {{ t('files.preview.copy') }}
            </n-button>
          </n-space>
        </template>
        <span style="white-space:pre-wrap">{{ summaryText.ok ? summaryText.summary : summaryText.error }}</span>
      </n-alert>
      <div v-if="filePreview?.type === 'markdown'" class="md-body"
        v-html="renderMd(filePreview.content)" @click="onMdClick"></div>
      <div v-else-if="filePreview?.type === 'html'" class="fb-office"
        v-html="filePreview.content"></div>
      <pre v-else-if="filePreview?.type === 'text'" class="mono"
        style="white-space:pre-wrap;word-break:break-word;font-size:12.5px;line-height:1.6"><template v-if="previewHits"><span v-for="(s, i) in previewHits" :key="i" :class="{ 'fb-hit': s.hit }">{{ s.t }}</span></template><template v-else>{{ filePreview.content }}</template></pre>
      <iframe v-else-if="filePreview?.type === 'pdf'" :src="filePreview.url"
        style="width:100%;height:min(64vh, calc(84vh - 150px));border:0;border-radius:6px"></iframe>
      <video v-else-if="filePreview?.type === 'video'" :src="filePreview.url"
        controls autoplay style="width:100%;max-height:68vh;border-radius:8px;background:#000"></video>
      <audio v-else-if="filePreview?.type === 'audio'" :src="filePreview.url"
        controls autoplay style="width:100%;margin:24px 0"></audio>
      <div v-else-if="filePreview?.type === 'image'" class="fb-modal-image">
        <img :src="filePreview.url" :alt="filePreview.name" />
      </div>
      <n-empty v-else-if="filePreview?.type === 'unknown'"
        :description="isLegacyDoc(filePreview?.name) ? t('files.preview.docUnsupported') : t('files.preview.unsupported')" />
    </n-spin>
    <template #footer>
      <n-space>
        <n-button v-if="canSummarize" size="small" type="primary" ghost :loading="summarizing"
          @click="summarizeFile">{{ t('files.preview.aiSummarize') }}</n-button>
        <n-button size="small" @click="openPath(filePreview?.path)">{{ t('files.preview.openSystem') }}</n-button>
        <n-button size="small" @click="openLocation(filePreview?.path)">{{ t('files.preview.openLocation') }}</n-button>
        <n-button size="small" @click="closeFilePreview">{{ t('files.preview.close') }}</n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.fb-hit { background: #ffe08a; color: #1a1a1a; border-radius: 2px; padding: 0 1px; }
.md-body { line-height: 1.7; }
.md-body :deep(h1) { font-size: 1.5em; margin: 0.6em 0 0.3em; }
.md-body :deep(h2) { font-size: 1.3em; margin: 0.6em 0 0.3em; }
.md-body :deep(h3) { font-size: 1.15em; margin: 0.5em 0 0.3em; }
.md-body :deep(code) { background: rgba(127,127,127,.15); border-radius: 3px; padding: 1px 5px; }
.md-body :deep(.md-code) { background: rgba(127,127,127,.12); border-radius: 6px; padding: 10px 12px; overflow: auto; }
.md-body :deep(a) { color: #5a9cf8; }
.lightbox-count {
  opacity: .6;
  font-size: 12px;
  margin-left: 8px;
}
.fb-office { font-size: 13px; line-height: 1.7; padding: 4px 2px; overflow-x: auto; }
.fb-office :deep(table) { border-collapse: collapse; width: 100%; margin: 8px 0 14px; font-size: 12.5px; }
.fb-office :deep(td), .fb-office :deep(th) { border: 1px solid rgba(127,127,127,.35); padding: 4px 8px; text-align: left; }
.fb-office :deep(th) { background: rgba(127,127,127,.12); font-weight: 600; }
.fb-office :deep(h1) { font-size: 1.35em; margin: .5em 0 .25em; }
.fb-office :deep(h2) { font-size: 1.2em; margin: .5em 0 .25em; }
.fb-office :deep(h3) { font-size: 1.05em; margin: .6em 0 .2em; }
.fb-office :deep(h4) { font-size: 1em; margin: .6em 0 .2em; color: #5a9cf8; }
.fb-office :deep(p) { margin: 4px 0; }
.fb-office :deep(.fb-office-empty) { color: #999; }
</style>

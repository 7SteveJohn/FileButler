<script setup>
import { ref, onMounted, onUnmounted, onActivated, onDeactivated } from 'vue'
import { NAlert, NSpace, NText, NButton, NPagination, useMessage } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/bridge'
import { useFileSearch } from '../composables/useFileSearch'
import { useFileActions } from '../components/files/useFileActions'
import { isImg } from '../components/files/fileHelpers'
import FileDirTree from '../components/files/FileDirTree.vue'
import FileToolbar from '../components/files/FileToolbar.vue'
import VisualStrip from '../components/files/VisualStrip.vue'
import FileListView from '../components/files/FileListView.vue'
import FileGridView from '../components/files/FileGridView.vue'
import FileTimelineView from '../components/files/FileTimelineView.vue'
import FileContentResults from '../components/files/FileContentResults.vue'
import FileContextMenu from '../components/files/FileContextMenu.vue'
import FilePreviewLightbox from '../components/files/FilePreviewLightbox.vue'
import FileBatchModals from '../components/files/FileBatchModals.vue'

const message = useMessage()
const { t } = useI18n()

// ---------- 子组件引用 ----------
const dirTreeRef = ref(null)
const toolbarRef = ref(null)
const menuRef = ref(null)
const previewRef = ref(null)
const modalsRef = ref(null)

// ---------- 搜索 / 筛选 / 排序 / 视图 / 扫描进度 ----------
const {
  query, category, currentDir, loading, items, total, totalCapped,
  page, pageSize, thumbBase, sortBy, sortOrder, tagFilter, viewMode, exporting,
  parsedChips, parsedText, aiParsing, visualHits,
  contentResults, contentLoading,
  searchHistory, savedSearches,
  scanning, lastEvent, scanPct, scanStageText,
  timeRange, customRange,
  brokenThumbs, canThumb, markThumbBroken, thumbUrl, previewUrl, contentThumb, imgItems,
  refresh, updateItemTags, searchContent, onQueryInput, dismissChip, runAiDeepParse,
  loadSearchHistory, saveHistory, deleteHistoryItem, pickHistory,
  loadSavedSearches, saveSearch, applySaved, removeSaved,
  pickCategory, pickDir, clearSearchAndFilters,
  setViewMode, pickTimeRange, onCustomRange, exportCsv,
} = useFileSearch({ t, message })

const {
  tagOptions, tagList, tagSel,
  loadTags, deleteTag, renameTag, initRowTagSel, updateRowTagSel, createTag, saveTags,
  favSet, favList,
  loadFavs, toggleFav, openFav, editFavNote, removeFav,
  checkedRows, transferring,
  checkedRowObjs, toggleCheck, trashSelected, transferFiles, copyPaths,
} = useFileActions({ t, message, items, refresh, updateItemTags })

const dirExpanded = ref(true)
const toggleDirTree = () => { dirExpanded.value = !dirExpanded.value }
const onSortByChange = (v) => { sortBy.value = v; page.value = 1; refresh() }
const onSortOrderChange = (v) => { sortOrder.value = v; page.value = 1; refresh() }
const onTagFilterChange = (v) => { tagFilter.value = v; page.value = 1; refresh() }
const onSaveSearch = async (name, done) => { if (await saveSearch(name)) done?.() }
const onRenamed = () => { checkedRows.value = []; refresh() }

// ---------- 文件打开 / 预览 / 菜单桥接 ----------
function openItem(it) { api('open_path', it.path) }
function openPreview(it) { previewRef.value?.openPreview(it) }
function openPreviewByPath(p) { previewRef.value?.openPreviewByPath(p) }
function previewFile(it) { previewRef.value?.previewFile(it) }
function onOpenContentFile(p, hint) { previewRef.value?.openContentFile(p, hint, query.value) }
function openMenu(e, row) { menuRef.value?.open(e, row) }
function openRename() { modalsRef.value?.openRename() }
function startSingleRename(path) { modalsRef.value?.startSingleRename(path) }
function openTool(kind, path) { modalsRef.value?.openTool(kind, path) }
function goToView(target) { window.dispatchEvent(new CustomEvent('fb-goto', { detail: target })) }

// 回车即走：Enter 打开第一项结果；Shift+Enter 搜内容（RAG 较慢，不混在打字流里）
function onSearchEnter(e) {
  saveHistory()
  if (e.shiftKey) {
    searchContent()
    return
  }
  if (!checkedRows.value.length && items.value.length) {
    api('open_path', items.value[0].path)
  }
}

// ---------- 快捷键（仅在本页激活且快速唤起层未打开时响应，防止 KeepAlive 下跨页劫持按键） ----------
const isActive = ref(true)

function onKeydown(e) {
  if (!isActive.value || document.querySelector('.fb-ql-backdrop')) return
  const tag = e.target?.tagName
  const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || e.target?.isContentEditable
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
    e.preventDefault()
    e.stopPropagation()
    toolbarRef.value?.focusSearch()
    return
  }
  if (inInput) return
  const lightboxOpen = previewRef.value?.isLightboxOpen()
  const filePreviewOpen = previewRef.value?.isFilePreviewOpen()
  // Space：拦掉默认行为（滚动 / 复选框在 keyup 上的激活），实际开关逻辑在 onKeyUp
  if (e.key === ' ' && (lightboxOpen || filePreviewOpen || checkedRows.value.length)) {
    e.preventDefault()
    e.stopPropagation()
    return
  }
  // 灯箱：Esc 关闭，←/→ 翻页
  if (lightboxOpen) {
    if (e.key === 'Escape') {
      e.preventDefault(); e.stopPropagation(); previewRef.value?.closeLightbox()
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault(); e.stopPropagation(); previewRef.value?.stepPreview(-1)
    } else if (e.key === 'ArrowRight') {
      e.preventDefault(); e.stopPropagation(); previewRef.value?.stepPreview(1)
    }
    return
  }
  // 文件预览弹窗：Esc 关闭
  if (filePreviewOpen) {
    if (e.key === 'Escape') {
      e.preventDefault(); e.stopPropagation(); previewRef.value?.closeFilePreview()
    }
    return
  }
  if (modalsRef.value?.isRenameOpen()) return // 重命名弹窗打开时不响应列表快捷键
  if (e.key === '?') {
    e.preventDefault(); e.stopPropagation(); modalsRef.value?.openKeys()
    return
  }
  if (!checkedRows.value.length) return // 未选中时不劫持任何按键
  if (e.key === 'Enter') {
    e.preventDefault(); e.stopPropagation()
    api('open_path', checkedRows.value[0])
  } else if (e.key === 'F2') {
    e.preventDefault(); e.stopPropagation()
    checkedRows.value.length === 1 ? startSingleRename(checkedRows.value[0]) : openRename()
  } else if (e.key === 'Delete') {
    e.preventDefault(); e.stopPropagation()
    trashSelected()
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {
    e.preventDefault(); e.stopPropagation()
    checkedRows.value = items.value.map((r) => r.path)
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'c') {
    e.preventDefault(); e.stopPropagation()
    copyPaths()
  }
}

// Space 的开/关都在 keyup 处理：keydown 阶段复选框尚未消费空格，
// 此时切状态会被 keyup 的默认激活行为立刻翻回去
function onKeyUp(e) {
  if (!isActive.value || document.querySelector('.fb-ql-backdrop')) return
  if (e.key !== ' ') return
  const tag = e.target?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || e.target?.isContentEditable) return
  if (previewRef.value?.isLightboxOpen() || previewRef.value?.isFilePreviewOpen()) {
    e.preventDefault(); e.stopPropagation()
    previewRef.value?.closeAll()
    return
  }
  if (modalsRef.value?.isRenameOpen() || !checkedRows.value.length) return
  e.preventDefault(); e.stopPropagation()
  const p = checkedRows.value[0]
  const row = items.value.find((x) => x.path === p) || { path: p }
  isImg(row) ? openPreview(row) : previewFile(row)
}

// 后端 SendTo/右键 触发的 toast 通知（App.vue 顶层不能 useMessage，转发到这里）
function onToast(e) {
  const d = e?.detail
  if (!d) return
  if (d.type === 'success') message.success(d.text)
  else if (d.type === 'error') message.error(d.text)
  else message.info(d.text)
}

onActivated(() => {
  dirTreeRef.value?.ensureLoaded()
  isActive.value = true
  loadTags()
  loadFavs()
})

onDeactivated(() => {
  isActive.value = false
  menuRef.value?.close()
})

onMounted(() => {
  // 捕获阶段：赶在聚焦的复选框等控件消费按键之前处理列表快捷键
  window.addEventListener('keydown', onKeydown, true)
  window.addEventListener('keyup', onKeyUp, true)
  window.addEventListener('fb-toast', onToast)
  loadTags()
  loadSearchHistory()
  loadFavs()
  loadSavedSearches()
  api('get_ui_state').then(({ state }) => {
    const m = state && state.view_mode
    if (m === 'grid' || m === 'timeline') viewMode.value = m
  }).catch(() => {})
})

onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown, true)
  window.removeEventListener('keyup', onKeyUp, true)
  window.removeEventListener('fb-toast', onToast)
})

refresh()
</script>

<template>
  <div class="fb-page fb-files-page">
    <div class="fb-files-shell">
      <FileDirTree
        ref="dirTreeRef"
        :expanded="dirExpanded"
        :current-dir="currentDir"
        @pick-dir="pickDir"
        @toggle="toggleDirTree"
      />

      <!-- 右侧主区：顶部搜索筛选固定，下方单一滚动区彻底消除双滚动条与表头重影 -->
      <div class="fb-files-main">
        <div class="fb-files-top">
          <FileToolbar
            ref="toolbarRef"
            :query="query"
            :search-history="searchHistory"
            :content-loading="contentLoading"
            :dir-expanded="dirExpanded"
            :sort-by="sortBy"
            :sort-order="sortOrder"
            :tag-filter="tagFilter"
            :tag-options="tagOptions"
            :tag-list="tagList"
            :fav-list="favList"
            :exporting="exporting"
            :view-mode="viewMode"
            :scanning="scanning"
            :scan-pct="scanPct"
            :scan-stage-text="scanStageText"
            :parsed-chips="parsedChips"
            :parsed-text="parsedText"
            :ai-parsing="aiParsing"
            :saved-searches="savedSearches"
            :category="category"
            :current-dir="currentDir"
            :total="total"
            :total-capped="totalCapped"
            :last-event="lastEvent"
            :checked-count="checkedRows.length"
            :transferring="transferring"
            @query-input="onQueryInput"
            @pick-history="pickHistory"
            @delete-history="deleteHistoryItem"
            @search-enter="onSearchEnter"
            @search-content="searchContent"
            @toggle-dir-tree="toggleDirTree"
            @update:sort-by="onSortByChange"
            @update:sort-order="onSortOrderChange"
            @update:tag-filter="onTagFilterChange"
            @rename-tag="renameTag"
            @delete-tag="deleteTag"
            @open-fav="openFav"
            @edit-fav-note="editFavNote"
            @remove-fav="removeFav"
            @export-csv="exportCsv"
            @set-view-mode="setViewMode"
            @dismiss-chip="dismissChip"
            @ai-deep-parse="runAiDeepParse"
            @apply-saved="applySaved"
            @remove-saved="removeSaved"
            @save-search="onSaveSearch"
            @pick-category="pickCategory"
            @reset-all="clearSearchAndFilters"
            @transfer="(mode) => transferFiles(mode)"
            @open-rename="openRename"
            @trash-selected="() => trashSelected()"
            @copy-paths="copyPaths"
            @clear-checked="checkedRows = []"
          >
            <template #visual-strip>
              <VisualStrip
                :hits="visualHits"
                :broken-thumbs="brokenThumbs"
                :content-thumb="contentThumb"
                @close="visualHits = []"
                @preview="openPreviewByPath"
                @thumb-error="markThumbBroken"
              />
            </template>
          </FileToolbar>
        </div>

        <!-- 单一主滚动区：列表 / 网格 / 时间线 / 分页 / 内容检索结果 -->
        <div class="fb-files-body">
          <FileTimelineView
            v-if="viewMode === 'timeline'"
            :items="items"
            :loading="loading"
            :time-range="timeRange"
            :custom-range="customRange"
            :checked-rows="checkedRows"
            :can-thumb="canThumb"
            :thumb-url="thumbUrl"
            @pick-time-range="pickTimeRange"
            @custom-range="onCustomRange"
            @toggle-check="toggleCheck"
            @open-preview="openPreview"
            @preview-file="previewFile"
            @open-item="openItem"
            @thumb-error="markThumbBroken"
          />

          <FileGridView
            v-else-if="viewMode === 'grid'"
            :items="items"
            :loading="loading"
            :checked-rows="checkedRows"
            :can-thumb="canThumb"
            :thumb-url="thumbUrl"
            @toggle-check="toggleCheck"
            @open-preview="openPreview"
            @preview-file="previewFile"
            @open-item="openItem"
            @thumb-error="markThumbBroken"
          />

          <FileListView
            v-else
            :items="items"
            :loading="loading"
            :checked-rows="checkedRows"
            :fav-set="favSet"
            :tag-options="tagOptions"
            :tag-sel="tagSel"
            :can-thumb="canThumb"
            :thumb-url="thumbUrl"
            :create-tag="createTag"
            @update:checked-rows="(keys) => (checkedRows = keys)"
            @open-item="openItem"
            @open-preview="openPreview"
            @preview-file="previewFile"
            @open-menu="openMenu"
            @toggle-fav="toggleFav"
            @thumb-error="markThumbBroken"
            @init-row-tags="initRowTagSel"
            @update-row-tags="updateRowTagSel"
            @save-tags="saveTags"
          />

          <!-- 搜索 0 结果智能引导条 -->
          <n-alert v-if="query && !loading && !items.length" type="info" :bordered="false" style="margin-top:12px"
            :title="t('files.zeroGuide.title', { q: query })">
            <n-space vertical size="small">
              <n-text depth="2" style="font-size:12.5px">{{ t('files.zeroGuide.hint') }}</n-text>
              <n-space size="small">
                <n-button size="small" type="primary" secondary @click="searchContent">
                  {{ t('files.zeroGuide.searchContent') }}
                </n-button>
                <n-button size="small" secondary @click="goToView('knowledge')">
                  {{ t('files.zeroGuide.askKb') }}
                </n-button>
                <n-button size="small" quaternary @click="clearSearchAndFilters">
                  {{ t('files.zeroGuide.resetFilters') }}
                </n-button>
              </n-space>
            </n-space>
          </n-alert>

          <n-space v-if="total > pageSize" justify="center" style="margin-top:12px">
            <n-pagination v-model:page="page" :page-count="Math.ceil(total / pageSize)"
              @update:page="refresh" />
          </n-space>

          <FileContentResults
            :results="contentResults"
            :loading="contentLoading"
            :query="query"
            :broken-thumbs="brokenThumbs"
            :content-thumb="contentThumb"
            @close="contentResults = null"
            @preview-image="openPreviewByPath"
            @open-file="onOpenContentFile"
            @thumb-error="markThumbBroken"
          />
        </div>
      </div>
    </div>

    <FileContextMenu
      ref="menuRef"
      :checked-rows="checkedRows"
      :fav-set="favSet"
      @open-item="openItem"
      @open-preview="openPreview"
      @preview-file="previewFile"
      @toggle-fav="toggleFav"
      @transfer="transferFiles"
      @single-rename="startSingleRename"
      @open-tool="openTool"
      @trash="trashSelected"
    />

    <FilePreviewLightbox
      ref="previewRef"
      :img-items="imgItems"
      :thumb-base="thumbBase"
      :preview-url="previewUrl"
    />

    <FileBatchModals
      ref="modalsRef"
      :get-checked-row-objs="checkedRowObjs"
      :checked-count="checkedRows.length"
      @renamed="onRenamed"
    />
  </div>
</template>

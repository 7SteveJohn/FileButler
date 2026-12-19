import { ref, shallowRef, computed, onUnmounted } from 'vue'
import { api, on } from '../lib/bridge'
import { isImg, startOfDay } from '../components/files/fileHelpers'

export const CLEAR_HIST_VAL = '__fb_clear_hist__'

export function useFileSearch({ t, message }) {
  // ---------- 核心检索与分页状态 ----------
  const query = ref('')
  const category = ref(null)
  const currentDir = ref(null)       // 当前目录过滤（null = 全部）
  const loading = ref(false)
  // 使用 shallowRef 跳过单页 120+ 文件对象的深度 Proxy 包装，切页与输入防抖更轻快
  const items = shallowRef([])
  const total = ref(0)
  const totalCapped = ref(false)     // FTS 命中超过 5000：计数封顶，显示 5000+
  const page = ref(1)
  const pageSize = 120
  const thumbBase = ref(null)
  const sortBy = ref('mtime')
  const sortOrder = ref('desc')
  const tagFilter = ref([])          // 筛选选中的标签 id
  const viewMode = ref('list')       // list | grid | timeline
  const exporting = ref(false)

  // ---------- 自然语言理解胶囊 & 视觉匹配 ----------
  const parsedChips = ref([])        // v1.6.0 自然语言实时理解胶囊
  const parsedText = ref('')
  const disabledChips = ref([])      // 用户点 × 剔除的解析条件 key
  const aiParsing = ref(false)
  const visualHits = ref([])         // v1.6.0 Chinese-CLIP 实时自然语言画面命中（~20ms）

  // ---------- 内容搜索（知识库文档 + 图片语义描述） ----------
  const contentResults = ref(null)
  const contentLoading = ref(false)

  // ---------- 搜索历史 & 保存的智能筛选 ----------
  const searchHistory = ref([])
  const savedSearches = ref([])

  // ---------- 扫描进度 & 实时文件事件 ----------
  const scanning = ref(null)         // {stage, i, n, detail}
  const lastEvent = ref(null)

  // 扫描进度百分比：真正 done 之前封顶 99%，避免流式扫描超过历史总数时出现假 100%
  const scanPct = computed(() => {
    const s = scanning.value
    if (!s) return 0
    if (s.stage === 'done') return 100
    if (!s.n) return 12
    if (s.i >= s.n) return 99
    return Math.min(99, Math.round((s.i / s.n) * 100))
  })

  const scanStageText = computed(() => ({
    scan: t('files.scan.scan'),
    index: t('files.scan.index'),
    clean: t('files.scan.clean'),
    done: t('files.scan.done'),
  }[scanning.value?.stage] || t('files.scan.scan')))

  // ---------- 时间线区间（左闭右开 mtime>=from AND mtime<to，to=null 不设上界） ----------
  const timeRange = ref('all')       // all | today | week | month | custom
  const customRange = ref(null)      // [ms, ms]，n-date-picker daterange

  const mtimeRange = computed(() => {
    const now = new Date()
    if (timeRange.value === 'today') return { from: +startOfDay(now) / 1000, to: null }
    if (timeRange.value === 'week') {
      const d = startOfDay(now)
      d.setDate(d.getDate() - ((d.getDay() + 6) % 7)) // 周一为一周起点
      return { from: +d / 1000, to: null }
    }
    if (timeRange.value === 'month') {
      const d = startOfDay(now)
      d.setDate(1)
      return { from: +d / 1000, to: null }
    }
    if (timeRange.value === 'custom') {
      const v = customRange.value
      if (!Array.isArray(v) || v.length !== 2 || !v[0] || !v[1]) return { from: null, to: null }
      return {
        from: +startOfDay(v[0]) / 1000,
        to: +startOfDay(new Date(v[1]).getTime() + 86400000) / 1000, // 结束日整天算入内
      }
    }
    return { from: null, to: null }
  })

  // ---------- 缩略图容错 ----------
  // Pillow 不解 SVG，且破损图 / 监控根外的 SendTo 文件 /thumb 会回 403/404，
  // 失败路径记入 brokenThumbs 自动回退彩色扩展名徽章，杜绝界面出现碎图图标
  const brokenThumbs = ref(new Set())
  const canThumb = (it) =>
    isImg(it) && (it.ext || '').toLowerCase() !== 'svg' && !!thumbBase.value && !brokenThumbs.value.has(it.path)

  function markThumbBroken(p) {
    if (!p || brokenThumbs.value.has(p)) return
    const next = new Set(brokenThumbs.value)
    next.add(p)
    brokenThumbs.value = next
  }

  const thumbUrl = (it) => `${thumbBase.value}/thumb?p=${encodeURIComponent(it.path)}`
  const previewUrl = (it) => `${thumbBase.value}/preview?p=${encodeURIComponent(it.path)}`
  const contentThumb = (r) => (thumbBase.value ? `${thumbBase.value}/thumb?p=${encodeURIComponent(r.file_path)}` : '')

  const imgItems = computed(() => items.value.filter(isImg))

  // ---------- 视觉匹配（Chinese-CLIP，不阻塞列表渲染） ----------
  let visualSeq = 0
  async function refreshVisualHits(q, dis) {
    const txt = (q || '').trim()
    if (!txt) {
      visualSeq++
      visualHits.value = []
      return
    }
    const seq = ++visualSeq
    try {
      const r = await api('search_visual_images', txt, dis, 8)
      if (seq !== visualSeq) return
      visualHits.value = (r && r.items) || []
    } catch (e) {
      if (seq === visualSeq) visualHits.value = []
    }
  }

  // ---------- 列表刷新（带竞态序号与页码越界自愈） ----------
  let refreshSeq = 0
  async function refresh() {
    const seq = ++refreshSeq
    loading.value = true
    try {
      if (!thumbBase.value) {
        // 只要缩略图服务地址——get_status 里 Ollama 探测 + 83 万行统计太重，
        // 不能作为列表页每次进入的前置依赖
        const tb = await api('thumb_base')
        thumbBase.value = tb.base
      }
      const dis = disabledChips.value.length ? disabledChips.value : null
      const tags = tagFilter.value.length ? tagFilter.value : null
      let r = await api(
        'browse_files', query.value || null, category.value, null,
        (page.value - 1) * pageSize, pageSize, sortBy.value, sortOrder.value,
        tags, mtimeRange.value.from, mtimeRange.value.to, dis,
      )
      if (seq !== refreshSeq) return
      // 页码越界自愈（如在末页删除文件或筛选缩小后当前页为空）：自动退回最后一页重取
      if (!r.items.length && r.total > 0 && page.value > 1) {
        page.value = Math.max(1, Math.ceil(r.total / pageSize))
        r = await api(
          'browse_files', query.value || null, category.value, null,
          (page.value - 1) * pageSize, pageSize, sortBy.value, sortOrder.value,
          tags, mtimeRange.value.from, mtimeRange.value.to, dis,
        )
        if (seq !== refreshSeq) return
      }
      items.value = r.items
      total.value = r.total
      totalCapped.value = !!r.total_capped
      parsedChips.value = r.parsed_chips || []
      parsedText.value = r.parsed_text || ''
      // 异步毫秒级并发触发本地 Chinese-CLIP 画面语义搜索（不阻塞列表渲染）
      refreshVisualHits(query.value, dis)
    } catch (e) {
      if (seq !== refreshSeq) return
      // SQLite 错误（IntegrityError 等）通常是临时状态，只 console 不打扰用户
      console.error('refresh failed:', e)
      message.warning(t('files.msg.listFail'))
    }
    if (seq === refreshSeq) loading.value = false
  }

  // 更新单行标签字符串（配合 shallowRef，确保表格立即重绘该行）
  function updateItemTags(path, tagsStr) {
    items.value = items.value.map((x) => (x.path === path ? { ...x, tags: tagsStr } : x))
  }

  // ---------- 内容搜索 ----------
  let contentSeq = 0
  async function searchContent() {
    if (!query.value.trim()) {
      contentSeq++
      contentResults.value = null
      contentLoading.value = false
      return
    }
    const seq = ++contentSeq
    contentLoading.value = true
    try {
      const dis = disabledChips.value.length ? disabledChips.value : null
      const r = await api('global_search', query.value, dis)
      if (seq !== contentSeq) return
      contentResults.value = r.content
      if (Array.isArray(r.parsed_chips)) parsedChips.value = r.parsed_chips
      if (typeof r.parsed_text === 'string') parsedText.value = r.parsed_text
    } catch (e) {
      if (seq !== contentSeq) return
      message.error(String(e))
    }
    if (seq === contentSeq) contentLoading.value = false
  }

  // ---------- 输入防抖 & 理解胶囊 ----------
  let searchTimer = null
  function onQueryInput(val) {
    // n-auto-complete 的清空按钮 emit 的是 null 而不是 ''（AutoComplete.handleClear
    // → doUpdateValue(null)）。不归一会让下面和模板里的 query.trim() 抛 TypeError，
    // 而渲染期抛错的后果是搜索栏之后的整片界面都不渲染——看起来就是「全没了」。
    if (val !== undefined) query.value = val == null ? '' : val
    else if (query.value == null) query.value = ''
    disabledChips.value = []
    if (!query.value.trim()) {
      currentDir.value = null
      contentResults.value = null
      parsedChips.value = []
      parsedText.value = ''
      visualHits.value = []
    }
    page.value = 1
    clearTimeout(searchTimer)
    // 120ms：「输入即结果」——防抖过长会打断打字节奏
    searchTimer = setTimeout(() => {
      refresh()
    }, 120)
  }

  function dismissChip(key) {
    if (!disabledChips.value.includes(key)) {
      disabledChips.value = [...disabledChips.value, key]
    }
    page.value = 1
    refresh()
    if (contentResults.value) searchContent()
  }

  async function runAiDeepParse() {
    const q = (query.value || '').trim()
    if (!q || aiParsing.value) return
    aiParsing.value = true
    try {
      const r = await api('ai_parse_query', q)
      if (r && r.ok && r.suggested_query) {
        disabledChips.value = []
        query.value = r.suggested_query
        page.value = 1
        message.success(t('files.toolbar.aiDeepDone'))
        refresh()
        searchContent()
      } else {
        message.warning(t('files.toolbar.aiDeepFail', { e: (r && r.error) || '' }))
      }
    } catch (e) {
      message.warning(t('files.toolbar.aiDeepFail', { e: String(e) }))
    } finally {
      aiParsing.value = false
    }
  }

  // ---------- 搜索历史 ----------
  async function loadSearchHistory() {
    try {
      searchHistory.value = (await api('search_history')).history
    } catch (e) { /* 忽略 */ }
  }

  function saveHistory() {
    const q = query.value.trim()
    if (q) api('save_search_history', q)
  }

  async function deleteHistoryItem(q) {
    try {
      const r = await api('delete_search_history', q)
      searchHistory.value = r.history || searchHistory.value.filter((x) => x !== q)
    } catch (e) { /* 忽略 */ }
  }

  async function clearHistoryAll() {
    try {
      await api('clear_search_history')
      searchHistory.value = []
    } catch (e) { /* 忽略 */ }
  }

  function pickHistory(v) {
    clearTimeout(searchTimer)
    if (v === CLEAR_HIST_VAL) {
      query.value = ''
      disabledChips.value = []
      parsedChips.value = []
      parsedText.value = ''
      visualHits.value = []
      clearHistoryAll()
      return
    }
    query.value = v
    disabledChips.value = []
    page.value = 1
    refresh()
  }

  // ---------- 保存的智能筛选 ----------
  async function loadSavedSearches() {
    try {
      savedSearches.value = (await api('list_saved_searches')).items
    } catch (e) { /* 忽略 */ }
  }

  async function saveSearch(nameRaw) {
    const q = query.value.trim()
    if (!q) {
      message.warning(t('files.msg.needQuery'))
      return false
    }
    const name = (nameRaw || '').trim()
    if (!name) {
      message.warning(t('files.msg.needName'))
      return false
    }
    const r = await api('save_search', name, q)
    if (r.ok) {
      message.success(t('files.msg.filterSaved'))
      loadSavedSearches()
      return true
    }
    message.error(r.error || t('files.msg.saveFailed'))
    return false
  }

  function applySaved(s) {
    clearTimeout(searchTimer)
    query.value = s.query
    currentDir.value = null
    disabledChips.value = []
    page.value = 1
    refresh()
    searchContent()
  }

  async function removeSaved(s) {
    await api('delete_saved_search', s.name)
    loadSavedSearches()
  }

  // ---------- 分类 / 目录 / 排序 / 时间线 / 视图模式 ----------
  function pickCategory(c) {
    category.value = category.value === c ? null : c
    page.value = 1
    refresh()
  }

  // 目录树 → 点击过滤（path: 语法）
  function pickDir(dir) {
    clearTimeout(searchTimer)
    currentDir.value = dir || null
    disabledChips.value = []
    if (!dir) {
      query.value = ''
    } else {
      query.value = /\s/.test(dir) ? `path:"${dir}"` : `path:${dir}`
    }
    page.value = 1
    refresh()
  }

  function clearSearchAndFilters() {
    clearTimeout(searchTimer)
    query.value = ''
    category.value = null
    currentDir.value = null
    disabledChips.value = []
    contentResults.value = null
    parsedChips.value = []
    parsedText.value = ''
    visualHits.value = []
    page.value = 1
    refresh()
  }

  function setViewMode(m) {
    viewMode.value = m
    if (m === 'timeline') {
      // 时间线按天分组，必须按修改时间倒序才有意义
      sortBy.value = 'mtime'
      sortOrder.value = 'desc'
      page.value = 1
      refresh()
    }
    api('set_ui_state', 'view_mode', m).catch(() => {})
  }

  function pickTimeRange(k) {
    timeRange.value = k
    if (k === 'custom' && !customRange.value) {
      const end = startOfDay(new Date())
      customRange.value = [+new Date(+end - 6 * 86400000), +end] // 首次给「近 7 天」
    }
    page.value = 1
    refresh()
  }

  function onCustomRange(v) {
    customRange.value = v
    page.value = 1
    refresh()
  }

  async function exportCsv() {
    exporting.value = true
    try {
      const r = await api('export_csv', query.value || null, category.value, sortBy.value, sortOrder.value)
      if (!r.count) {
        message.warning(t('files.msg.exportNone'))
        return
      }
      const blob = new Blob([r.csv], { type: 'text/csv;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `文件清单-${new Date().toISOString().slice(0, 10)}.csv`
      a.click()
      URL.revokeObjectURL(url)
      message.success(t('files.msg.exported', { n: r.count }))
    } catch (e) {
      message.error(t('files.msg.exportFailed', { e }))
    } finally {
      exporting.value = false
    }
  }

  // ---------- 扫描 & 实时事件订阅 ----------
  const offs = [
    on('lib_scan_start', () => { scanning.value = { stage: 'scan', i: 0, n: 0, detail: '' } }),
    on('lib_scan_progress', (p) => { scanning.value = p }),
    on('lib_scan_done', (p) => {
      scanning.value = null
      if (p.result && p.result.added != null) {
        message.success(t('files.msg.indexUpdated', {
          a: p.result.added,
          u: p.result.updated,
          r: p.result.removed,
          t: p.stats.files,
        }))
      }
      refresh()
    }),
    on('lib_scan_error', (e) => {
      scanning.value = null
      message.error(String(e))
    }),
    on('lib_file_event', (e) => { lastEvent.value = e }),
    // 窗口从托盘恢复：隐藏期间事件被后端跳过，重新拉一次数据自愈
    on('lib_resync', () => {
      scanning.value = null
      lastEvent.value = null
      refresh()
    }),
  ]

  onUnmounted(() => {
    clearTimeout(searchTimer)
    offs.forEach((f) => f())
  })

  return {
    query, category, currentDir, loading, items, total, totalCapped,
    page, pageSize, thumbBase, sortBy, sortOrder, tagFilter, viewMode, exporting,
    parsedChips, parsedText, disabledChips, aiParsing, visualHits,
    contentResults, contentLoading,
    searchHistory, savedSearches,
    scanning, lastEvent, scanPct, scanStageText,
    timeRange, customRange, mtimeRange,
    brokenThumbs, canThumb, markThumbBroken, thumbUrl, previewUrl, contentThumb, imgItems,
    refresh, updateItemTags, searchContent, onQueryInput, dismissChip, runAiDeepParse,
    loadSearchHistory, saveHistory, deleteHistoryItem, clearHistoryAll, pickHistory,
    loadSavedSearches, saveSearch, applySaved, removeSaved,
    pickCategory, pickDir, clearSearchAndFilters,
    setViewMode, pickTimeRange, onCustomRange, exportCsv,
  }
}

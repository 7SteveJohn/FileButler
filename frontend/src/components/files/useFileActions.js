import { ref } from 'vue'
import { api } from '../../lib/bridge'
import { baseName } from './fileHelpers'

// 管理标签、收藏夹与批量选择/传输/删除/复制路径动作，保持 Files.vue 聚焦页面编排
export function useFileActions({ t, message, items, refresh, updateItemTags }) {
  // ---------- 标签 ----------
  const tagOptions = ref([])   // {label, value:id}
  const tagList = ref([])      // {id, name, c}
  const tagSel = ref({})       // path -> [tag_ids]（行内编辑暂存）

  async function loadTags() {
    try {
      const r = await api('list_tags')
      tagList.value = r.tags || []
      tagOptions.value = (r.tags || []).map((tg) => ({ label: tg.name, value: tg.id }))
    } catch (e) { /* 忽略 */ }
  }

  async function deleteTag(tg) {
    if (!window.confirm(t('files.confirmMsg.delTag', { name: tg.name }))) return
    await api('delete_tag', tg.id)
    tagList.value = tagList.value.filter((x) => x.id !== tg.id)
    tagOptions.value = tagOptions.value.filter((o) => o.value !== tg.id)
    message.success(t('files.msg.tagDeleted'))
  }

  async function renameTag(tg) {
    const name = window.prompt(t('files.confirmMsg.newTagName'), tg.name)
    if (!name || !name.trim() || name.trim() === tg.name) return
    await api('rename_tag', tg.id, name.trim())
    loadTags()
    message.success(t('files.msg.tagRenamed'))
  }

  function initRowTagSel(r) {
    const names = (r.tags || '').split('|').filter(Boolean)
    tagSel.value[r.path] = tagOptions.value.filter((o) => names.includes(o.label)).map((o) => o.value)
  }

  function updateRowTagSel(path, val) {
    tagSel.value[path] = val
  }

  function createTag(label) {
    const trimmed = (label || '').trim()
    return { label: trimmed, value: 'new:' + trimmed }
  }

  async function saveTags(r) {
    const raw = tagSel.value[r.path] || []
    const ids = []
    let createdAny = false
    for (const v of raw) {
      if (typeof v === 'string' && v.startsWith('new:')) {
        const name = v.slice(4).trim()
        if (name) {
          const added = await api('add_tag', name)
          if (added && added.id) { ids.push(added.id); createdAny = true }
        }
      } else if (v != null) {
        ids.push(v)
      }
    }
    if (createdAny) await loadTags()
    const ok = await api('set_file_tags', r.path, ids)
    if (ok && ok.ok !== false) {
      const names = tagOptions.value.filter((o) => ids.includes(o.value)).map((o) => o.label)
      updateItemTags(r.path, names.length ? names.join('|') : null)
      tagSel.value[r.path] = ids
      message.success(names.length ? t('files.msg.tagSaved') : t('files.msg.tagCleared'))
      loadTags()
    } else {
      message.error(t('files.msg.saveFailed'))
    }
  }

  // ---------- 收藏夹 ----------
  const favSet = ref(new Set())
  const favList = ref([])

  async function loadFavs() {
    try {
      favList.value = (await api('list_favorites')).items
      favSet.value = new Set(favList.value.map((x) => x.path))
    } catch (e) { /* 忽略 */ }
  }

  async function toggleFav(row) {
    if (favSet.value.has(row.path)) {
      await api('remove_favorite', row.path)
      favSet.value = new Set([...favSet.value].filter((p) => p !== row.path))
      favList.value = favList.value.filter((x) => x.path !== row.path)
      message.info(t('files.msg.unfav'))
    } else {
      await api('add_favorite', row.path)
      favSet.value = new Set([...favSet.value, row.path])
      favList.value = [...favList.value, { path: row.path, note: '' }]
      message.success(t('files.msg.fav'))
    }
  }

  function openFav(p) { api('open_path', p) }

  async function editFavNote(f) {
    const v = window.prompt(t('files.confirmMsg.notePrompt'), f.note || '')
    if (v === null) return
    const note = v.trim()
    if (note === (f.note || '')) return
    const r = await api('set_favorite_note', f.path, note)
    if (r && r.ok === false) { message.error(r.error || t('files.msg.saveFailed')); return }
    f.note = note
    message.success(note ? t('files.msg.noteSaved') : t('files.msg.noteCleared'))
  }

  async function removeFav(p) {
    await api('remove_favorite', p)
    favList.value = favList.value.filter((x) => x.path !== p)
    favSet.value = new Set([...favSet.value].filter((x) => x !== p))
  }

  // ---------- 批量勾选 / 传输 / 删除 / 复制路径 ----------
  const checkedRows = ref([])
  const transferring = ref(false)

  // checkedRows 绑定 row-key（路径字符串），列表/网格/时间线三视图互通
  function checkedRowObjs() {
    const byPath = new Map(items.value.map((x) => [x.path, x]))
    return checkedRows.value.map((p) => byPath.get(p) || { path: p, name: baseName(p) })
  }

  function toggleCheck(p) {
    checkedRows.value = checkedRows.value.includes(p)
      ? checkedRows.value.filter((x) => x !== p)
      : [...checkedRows.value, p]
  }

  async function trashSelected(paths = null) {
    const fromChecked = !Array.isArray(paths)
    const target = fromChecked ? [...checkedRows.value] : paths
    if (!target.length) return
    if (!window.confirm(t('files.confirmMsg.trash', { n: target.length }))) return
    const r = await api('trash_files', JSON.parse(JSON.stringify(target)))
    const okN = r.results.filter((x) => x.ok).length
    message.success(t('files.msg.trashed', { ok: okN, all: target.length }))
    if (fromChecked) checkedRows.value = []
    refresh()
  }

  async function transferFiles(mode, paths = null) {
    const fromChecked = !Array.isArray(paths)
    const target = fromChecked ? [...checkedRows.value] : paths
    if (!target.length) return
    const dest = await api('pick_folder')
    if (!dest) return
    transferring.value = true
    try {
      const r = await api('transfer_files', JSON.parse(JSON.stringify(target)), dest, mode)
      const ok = r.results.filter((x) => x.ok).length
      const fail = r.results.length - ok
      if (fail === 0) {
        const tip = mode === 'move' ? t('files.msg.undoHint') : ''
        message.success(mode === 'move'
          ? t('files.msg.moved', { n: ok, tip })
          : t('files.msg.copied', { n: ok, tip }))
      } else {
        message.warning(t(mode === 'move' ? 'files.msg.partialMove' : 'files.msg.partialCopy', { ok, fail }))
      }
      if (fromChecked) checkedRows.value = []
      refresh()
    } catch (e) {
      message.error(String(e))
    } finally {
      transferring.value = false
    }
  }

  async function copyPaths() {
    try {
      await navigator.clipboard.writeText([...checkedRows.value].join('\n'))
      message.success(t('files.msg.pathCopied'))
    } catch (e) {
      message.error(t('files.msg.copyFailed'))
    }
  }

  return {
    tagOptions, tagList, tagSel,
    loadTags, deleteTag, renameTag, initRowTagSel, updateRowTagSel, createTag, saveTags,
    favSet, favList,
    loadFavs, toggleFav, openFav, editFavNote, removeFav,
    checkedRows, transferring,
    checkedRowObjs, toggleCheck, trashSelected, transferFiles, copyPaths,
  }
}

<script setup>
import { ref, computed, onMounted } from 'vue'
import { NDropdown, useMessage } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api } from '../../lib/bridge'
import { isImg } from './fileHelpers'

const props = defineProps({
  checkedRows: { type: Array, default: () => [] },
  favSet: { type: Object, required: true },
})

const emit = defineEmits([
  'open-item', 'open-preview', 'preview-file', 'toggle-fav',
  'transfer', 'single-rename', 'open-tool', 'trash',
])

const { t } = useI18n()
const message = useMessage()

// 右键菜单（右键行在勾选集合内 = 作用于全部勾选，否则作用于该行）
const menuShow = ref(false)
const menuX = ref(0)
const menuY = ref(0)
const menuRow = ref(null)

// 系统 OCR 可用性（null = 未探测）。不阻塞列表渲染：探测结果回来后再刷新菜单项状态
const ocrSt = ref(null)
function loadOcrStatus() {
  api('ocr_status').then((s) => { ocrSt.value = s }).catch(() => {})
}

onMounted(() => {
  loadOcrStatus()
})

const menuOptions = computed(() => {
  const row = menuRow.value
  if (!row) return []
  const many = props.checkedRows.includes(row.path) && props.checkedRows.length > 1
  const n = `（${props.checkedRows.length}）`
  const tools = []
  if (isImg(row)) {
    const off = ocrSt.value && !ocrSt.value.available
    tools.push(off
      ? {
          label: t('files.menu.ocrOff'),
          key: 'ocr',
          disabled: true,
          title: `${ocrSt.value.reason}${ocrSt.value.hint ? '。' + ocrSt.value.hint : ''}`,
        }
      : { label: t('files.menu.ocr'), key: 'ocr' })
  }
  tools.push({ label: t('files.menu.hash'), key: 'hash' })
  return [
    ...(many ? [] : [
      { label: t('files.menu.open'), key: 'open' },
      { label: t('files.menu.preview'), key: 'preview' },
      { label: t('files.menu.location'), key: 'location' },
      { type: 'divider', key: 'd1' },
    ]),
    { label: props.favSet.has(row.path) ? t('files.menu.unstar') : t('files.menu.star'), key: 'fav' },
    { label: t('files.menu.copyPath') + (many ? n : ''), key: 'copypath' },
    { label: t('files.menu.move') + (many ? n : ''), key: 'move' },
    { label: t('files.menu.copy') + (many ? n : ''), key: 'copy' },
    { type: 'divider', key: 'd2' },
    ...(many ? [] : [
      { label: t('files.menu.rename'), key: 'rename' },
      { label: t('files.menu.tools'), key: 'tools', children: tools },
    ]),
    { label: t('files.menu.trash') + (many ? n : ''), key: 'trash' },
  ]
})

function open(e, row) {
  e.preventDefault()
  menuRow.value = row
  menuX.value = e.clientX
  menuY.value = e.clientY
  menuShow.value = true
}

function close() {
  menuShow.value = false
}

function menuPaths() {
  const row = menuRow.value
  if (row && props.checkedRows.includes(row.path) && props.checkedRows.length > 1) {
    return [...props.checkedRows]
  }
  return [row.path]
}

async function onMenuSelect(key) {
  menuShow.value = false
  const row = menuRow.value
  if (!row) return
  const paths = menuPaths()
  if (key === 'open') emit('open-item', row)
  else if (key === 'preview') isImg(row) ? emit('open-preview', row) : emit('preview-file', row)
  else if (key === 'location') api('open_location', row.path)
  else if (key === 'fav') emit('toggle-fav', row)
  else if (key === 'copypath') {
    try {
      await navigator.clipboard.writeText(paths.join('\n'))
      message.success(t('files.msg.pathCopied'))
    } catch (e) {
      message.error(t('files.msg.copyFailed'))
    }
  } else if (key === 'move') emit('transfer', 'move', paths)
  else if (key === 'copy') emit('transfer', 'copy', paths)
  else if (key === 'rename') emit('single-rename', row.path)
  else if (key === 'ocr' || key === 'hash') emit('open-tool', key, row.path)
  else if (key === 'trash') emit('trash', paths)
}

defineExpose({ open, close })
</script>

<template>
  <!-- 右键菜单 -->
  <n-dropdown
    trigger="manual"
    :show="menuShow"
    :x="menuX"
    :y="menuY"
    placement="bottom-start"
    :options="menuOptions"
    @select="onMenuSelect"
    @clickoutside="menuShow = false"
  />
</template>

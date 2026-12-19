<script setup>
import { computed, h } from 'vue'
import { NDataTable, NTag, NPopover, NSelect, NButton } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { catLabel } from '../../lib/i18n'
import { CATEGORY_HUES, isImg, fmtSize, fmtMtime } from './fileHelpers'

const props = defineProps({
  items: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  checkedRows: { type: Array, default: () => [] },
  favSet: { type: Object, required: true },
  tagOptions: { type: Array, default: () => [] },
  tagSel: { type: Object, required: true },
  canThumb: { type: Function, required: true },
  thumbUrl: { type: Function, required: true },
  createTag: { type: Function, required: true },
})

const emit = defineEmits([
  'update:checkedRows', 'open-item', 'open-preview', 'preview-file',
  'open-menu', 'toggle-fav', 'thumb-error',
  'init-row-tags', 'update-row-tags', 'save-tags',
])

const { t } = useI18n()

// 稳定 row-key 与行事件引用，避免父组件重渲染时产生多余闭包
const rowKey = (r) => r.path
const rowProps = (row) => ({
  onDblclick: () => emit('open-item', row),
  onContextmenu: (e) => emit('open-menu', e, row),
})

// 常规每页 120 行沿用外层 .fb-files-body 单一滚动区，防止嵌套双滚动条与表头重影；
// 仅在大页数据（> 200 行）时自动开启 virtual-scroll 兜底防止 DOM 过重。
const VIRTUAL_THRESHOLD = 200
const useVirtual = computed(() => props.items.length > VIRTUAL_THRESHOLD)

const columns = computed(() => [
  {
    title: ' ', key: 'thumb', width: 56,
    render: (r) => props.canThumb(r)
      ? h('div', {
          class: 'fb-row-thumb',
          style: 'cursor:zoom-in',
          title: r.name,
          onClick: (e) => { e.stopPropagation(); emit('open-preview', r) },
        }, h('img', {
          src: props.thumbUrl(r),
          loading: 'lazy',
          alt: '',
          onError: () => emit('thumb-error', r.path),
        }))
      : h('div', {
          class: 'fb-ext-badge',
          style: { '--h': String(CATEGORY_HUES[r.category] || 220) },
          title: '.' + (r.ext || ''),
        }, (r.ext || 'file').slice(0, 4).toUpperCase()),
  },
  {
    title: '', key: 'fav', width: 40,
    render: (r) => {
      const starred = props.favSet.has(r.path)
      return h('span', {
        style: 'cursor:pointer;font-size:15px;color:' + (starred ? '#f0a020' : 'rgba(127,127,127,.35)'),
        title: starred ? t('files.fav.unstar') : t('files.fav.star'),
        onClick: (e) => { e.stopPropagation(); emit('toggle-fav', r) },
        onDblclick: (e) => e.stopPropagation(),
      }, starred ? '★' : '☆')
    },
  },
  {
    title: t('files.col.name'), key: 'name', ellipsis: true,
    render: (r) => h('span', {
      style: 'cursor:pointer',
      onClick: (e) => {
        e.stopPropagation()
        isImg(r) ? emit('open-preview', r) : emit('preview-file', r)
      },
      title: r.name + ' · ' + t('files.col.nameHint'),
    }, r.name),
  },
  {
    title: t('files.col.category'), key: 'category', width: 90,
    render: (r) => h(NTag, { size: 'small', bordered: false }, { default: () => catLabel(r.category) }),
  },
  { title: t('files.col.size'), key: 'size', width: 100, render: (r) => fmtSize(r.size) },
  { title: t('files.col.mtime'), key: 'mtime', width: 160, render: (r) => fmtMtime(r.mtime) },
  {
    title: t('files.col.tags'), key: 'tags', width: 140,
    render: (r) => h(NPopover, {
      trigger: 'click',
      placement: 'left',
      onUpdateShow: (v) => { if (v) emit('init-row-tags', r) },
    }, {
      trigger: () => h('span', {
        style: 'cursor:pointer;font-size:12px;color:#5a9cf8;display:inline-block;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap',
        title: t('files.tag.editHint'),
      }, r.tags
        ? ('🏷 ' + r.tags.split('|').slice(0, 2).join('、') + (r.tags.split('|').length > 2 ? '…' : ''))
        : t('files.tag.add')),
      default: () => h('div', { style: 'width:230px' }, [
        h(NSelect, {
          multiple: true,
          tag: true,
          filterable: true,
          value: props.tagSel[r.path] || [],
          options: props.tagOptions,
          placeholder: t('files.tag.addHint'),
          onCreate: props.createTag,
          onUpdateValue: (v) => emit('update-row-tags', r.path, v),
        }),
        h(NButton, {
          size: 'small',
          type: 'primary',
          style: 'margin-top:10px;width:100%',
          onClick: () => emit('save-tags', r),
        }, { default: () => t('files.tag.save') }),
      ]),
    }),
  },
  {
    title: t('files.col.path'), key: 'path', ellipsis: true,
    render: (r) => h('span', { class: 'mono', title: r.path }, r.path),
  },
])

const batchColumns = computed(() => [{ type: 'selection' }, ...columns.value])
</script>

<template>
  <!-- 统一列表（默认 pageSize=120 去掉固定 max-height 防止嵌套双滚动条与表头重影；>200 行自动虚拟滚动） -->
  <n-data-table
    :columns="batchColumns"
    :data="items"
    :loading="loading"
    size="small"
    :row-key="rowKey"
    :row-props="rowProps"
    :virtual-scroll="useVirtual"
    :max-height="useVirtual ? 620 : undefined"
    :min-row-height="useVirtual ? 50 : undefined"
    :checked-row-keys="checkedRows"
    @update:checked-row-keys="(keys) => emit('update:checkedRows', keys)"
  />
</template>

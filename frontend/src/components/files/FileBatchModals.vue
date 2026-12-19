<script setup>
import { ref, computed, h } from 'vue'
import {
  NModal, NSpin, NSpace, NButton, NRadioGroup, NRadioButton,
  NInput, NInputNumber, NText, NDataTable, NAlert, useMessage,
} from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api } from '../../lib/bridge'
import { baseName, splitFileParts, fmtDateYmd, parentName } from './fileHelpers'

const props = defineProps({
  getCheckedRowObjs: { type: Function, required: true },
  checkedCount: { type: Number, default: 0 },
})

const emit = defineEmits(['renamed'])

const { t } = useI18n()
const message = useMessage()

// ---------- 键盘速查 ----------
const showKeys = ref(false)
function openKeys() {
  showKeys.value = true
}

// ---------- 工具结果弹窗（OCR / 哈希） ----------
const toolModal = ref(null) // {title, loading, text}

function openTool(kind, path) {
  toolModal.value = {
    title: kind === 'ocr' ? t('files.menu.ocr') : t('files.menu.hash'),
    loading: true,
    text: '',
  }
  const call = kind === 'ocr' ? api('ocr_extract', path) : api('file_hash', path, 'sha256')
  call.then((r) => {
    toolModal.value = {
      ...toolModal.value,
      loading: false,
      text: r.ok
        ? (kind === 'ocr' ? (r.text || t('files.msg.ocrEmpty')) : `${r.algo.toUpperCase()}: ${r.hash}`)
        : t('files.msg.failed', { e: r.error }),
    }
  }).catch((e) => {
    toolModal.value = {
      ...toolModal.value,
      loading: false,
      text: t('files.msg.failed', { e: String(e) }),
    }
  })
}

async function copyToolText() {
  try {
    await navigator.clipboard.writeText(toolModal.value.text)
    message.success(t('files.msg.copied'))
  } catch (e) {
    message.error(t('files.msg.copyFailed'))
  }
}

// ---------- 批量 / 单文件重命名 ----------
const renameModal = ref(false)
const renameMode = ref('seq')
const renamePrefix = ref(t('files.defaultPrefix'))
const renameTpl = ref('{date}_{name}_{seq:02}')
const renameStart = ref(1)
const renameFind = ref('')
const renameReplace = ref('')
const renameRows = ref([]) // [{src, new_name}]
const renameLoading = ref(false)

const renameRowKey = (r) => r.src
const renameColumns = computed(() => [
  {
    title: t('files.rename.colSrc'),
    key: 'src',
    ellipsis: true,
    render: (r) => h('span', { class: 'mono', title: r.src }, baseName(r.src)),
  },
  {
    title: t('files.rename.colNew'),
    key: 'new_name',
    render: (r) => h('input', {
      class: 'fb-rename-input',
      value: r.new_name,
      onInput: (e) => { r.new_name = e.target.value },
    }),
  },
])

function genRenameRows() {
  if (renameMode.value === 'single') return // 单文件：保持预填行，用户在输入框里改
  const sel = props.getCheckedRowObjs()
  if (renameMode.value === 'seq') {
    renameRows.value = sel.map((it, i) => {
      const { ext } = splitFileParts(it)
      return {
        src: it.path,
        new_name: renamePrefix.value + ((renameStart.value ?? 1) + i) + (ext ? '.' + ext : ''),
      }
    })
  } else if (renameMode.value === 'tpl') {
    const tpl = (renameTpl.value || '{name}_{seq:02}').trim() || '{name}_{seq:02}'
    renameRows.value = sel.map((it, i) => {
      const { stem, ext } = splitFileParts(it)
      const seqNum = (renameStart.value ?? 1) + i
      let out = tpl
        .replace(/\{date\}/gi, fmtDateYmd(it.photo_time || it.mtime))
        .replace(/\{parent\}/gi, parentName(it.path))
        .replace(/\{name\}/gi, stem)
        .replace(/\{seq:0?(\d+)\}/gi, (_, w) => String(seqNum).padStart(Math.min(8, Number(w) || 1), '0'))
        .replace(/\{seq\}/gi, String(seqNum))
      if (ext && !out.toLowerCase().endsWith('.' + ext.toLowerCase())) {
        out += '.' + ext
      }
      return { src: it.path, new_name: out }
    })
  } else if (renameMode.value === 'replace') {
    renameRows.value = sel.map((it) => {
      const full = it.name || baseName(it.path)
      return {
        src: it.path,
        new_name: renameFind.value ? full.replaceAll(renameFind.value, renameReplace.value) : full,
      }
    })
  }
}

function openRename() {
  renameMode.value = 'seq'
  genRenameRows()
  renameModal.value = true
}

// 单文件重命名（右键/F2）：传入路径字符串，预填原名
function startSingleRename(path) {
  renameMode.value = 'single'
  renameRows.value = [{ src: path, new_name: baseName(path) }]
  renameModal.value = true
}

async function aiSuggest() {
  if (!props.checkedCount) return
  renameLoading.value = true
  try {
    const r = await api('ai_rename', JSON.parse(JSON.stringify(props.getCheckedRowObjs())))
    if (r.suggestions.length) {
      renameRows.value = r.suggestions
      message.success(t('files.msg.aiNames', { n: r.suggestions.length }))
    } else {
      message.warning(t('files.msg.aiEmpty'))
    }
  } catch (e) {
    message.error(String(e))
  }
  renameLoading.value = false
}

const _ILLEGAL_NAME_RE = /[\\/:*?"<>|]/
const renameWarn = computed(() => {
  let illegal = 0
  let dup = 0
  const seen = new Set()
  for (const r of renameRows.value) {
    const nm = (r.new_name || '').trim()
    if (!nm) continue
    if (_ILLEGAL_NAME_RE.test(nm)) illegal++
    const dir = (r.src || '').replace(/[\\/][^\\/]*$/, '').toLowerCase()
    const key = dir + '/' + nm.toLowerCase()
    if (seen.has(key)) dup++
    else seen.add(key)
  }
  return { illegal, dup }
})

async function doRename() {
  if (renameWarn.value.illegal > 0) return
  const rows = renameRows.value
    .filter((r) => r.new_name && r.new_name.trim() && r.new_name.trim() !== baseName(r.src))
    .map((r) => ({ src: r.src, new_name: r.new_name.trim() }))
  if (!rows.length) return message.warning(t('files.msg.renameNone'))
  const r = await api('rename_files', JSON.parse(JSON.stringify(rows)))
  const ok = r.results.filter((x) => x.ok).length
  message.success(t('files.msg.renamed', { ok, all: r.results.length }))
  renameModal.value = false
  emit('renamed')
}

defineExpose({
  openRename,
  startSingleRename,
  openTool,
  openKeys,
  isRenameOpen: () => renameModal.value,
})
</script>

<template>
  <!-- 键盘速查 -->
  <n-modal v-model:show="showKeys" preset="card" :title="t('files.keys.title')" style="width:440px"
    :mask-closable="true" :close-on-esc="true">
    <div class="fb-keys">
      <div class="fb-key-row"><span class="mono">Ctrl+K</span><span>{{ t('files.keys.global') }}</span></div>
      <div class="fb-key-row"><span class="mono">Ctrl+F</span><span>{{ t('files.keys.focus') }}</span></div>
      <div class="fb-key-row"><span class="mono">Enter</span><span>{{ t('files.keys.openFirst') }}</span></div>
      <div class="fb-key-row"><span class="mono">Shift+Enter</span><span>{{ t('files.keys.content') }}</span></div>
      <div class="fb-key-row"><span class="mono">Ctrl+A</span><span>{{ t('files.keys.selectAll') }}</span></div>
      <div class="fb-key-row"><span class="mono">Space</span><span>{{ t('files.keys.preview') }}</span></div>
      <div class="fb-key-row"><span class="mono">Enter</span><span>{{ t('files.keys.open') }}</span></div>
      <div class="fb-key-row"><span class="mono">F2</span><span>{{ t('files.keys.rename') }}</span></div>
      <div class="fb-key-row"><span class="mono">Delete</span><span>{{ t('files.keys.trash') }}</span></div>
      <div class="fb-key-row"><span class="mono">Ctrl+C</span><span>{{ t('files.keys.copyPath') }}</span></div>
      <div class="fb-key-row"><span class="mono">← →</span><span>{{ t('files.keys.arrows') }}</span></div>
      <div class="fb-key-row"><span class="mono">Esc</span><span>{{ t('files.keys.esc') }}</span></div>
    </div>
  </n-modal>

  <!-- 工具结果弹窗（OCR 取字 / 哈希校验） -->
  <n-modal :show="!!toolModal" preset="card" :title="toolModal?.title" style="width:560px"
    :mask-closable="true" :close-on-esc="true"
    @update:show="(v) => { if (!v) toolModal = null }">
    <n-spin :show="!!toolModal?.loading">
      <pre class="mono" style="white-space:pre-wrap;word-break:break-all;min-height:80px;max-height:50vh;overflow:auto;margin:0">{{ toolModal?.text || t('common.processing') }}</pre>
    </n-spin>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" type="primary" :disabled="toolModal?.loading || !toolModal?.text" @click="copyToolText">
          {{ t('files.preview.copy') }}
        </n-button>
        <n-button size="small" @click="toolModal = null">{{ t('files.tool.close') }}</n-button>
      </n-space>
    </template>
  </n-modal>

  <!-- 批量 / 单文件重命名 -->
  <n-modal v-model:show="renameModal" preset="card" :title="t('files.rename.title')"
    style="width:720px" :mask-closable="true" :close-on-esc="true">
    <n-space vertical>
      <n-radio-group :value="renameMode" @update:value="(v) => { renameMode = v; genRenameRows() }">
        <n-radio-button value="seq">{{ t('files.rename.seq') }}</n-radio-button>
        <n-radio-button value="tpl">{{ t('files.rename.tpl') }}</n-radio-button>
        <n-radio-button value="replace">{{ t('files.rename.replace') }}</n-radio-button>
        <n-radio-button value="ai">{{ t('files.rename.ai') }}</n-radio-button>
        <n-radio-button v-if="renameMode === 'single'" value="single">{{ t('files.rename.single') }}</n-radio-button>
      </n-radio-group>

      <n-space v-if="renameMode === 'seq'" align="center">
        <n-input v-model:value="renamePrefix" :placeholder="t('files.ph.renamePrefix')" style="width:200px" />
        <n-input-number v-model:value="renameStart" :min="0" :max="99999" style="width:110px" />
        <n-button size="small" @click="genRenameRows">{{ t('files.rename.gen') }}</n-button>
      </n-space>

      <div v-else-if="renameMode === 'tpl'">
        <n-space align="center">
          <n-input v-model:value="renameTpl" :placeholder="t('files.rename.tplPh')" style="width:290px" class="mono"
            @keyup.enter="genRenameRows" />
          <n-input-number v-model:value="renameStart" :min="0" :max="99999" style="width:105px" />
          <n-button size="small" @click="genRenameRows">{{ t('files.rename.gen') }}</n-button>
        </n-space>
        <n-text depth="3" style="font-size:11.5px;display:block;margin-top:4px">{{ t('files.rename.tplHint') }}</n-text>
      </div>

      <n-space v-else-if="renameMode === 'replace'" align="center">
        <n-input v-model:value="renameFind" :placeholder="t('files.ph.find')" style="width:200px" />
        <n-input v-model:value="renameReplace" :placeholder="t('files.ph.replace')" style="width:200px" />
        <n-button size="small" @click="genRenameRows">{{ t('files.rename.gen') }}</n-button>
      </n-space>

      <n-space v-else-if="renameMode === 'ai'" align="center">
        <n-text depth="3">{{ t('files.rename.aiHint') }}</n-text>
        <n-button size="small" type="primary" ghost :loading="renameLoading" @click="aiSuggest">
          {{ t('files.rename.aiRun') }}
        </n-button>
      </n-space>
      <n-text v-else-if="renameMode === 'single'" depth="3" style="font-size:12px">
        {{ t('files.rename.tip') }}
      </n-text>

      <n-data-table v-if="renameRows.length" :columns="renameColumns" :data="renameRows"
        :max-height="380" size="small" :row-key="renameRowKey" />

      <n-alert v-if="renameWarn.illegal > 0" type="error" :bordered="false" style="font-size:12px">
        {{ t('files.rename.warnIllegal', { n: renameWarn.illegal }) }}
      </n-alert>
      <n-alert v-else-if="renameWarn.dup > 0" type="warning" :bordered="false" style="font-size:12px">
        {{ t('files.rename.warnDup', { n: renameWarn.dup }) }}
      </n-alert>

      <n-space justify="end">
        <n-button @click="renameModal = false">{{ t('files.rename.cancel') }}</n-button>
        <n-button type="primary" :disabled="!renameRows.length || renameWarn.illegal > 0" @click="doRename">
          {{ t('files.rename.run', { n: renameRows.length }) }}
        </n-button>
      </n-space>
    </n-space>
  </n-modal>
</template>

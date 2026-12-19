<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { NSpace, NButton, NInput, NSpin, NTree, NEmpty } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { api, on } from '../../lib/bridge'

const props = defineProps({
  expanded: { type: Boolean, default: true },
  currentDir: { type: String, default: null },
})

const emit = defineEmits(['pick-dir', 'toggle'])
const { t } = useI18n()

// 每层最多渲染 60 个：C:// 下常有几百个子目录，全渲染既卡又要拖很久。
// 超出的用搜索框定位；更深层级通过 onLoadDirNode 按需懒加载。
const TREE_PAGE = 60

const dirTreeData = ref([])
const dirTreeLoading = ref(false)
const dirTreePending = ref(false)  // 首次冷启动等待内存索引就绪的轻量标记
const dirTreePattern = ref('')     // 目录树搜索（filterable）
// 默认全部盘符收起（盘符/文件夹多时不刷屏），按需点击展开；输入目录搜索时自动展开命中盘根
const expandedDirKeys = ref([])

function treeDataFor(tree, pat = '') {
  const p = (pat || '').trim().toLowerCase()
  const walk = (list) => {
    const out = []
    for (const n of (list || []).slice(0, TREE_PAGE)) {
      const hasLoadedKids = Array.isArray(n.children) && n.children.length > 0
      const kids = hasLoadedKids ? walk(n.children) : []
      // 保留：自身命中，或子节点有命中（命中子节点时连同祖先链一起显示）
      if (!p || n.name.toLowerCase().includes(p) || kids.length) {
        const nodeObj = {
          label: `${n.name}（${n.files}）`,
          key: n.path,
          isLeaf: !n.has_children && !hasLoadedKids,
        }
        if (hasLoadedKids) nodeObj.children = kids
        out.push(nodeObj)
      }
    }
    return out
  }
  return walk(tree)
}

const dirTreeShown = computed(() => treeDataFor(dirTreeData.value, dirTreePattern.value))

const effectiveExpandedDirs = computed(() => {
  if (dirTreePattern.value.trim()) {
    return dirTreeShown.value.map((n) => n.key)
  }
  return expandedDirKeys.value
})

async function loadDirTree() {
  if (dirTreeLoading.value) return
  dirTreeLoading.value = true
  try {
    const r = await api('dir_tree')
    dirTreePending.value = !!(r && r.pending)
    if (r && Array.isArray(r.tree) && r.tree.length) {
      dirTreeData.value = r.tree
    } else if (!dirTreeData.value.length) {
      dirTreeData.value = (r && r.tree) || []
    }
  } catch (e) { /* 忽略 */ }
  finally {
    dirTreeLoading.value = false
  }
}

// 懒加载第 4 层及更深目录的子节点（<1ms 内存查表，避免首屏塞入十几万节点）
async function onLoadDirNode(node) {
  try {
    const r = await api('dir_tree_children', node.key)
    const list = (r && Array.isArray(r.children)) ? r.children : []
    node.children = list.map((n) => ({
      label: `${n.name}（${n.files}）`,
      key: n.path,
      isLeaf: !n.has_children,
    }))
    // 同步写回 dirTreeData 避免 computed 重算丢失已展开的深层节点
    const attach = (arr) => {
      for (const item of arr || []) {
        if (item.path === node.key) {
          item.children = list
          if (!list.length) item.has_children = false
          return true
        }
        if (item.children && item.children.length && attach(item.children)) return true
      }
      return false
    }
    attach(dirTreeData.value)
  } catch (e) {
    node.children = []
  }
}

// 每次展开都调：后端有 120s 缓存 + 过期后台重算，命中时几乎瞬时，
// 又能拿到重扫之后的新结构（只在为空时取会导致重扫后树一直不刷新）。
watch(() => props.expanded, (v) => {
  if (v) loadDirTree()
})

function ensureLoaded() {
  if (props.expanded && !dirTreeData.value.length) loadDirTree()
}

let offDirTreeReady = null
onMounted(() => {
  offDirTreeReady = on('dir_tree_ready', (r) => {
    dirTreePending.value = false
    dirTreeLoading.value = false
    if (r && Array.isArray(r.tree) && r.tree.length) {
      dirTreeData.value = r.tree
    }
  })
  loadDirTree()
})

onUnmounted(() => {
  if (offDirTreeReady) {
    offDirTreeReady()
    offDirTreeReady = null
  }
})

defineExpose({ loadDirTree, ensureLoaded })
</script>

<template>
  <!-- 左侧独立目录树侧栏（默认展开，工具栏可一键收起；组件常驻以保留已加载节点与事件监听） -->
  <aside v-if="expanded" class="fb-files-sidebar">
    <div class="fb-files-sidebar-hd">
      <span class="fb-files-sidebar-title">{{ t('files.stat.tree') }}</span>
      <n-space :size="4" align="center">
        <n-button size="tiny" quaternary :loading="dirTreeLoading || dirTreePending"
          :title="dirTreePending ? '正在后台加载索引，完成后自动刷新' : '刷新目录树'"
          @click="loadDirTree">↻</n-button>
        <n-button v-if="expandedDirKeys.length" size="tiny" quaternary
          title="全部收起" @click="expandedDirKeys = []">⊟</n-button>
        <n-button v-if="currentDir" size="tiny" quaternary @click="emit('pick-dir', null)">
          {{ t('files.stat.clearDir') }}
        </n-button>
        <n-button size="tiny" quaternary :title="t('files.stat.treeExpand')"
          @click="emit('toggle')">×</n-button>
      </n-space>
    </div>
    <n-input v-model:value="dirTreePattern" size="tiny" clearable
      :placeholder="t('files.stat.treeFilter')" style="margin-bottom:8px;flex-shrink:0" />
    <div class="fb-files-sidebar-body">
      <n-spin :show="dirTreeLoading && !dirTreeShown.length">
        <n-tree v-if="dirTreeShown.length" :data="dirTreeShown" block-line
          selectable
          :on-load="onLoadDirNode"
          :expanded-keys="effectiveExpandedDirs"
          @update:expanded-keys="(k) => (expandedDirKeys = k)"
          :selected-keys="currentDir ? [currentDir] : []"
          @update:selected-keys="(k) => k.length && emit('pick-dir', k[0])" />
        <div v-else-if="!dirTreeLoading" style="text-align:center;padding:28px 0">
          <n-empty size="small" :description="t('files.stat.tree')" />
          <n-button size="tiny" style="margin-top:8px" @click="loadDirTree">
            ↻ {{ t('files.stat.tree') }}
          </n-button>
        </div>
        <div v-else style="height:140px"></div>
      </n-spin>
    </div>
  </aside>
</template>

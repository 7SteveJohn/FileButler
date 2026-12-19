<script setup>
import { ref, computed, onActivated } from 'vue'
import { NButton, NSpace, NText, NTag, NModal, useMessage } from 'naive-ui'
import { api } from '../lib/bridge'
import { useI18n } from 'vue-i18n'
import { isImgExt } from '../components/organizer/format'
import PlanTab from '../components/organizer/PlanTab.vue'
import DedupeTab from '../components/organizer/DedupeTab.vue'
import SimImgTab from '../components/organizer/SimImgTab.vue'
import CleanupToolsTab from '../components/organizer/CleanupToolsTab.vue'
import HistoryTab from '../components/organizer/HistoryTab.vue'

const message = useMessage()
const { t } = useI18n()

const planTabRef = ref(null)
const dedupeTabRef = ref(null)
const simTabRef = ref(null)
const historyTabRef = ref(null)

const section = ref('organize') // 'organize' | 'slim' | 'tidy' | 'safety'
const subTab = ref({
  slim: 'dedupe',      // 'dedupe' | 'similar' | 'bigfiles'
  tidy: 'conflicts',   // 'conflicts' | 'emptydirs'
  safety: 'history',   // 'history' | 'quarantine'
})
const orgStep = ref(1)
const scanInfo = ref(null)
const counts = ref({ quarantine: 0, history: 0 })

const tab = computed(() => {
  if (section.value === 'organize') return 'organize'
  return subTab.value[section.value] || 'organize'
})

const sections = computed(() => [
  {
    key: 'organize',
    title: t('org.secOrganize'),
    sub: t('org.secOrganizeSub'),
    desc: t('org.secOrganizeDesc'),
    tabs: [],
  },
  {
    key: 'slim',
    title: t('org.secSlim'),
    sub: t('org.secSlimSub'),
    desc: t('org.secSlimDesc'),
    tabs: [
      { key: 'dedupe', label: t('org.tabDedupe') },
      { key: 'similar', label: t('org.tabSimilar') },
      { key: 'bigfiles', label: t('org.tabBig') },
    ],
  },
  {
    key: 'tidy',
    title: t('org.secTidy'),
    sub: t('org.secTidySub'),
    desc: t('org.secTidyDesc'),
    tabs: [
      { key: 'conflicts', label: t('org.tabConflicts') },
      { key: 'emptydirs', label: t('org.tabEmpty') },
    ],
  },
  {
    key: 'safety',
    title: t('org.secSafety'),
    sub: t('org.secSafetySub'),
    desc: t('org.secSafetyDesc'),
    badge: (counts.value.quarantine || 0) + (counts.value.history || 0),
    tabs: [
      { key: 'history', label: t('org.tabHistory'), badge: counts.value.history },
      { key: 'quarantine', label: t('org.tabQuarantine'), badge: counts.value.quarantine },
    ],
  },
])

const activeSection = computed(() => sections.value.find((s) => s.key === section.value) || sections.value[0])

function selectSubTab(key) {
  if (section.value !== 'organize') {
    subTab.value = { ...subTab.value, [section.value]: key }
  }
}

const isCleanupMode = computed(() => tab.value === 'bigfiles' || tab.value === 'conflicts' || tab.value === 'emptydirs')
const isHistoryMode = computed(() => tab.value === 'quarantine' || tab.value === 'history')

// ---------- 共享保留规则 / 缩略图 / 高清预览 / 组内对比 ----------
const keepRule = ref('newest')
const keepRuleOptions = computed(() => [
  { label: t('org.keepNewest'), value: 'newest' },
  { label: t('org.keepOldest'), value: 'oldest' },
  { label: t('org.keepShortest'), value: 'shortest' },
])

const thumbBase = ref('')
const simThumbBase = ref('')
const brokenCmpThumbs = ref(new Set())
const isImgPath = (p) => isImgExt(p) && !brokenCmpThumbs.value.has(p)

function markCmpThumbBroken(p) {
  if (!p || brokenCmpThumbs.value.has(p)) return
  const next = new Set(brokenCmpThumbs.value)
  next.add(p)
  brokenCmpThumbs.value = next
}

function thumbUrl(p) {
  const b = thumbBase.value || simThumbBase.value
  if (!b) return ''
  const ext = (p.split('.').pop() || '').toLowerCase()
  return isImgPath(p) ? `${b}/thumb?p=${encodeURIComponent(p)}` : `${b}/icon?ext=${encodeURIComponent(ext)}`
}

const imgPreview = ref(null)
function openImgPreview(p) {
  const base = thumbBase.value || simThumbBase.value
  if (!base || !p) { api('open_path', p); return }
  imgPreview.value = { path: p, url: `${base}/preview?p=${encodeURIComponent(p)}` }
}

const compare = ref(null)
const comparing = ref(false)
async function openCompare(row, from) {
  if (!thumbBase.value) {
    try { thumbBase.value = (await api('get_status')).thumb_base || '' } catch (e) { /* 忽略 */ }
  }
  compare.value = { hash: row.hash, paths: [...row.paths], keep: row.paths[0], from }
}

async function cleanupCompare() {
  const c = compare.value
  if (!c || !c.keep) return
  comparing.value = true
  try {
    const r = await api('dedupe_cleanup', [{ hash: c.hash, paths: c.paths }], keepRule.value, false, [c.keep])
    message.success(t('org.msgMovedClean', { moved: r.moved, kept: r.kept, id: r.batch_id }))
    if (c.from === 'sim') simTabRef.value?.removeGroup?.(c.hash)
    else dedupeTabRef.value?.removeGroup?.(c.hash)
    compare.value = null
    historyTabRef.value?.refreshAll?.()
  } catch (e) { message.error(String(e)) }
  comparing.value = false
}

function onCleanedAndRescan() {
  historyTabRef.value?.refreshAll?.()
  planTabRef.value?.scan?.()
}

function onExecuted() {
  historyTabRef.value?.refreshAll?.()
}

function openPath(p) {
  if (p) api('open_path', p)
}

onActivated(() => {
  historyTabRef.value?.refreshAll?.()
  planTabRef.value?.loadTemplates?.()
})
</script>

<template>
  <div class="fb-page fb-org-page">
    <div class="fb-org-shell">
      <aside class="fb-org-nav">
        <button v-for="sec in sections" :key="sec.key" type="button"
          class="fb-org-sec-item" :class="{ active: section === sec.key }"
          @click="section = sec.key">
          <div class="fb-org-sec-row">
            <span class="fb-org-sec-title">{{ sec.title }}</span>
            <span v-if="sec.badge" class="fb-org-nav-badge mono">{{ sec.badge }}</span>
          </div>
          <div class="fb-org-sec-sub">{{ sec.sub }}</div>
        </button>
      </aside>

      <section class="fb-org-main">
        <div class="fb-org-hd">
          <div class="fb-org-hd-left">
            <span class="fb-org-hd-title">{{ activeSection.title }}</span>
            <span class="fb-org-hd-desc">{{ activeSection.desc }}</span>
          </div>
          <div v-if="section === 'organize'" class="fb-org-steps">
            <span class="fb-org-step" :class="{ active: orgStep >= 1 }">1. {{ t('org.stepScan') }}</span>
            <span class="fb-org-step-sep">→</span>
            <span class="fb-org-step" :class="{ active: orgStep >= 2 }">2. {{ t('org.stepPlan') }}</span>
            <span class="fb-org-step-sep">→</span>
            <span class="fb-org-step" :class="{ active: orgStep >= 3 }">3. {{ t('org.stepRun') }}</span>
          </div>
          <div v-else-if="activeSection.tabs.length" class="fb-org-seg">
            <button v-for="st in activeSection.tabs" :key="st.key" type="button"
              class="fb-org-seg-btn" :class="{ active: tab === st.key }"
              @click="selectSubTab(st.key)">
              <span>{{ st.label }}</span>
              <span v-if="st.badge" class="fb-org-seg-badge mono">{{ st.badge }}</span>
            </button>
          </div>
        </div>

        <div class="fb-org-body">
          <PlanTab v-show="tab === 'organize'" ref="planTabRef"
            @scan-change="(v) => (scanInfo = v)"
            @step-change="(v) => (orgStep = v)"
            @executed="onExecuted" />
          <DedupeTab v-show="tab === 'dedupe'" ref="dedupeTabRef"
            :scan-info="scanInfo" :keep-rule="keepRule" :keep-rule-options="keepRuleOptions"
            :thumb-base="thumbBase" :broken-thumbs="brokenCmpThumbs"
            @update:keep-rule="(v) => (keepRule = v)"
            @update:thumb-base="(v) => (thumbBase = v)"
            @mark-broken="markCmpThumbBroken"
            @open-preview="openImgPreview"
            @open-compare="openCompare"
            @cleaned="onCleanedAndRescan" />
          <SimImgTab v-show="tab === 'similar'" ref="simTabRef"
            :scan-info="scanInfo" :keep-rule="keepRule" :keep-rule-options="keepRuleOptions"
            :sim-thumb-base="simThumbBase"
            @update:keep-rule="(v) => (keepRule = v)"
            @update:sim-thumb-base="(v) => (simThumbBase = v)"
            @open-preview="openImgPreview"
            @open-compare="openCompare"
            @cleaned="onCleanedAndRescan" />
          <CleanupToolsTab v-show="isCleanupMode" :mode="tab" />
          <HistoryTab v-show="isHistoryMode" ref="historyTabRef" :mode="tab"
            @counts-change="(v) => (counts = v)" />
        </div>
      </section>
    </div>

    <!-- 组内对比预览 -->
    <n-modal :show="!!compare" preset="card" :title="t('org.cmpTitle')" style="width:880px"
      :mask-closable="true" :close-on-esc="true"
      @update:show="(v) => { if (!v) compare = null }">
      <n-space vertical size="medium">
        <n-text depth="3" style="font-size:12px">{{ t('org.cmpHint') }}</n-text>
        <div class="org-cmp-grid">
          <div v-for="p in (compare?.paths || [])" :key="p" class="org-cmp-card"
            :class="{ 'is-keep': compare?.keep === p }" @click="compare.keep = p">
            <img v-if="isImgPath(p) && (thumbBase || simThumbBase)" :src="thumbUrl(p)" alt="" class="org-cmp-img"
              style="cursor:zoom-in" :title="t('org.previewImg')"
              @click.stop="openImgPreview(p)" @error="markCmpThumbBroken(p)" />
            <div v-else class="org-cmp-noimg">{{ (p.split('.').pop() || '').toUpperCase() }}</div>
            <div class="org-cmp-name" :title="p">{{ p.split(/[\\/]/).pop() }}</div>
            <div class="org-cmp-meta mono" :title="p">{{ p }}</div>
            <n-space size="small" align="center" style="margin-top:6px">
              <n-tag v-if="compare?.keep === p" size="tiny" type="success">{{ t('org.cmpKeep') }}</n-tag>
              <n-button v-else size="tiny" quaternary @click.stop="compare.keep = p">{{ t('org.cmpKeep') }}</n-button>
              <n-button v-if="isImgPath(p)" size="tiny" secondary @click.stop="openImgPreview(p)">{{ t('org.previewImg') }}</n-button>
              <n-button size="tiny" quaternary @click.stop="openPath(p)">{{ t('org.open') }}</n-button>
            </n-space>
          </div>
        </div>
      </n-space>
      <template #footer>
        <n-space justify="end">
          <n-button @click="compare = null">{{ t('org.cancel') }}</n-button>
          <n-button type="warning" :loading="comparing" :disabled="!compare?.keep" @click="cleanupCompare">
            {{ t('org.cmpClean', { n: (compare?.paths.length || 1) - 1 }) }}
          </n-button>
        </n-space>
      </template>
    </n-modal>

    <!-- 高清大图预览 -->
    <n-modal :show="!!imgPreview" preset="card" :title="imgPreview ? imgPreview.path.split(/[\\/]/).pop() : ''"
      style="width:min(900px,92vw)" :mask-closable="true" :close-on-esc="true"
      @update:show="(v) => { if (!v) imgPreview = null }">
      <div v-if="imgPreview" style="display:flex;flex-direction:column;gap:10px;align-items:center">
        <img :src="imgPreview.url" alt=""
          style="max-width:100%;max-height:70vh;object-fit:contain;border-radius:8px;background:rgba(0,0,0,.06)" />
        <div class="mono" style="font-size:12px;opacity:.75;word-break:break-all;text-align:center">{{ imgPreview.path }}</div>
        <n-space>
          <n-button size="small" type="primary" ghost @click="openPath(imgPreview.path)">{{ t('org.open') }}</n-button>
          <n-button size="small" @click="imgPreview = null">{{ t('org.cancel') }}</n-button>
        </n-space>
      </div>
    </n-modal>
  </div>
</template>

<style scoped>
.org-cmp-grid { display: flex; flex-wrap: wrap; gap: 12px; }
.org-cmp-card {
  width: 196px; padding: 8px; border-radius: 8px; cursor: pointer;
  border: 2px solid transparent; background: rgba(127, 127, 127, .08);
}
.org-cmp-card.is-keep { border-color: #18a058; background: rgba(24, 160, 88, .12); }
.org-cmp-img { width: 100%; height: 132px; object-fit: cover; border-radius: 6px; display: block; }
.org-cmp-noimg {
  width: 100%; height: 132px; display: flex; align-items: center; justify-content: center;
  font-size: 17px; letter-spacing: 1px; opacity: .55; border-radius: 6px;
  background: rgba(127, 127, 127, .12);
}
.org-cmp-name { font-size: 12px; margin-top: 6px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.org-cmp-meta { font-size: 11px; opacity: .6; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>

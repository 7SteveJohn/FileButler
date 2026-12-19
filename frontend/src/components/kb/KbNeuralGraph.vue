<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { NButton, NEmpty } from 'naive-ui'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  nodes: { type: Array, default: () => [] },
  edges: { type: Array, default: () => [] },
  mode: { type: String, default: 'doc' },
  searchQuery: { type: String, default: '' },
  selectedId: { type: String, default: '' },
  emptyText: { type: String, default: '' },
  emptyCta: { type: String, default: '' },
  labelFormatter: { type: Function, default: null },
  allowLinking: { type: Boolean, default: false },
})

const emit = defineEmits(['select-node', 'open-doc', 'add-first', 'create-link'])
const { t, locale } = useI18n()

const wrapRef = ref(null)
const canvasRef = ref(null)

// 视图变换（世界坐标 → 画布坐标）
const cam = { x: 0, y: 0, scale: 1 }
let targetCam = null

// 内部力导向图数据
let simNodes = []
let simEdges = []
let nodeById = new Map()
let adjMap = new Map()

// 交互与连线模式状态
const hoveredNode = ref(null)
const tooltipPos = ref({ x: 0, y: 0 })
const linkMode = ref(false)
const linkSourceNode = ref(null)
let pointerWorld = { x: 0, y: 0 }
let draggingNode = null
let panning = false
let pointerDown = false
let downPos = { x: 0, y: 0 }
let lastPos = { x: 0, y: 0 }
let movedDist = 0
let settleFrames = 0

// 主题状态（自动跟随 .fb-dark 与 CSS 变量）
let isDark = false
let accentColor = '#0e9f6e'
let themeObserver = null
let resizeObserver = null
let rafId = 0
let viewW = 640
let viewH = 440

const hasNodes = computed(() => (props.nodes || []).length > 0)

function nodeRole(n) {
  if (!n) return 'fact'
  if (n.type === 'hub' || n.kind === 'hub') return 'hub'
  if (n.type === 'doc' || n.kind === 'doc') return 'doc'
  return 'fact'
}

function formatNodeLabel(n) {
  if (props.labelFormatter) {
    const custom = props.labelFormatter(n)
    if (custom) return custom
  }
  return n.label || n.text || n.id || ''
}

function truncateLabel(str, maxLen) {
  const s = String(str || '').trim()
  if (s.length <= maxLen) return s
  return s.slice(0, maxLen - 1) + '…'
}

function syncTheme() {
  const root = document.querySelector('.fb-root')
  isDark = !!root?.classList.contains('fb-dark')
  const cs = getComputedStyle(document.documentElement)
  accentColor = (cs.getPropertyValue('--fb-accent') || '').trim() || (isDark ? '#34d399' : '#0e9f6e')
}

function edgeSpringParams(kind) {
  if (kind === 'contains' || kind === 'spoke') return { ideal: 102, k: 0.056 }
  if (kind === 'manual') return { ideal: 128, k: 0.048 }
  if (kind === 'wikilink') return { ideal: 136, k: 0.038 }
  if (kind === 'source') return { ideal: 118, k: 0.036 }
  if (kind === 'semantic') return { ideal: 148, k: 0.026 }
  if (kind === 'cooccur') return { ideal: 162, k: 0.02 }
  if (kind === 'supersede') return { ideal: 112, k: 0.034 }
  return { ideal: 150, k: 0.02 }
}

function stepPhysics(cool, pinnedNode = null, maxDisp = 18) {
  const N = simNodes.length
  if (N === 0) return

  // 1. 全局库仑长程斥力 + 近距软碰撞分离（让网络像星系一样自然呼吸舒展）
  const longRangeK = N > 120 ? 1150 : 1550
  for (let i = 0; i < N; i++) {
    const a = simNodes[i]
    for (let j = i + 1; j < N; j++) {
      const b = simNodes[j]
      let dx = b.x - a.x
      let dy = b.y - a.y
      let d2 = dx * dx + dy * dy
      if (d2 < 1) {
        dx = ((i * 7 + j * 13) % 11 - 5) * 0.4 + 0.2
        dy = ((i * 11 + j * 5) % 11 - 5) * 0.4 - 0.2
        d2 = dx * dx + dy * dy
      }
      const d = Math.sqrt(d2)
      // 超过 200 节点时截断超远距离斥力计算，保证交互丝滑不掉帧
      if (N > 200 && d > 520) continue
      const bothHub = a.role === 'hub' && b.role === 'hub'
      const sameCluster = a.parentHubId && a.parentHubId === b.parentHubId
      const minGap = bothHub
        ? 175
        : (a.role === 'hub' || b.role === 'hub')
          ? 92
          : sameCluster
            ? 52
            : 72

      // 长程斥力（防止不同连通簇互相撞成一团）
      const hubBoost = bothHub ? 3.2 : (a.role === 'hub' || b.role === 'hub') ? 1.65 : 1.0
      let force = ((longRangeK * hubBoost) / (d2 + 480)) * cool
      // 近距硬保护（确保节点与标签都有舒展空间）
      if (d < minGap) {
        force += (minGap - d) * 0.28 * cool
      }
      const fx = (dx / d) * force
      const fy = (dy / d) * force
      const wa = a === pinnedNode ? 0 : a.role === 'hub' ? 0.58 : 1.0
      const wb = b === pinnedNode ? 0 : b.role === 'hub' ? 0.58 : 1.0
      if (wa) { a.vx -= fx * wa; a.vy -= fy * wa }
      if (wb) { b.vx += fx * wb; b.vy += fy * wb }
    }
  }

  // 2. 弹簧引力（跨主题/手动/语义/双链边把相连节点与集群自然拉近）
  for (let i = 0; i < simEdges.length; i++) {
    const e = simEdges[i]
    const a = e.source
    const b = e.target
    const dx = b.x - a.x
    const dy = b.y - a.y
    const d = Math.sqrt(dx * dx + dy * dy) || 1
    const { ideal, k } = edgeSpringParams(e.kind)
    const f = (d - ideal) * k * cool
    const fx = (dx / d) * f
    const fy = (dy / d) * f
    const wa = a === pinnedNode ? 0 : a.role === 'hub' ? 0.45 : 1.0
    const wb = b === pinnedNode ? 0 : b.role === 'hub' ? 0.45 : 1.0
    if (wa) { a.vx += fx * wa; a.vy += fy * wa }
    if (wb) { b.vx -= fx * wb; b.vy -= fy * wb }
  }

  // 3. 温和全局向心力（孤立节点用更轻的向心力，保留在主网络外围环带不乱穿插）
  const basePull = pinnedNode ? 0.0009 : 0.0032
  const damping = pinnedNode ? 0.72 : 0.65
  for (let i = 0; i < N; i++) {
    const n = simNodes[i]
    if (n === pinnedNode) {
      n.vx = 0
      n.vy = 0
      continue
    }
    const pull = n.deg === 0 ? basePull * 0.55 : basePull
    n.vx -= n.x * pull * cool
    n.vy -= n.y * pull * cool
    n.x += Math.max(-maxDisp, Math.min(maxDisp, n.vx))
    n.y += Math.max(-maxDisp, Math.min(maxDisp, n.vy))
    n.vx *= damping
    n.vy *= damping
  }
}

function buildSimulation(forceFresh = false) {
  const rawNodes = props.nodes || []
  const rawEdges = props.edges || []

  const prevPos = new Map()
  if (!forceFresh) {
    for (const n of simNodes) {
      prevPos.set(n.id, { x: n.x, y: n.y })
    }
  }

  nodeById = new Map()
  adjMap = new Map()

  const hubs = []
  const nonHubs = []
  let reusedCount = 0

  for (const raw of rawNodes) {
    const role = nodeRole(raw)
    const pinned = !!raw.pinned
    const isCore = role === 'fact' && (raw.tier === 'core' || raw.kind === 'hard')
    const baseR =
      role === 'hub'
        ? 8.8
        : role === 'doc'
          ? 6.6
          : pinned
            ? 5.8
            : isCore
              ? 5.2
              : 4.5

    const old = prevPos.get(raw.id)
    if (old) reusedCount++
    const sn = {
      id: raw.id,
      raw,
      role,
      pinned,
      isCore,
      dimmedState: raw.state && raw.state !== 'active',
      label: formatNodeLabel(raw),
      baseR,
      r: baseR,
      deg: 0,
      x: old ? old.x : 0,
      y: old ? old.y : 0,
      hasPrevPos: !!old,
      vx: 0,
      vy: 0,
      parentHubId: '',
    }
    nodeById.set(sn.id, sn)
    adjMap.set(sn.id, new Set())
    if (role === 'hub') hubs.push(sn)
    else nonHubs.push(sn)
  }

  // 构建边与邻接表
  simEdges = []
  for (const e of rawEdges) {
    const sid = e.source || e.a
    const tid = e.target || e.b
    const a = nodeById.get(sid)
    const b = nodeById.get(tid)
    if (!a || !b || sid === tid) continue
    const ek = e.kind || e.rel || 'semantic'
    simEdges.push({
      source: a,
      target: b,
      kind: ek,
      label: e.label || '',
      strength: typeof e.strength === 'number' ? e.strength : 0.5,
    })
    adjMap.get(sid).add(tid)
    adjMap.get(tid).add(sid)

    if (ek === 'contains' || ek === 'spoke') {
      if (a.role === 'hub' && b.role !== 'hub' && !b.parentHubId) {
        b.parentHubId = a.id
      } else if (b.role === 'hub' && a.role !== 'hub' && !a.parentHubId) {
        a.parentHubId = b.id
      }
    }
  }

  // 按连接度对数微调节点半径（Obsidian 式主干/末梢视觉层次）
  for (const n of [...hubs, ...nonHubs]) {
    n.deg = adjMap.get(n.id)?.size || 0
    const degBonus = Math.min(4.8, Math.log2(1 + n.deg) * 1.45)
    n.r = n.baseR + degBonus
  }

  const incremental = !forceFresh && prevPos.size > 0 && rawNodes.length > 0 && (reusedCount / rawNodes.length) >= 0.5

  // 连通分量分解：主连通网络居中黄金螺旋展开，孤立节点柔和排布在外围轨道
  const allList = [...hubs, ...nonHubs]
  const visited = new Set()
  const components = []
  const isolated = []
  for (const n of allList) {
    if (visited.has(n.id)) continue
    const neighbors = adjMap.get(n.id)
    if (!neighbors || neighbors.size === 0) {
      visited.add(n.id)
      isolated.push(n)
      continue
    }
    const comp = []
    const queue = [n]
    visited.add(n.id)
    while (queue.length) {
      const cur = queue.shift()
      comp.push(cur)
      for (const nid of adjMap.get(cur.id) || []) {
        if (!visited.has(nid)) {
          visited.add(nid)
          const nb = nodeById.get(nid)
          if (nb) queue.push(nb)
        }
      }
    }
    components.push(comp)
  }
  components.sort((a, b) => b.length - a.length)

  const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5))
  let maxClusterExtent = 160

  components.forEach((comp, cIdx) => {
    // 主连通分量居中，其余次级连通簇沿外围黄金螺旋排开
    let cx = 0
    let cy = 0
    if (cIdx > 0) {
      const orbitR = maxClusterExtent + 135 + Math.sqrt(cIdx) * 95
      const ca = cIdx * GOLDEN_ANGLE - Math.PI / 2
      cx = Math.cos(ca) * orbitR
      cy = Math.sin(ca) * orbitR
    }
    // 分量内部按度数降序从中心向黄金螺旋展开，枢纽自然居中
    comp.sort((a, b) => (b.role === 'hub' ? 1 : 0) - (a.role === 'hub' ? 1 : 0) || b.deg - a.deg)
    comp.forEach((n, idx) => {
      if (incremental && n.hasPrevPos) return
      const rad = idx === 0 ? 0 : 48 * Math.sqrt(idx)
      const ang = idx * GOLDEN_ANGLE
      n.x = cx + Math.cos(ang) * rad
      n.y = cy + Math.sin(ang) * rad
    })
    if (cIdx === 0) {
      maxClusterExtent = Math.max(150, 52 * Math.sqrt(comp.length))
    }
  })

  if (isolated.length) {
    const isoR = maxClusterExtent + (components.length > 1 ? 240 : 155)
    isolated.forEach((n, i) => {
      if (incremental && n.hasPrevPos) return
      const ring = Math.floor(i / 18)
      const pos = i % 18
      const cnt = Math.min(18, isolated.length - ring * 18)
      const r = isoR + ring * 68
      const a = (pos / Math.max(1, cnt)) * Math.PI * 2 - Math.PI / 2 + ring * 0.25
      n.x = Math.cos(a) * r
      n.y = Math.sin(a) * r
    })
  }

  simNodes = allList

  // 若先前处于连线模式且起点已不存在，清理之
  if (linkSourceNode.value) {
    linkSourceNode.value = nodeById.get(linkSourceNode.value.id) || null
  }

  // 3. 全局力导向松弛（增量更新时少步微调，全量重排时充分收敛）
  const N = simNodes.length
  const iters = incremental ? 32 : (N > 140 ? 85 : 135)
  for (let step = 0; step < iters; step++) {
    const cool = (incremental ? 0.55 : 1) * (1 - step / (iters + 14))
    stepPhysics(cool, null, incremental ? 10 : 20)
  }

  settleFrames = incremental ? 18 : 0
  if (!incremental) {
    fitView(forceFresh)
  }
}

function fitView(animate = true, subset = null) {
  const list = subset && subset.length ? subset : simNodes
  if (!list.length) return
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity
  for (const n of list) {
    minX = Math.min(minX, n.x - n.r - 42)
    maxX = Math.max(maxX, n.x + n.r + 42)
    minY = Math.min(minY, n.y - n.r - 28)
    maxY = Math.max(maxY, n.y + n.r + 34)
  }
  const bw = Math.max(140, maxX - minX)
  const bh = Math.max(140, maxY - minY)
  // 为右上角控制栏与左下角图例/底栏留出安全视觉边距，避免节点钻到浮层下面
  const padX = 64
  const padTop = 58
  const padBottom = 76
  const availW = Math.max(180, viewW - padX * 2)
  const availH = Math.max(160, viewH - padTop - padBottom)
  const scale = Math.max(0.38, Math.min(1.3, Math.min(availW / bw, availH / bh)))
  const cx = (minX + maxX) / 2
  const cy = (minY + maxY) / 2
  const centerX = viewW / 2
  const centerY = padTop + availH / 2
  const next = {
    x: centerX - cx * scale,
    y: centerY - cy * scale,
    scale,
  }
  if (animate) {
    targetCam = next
  } else {
    cam.x = next.x
    cam.y = next.y
    cam.scale = next.scale
    targetCam = null
  }
}

function relayout() {
  buildSimulation(true)
}

function zoomBy(factor, cx = viewW / 2, cy = viewH / 2) {
  const nextScale = Math.max(0.25, Math.min(3.2, cam.scale * factor))
  const ratio = nextScale / cam.scale
  cam.x = cx - (cx - cam.x) * ratio
  cam.y = cy - (cy - cam.y) * ratio
  cam.scale = nextScale
  targetCam = null
}

function zoomIn() { zoomBy(1.24) }
function zoomOut() { zoomBy(0.8) }
function resetView() { fitView(true) }

function screenToWorld(sx, sy) {
  return {
    x: (sx - cam.x) / cam.scale,
    y: (sy - cam.y) / cam.scale,
  }
}

function hitTest(sx, sy) {
  const { x, y } = screenToWorld(sx, sy)
  for (let i = simNodes.length - 1; i >= 0; i--) {
    const n = simNodes[i]
    const hitR = n.r + 7 / Math.max(0.5, cam.scale)
    const dx = x - n.x
    const dy = y - n.y
    if (dx * dx + dy * dy <= hitR * hitR) return n
  }
  return null
}

function getSearchMatches() {
  const q = (props.searchQuery || '').trim().toLowerCase()
  if (!q) return null
  const set = new Set()
  for (const n of simNodes) {
    const hay = `${n.label} ${n.raw?.text || ''} ${n.raw?.topic || ''}`.toLowerCase()
    if (hay.includes(q)) set.add(n.id)
  }
  return set
}

function edgeStyle(kind, highlighted) {
  if (highlighted) {
    const color =
      kind === 'supersede'
        ? (isDark ? '#f59e0b' : '#d97706')
        : kind === 'semantic'
          ? (isDark ? '#c4b5fd' : '#7c3aed')
          : kind === 'cooccur'
            ? (isDark ? '#7dd3fc' : '#0284c7')
            : kind === 'wikilink'
              ? (isDark ? '#5eead4' : '#0f766e')
              : accentColor
    return {
      width: kind === 'manual' ? 2.1 : 1.5,
      dash: kind === 'supersede' ? [4, 3] : kind === 'source' ? [3, 3] : [],
      color,
      alpha: isDark ? 0.9 : 0.84,
    }
  }
  if (kind === 'manual') {
    return {
      width: 1.5,
      dash: [],
      color: accentColor,
      alpha: isDark ? 0.72 : 0.68,
    }
  }
  if (kind === 'wikilink') {
    return {
      width: 1.05,
      dash: [],
      color: isDark ? '#5eead4' : '#0f766e',
      alpha: isDark ? 0.42 : 0.36,
    }
  }
  if (kind === 'semantic') {
    return {
      width: 0.95,
      dash: [],
      color: isDark ? '#a78bfa' : '#7c3aed',
      alpha: isDark ? 0.34 : 0.28,
    }
  }
  if (kind === 'cooccur') {
    return {
      width: 0.9,
      dash: [],
      color: isDark ? '#38bdf8' : '#0284c7',
      alpha: isDark ? 0.28 : 0.24,
    }
  }
  if (kind === 'source') {
    return {
      width: 0.85,
      dash: [3, 3],
      color: isDark ? '#94a3b8' : '#64748b',
      alpha: isDark ? 0.26 : 0.22,
    }
  }
  if (kind === 'supersede') {
    return {
      width: 0.9,
      dash: [4, 3],
      color: isDark ? '#fbbf24' : '#d97706',
      alpha: isDark ? 0.3 : 0.26,
    }
  }
  return {
    width: 0.75,
    dash: [],
    color: isDark ? '#94a3b8' : '#64748b',
    alpha: isDark ? 0.2 : 0.18,
  }
}

function drawFrame() {
  const canvas = canvasRef.value
  if (!canvas) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return

  // 实时弹力拖拽联动与松手后的阻尼衰减松弛
  if (draggingNode && !linkMode.value && movedDist > 3) {
    stepPhysics(0.38, draggingNode, 10)
    settleFrames = 42
  } else if (settleFrames > 0) {
    const cool = Math.max(0.04, (settleFrames / 42) * 0.34)
    stepPhysics(cool, null, 7)
    settleFrames--
  }

  // 平滑镜头插值
  if (targetCam) {
    cam.x += (targetCam.x - cam.x) * 0.16
    cam.y += (targetCam.y - cam.y) * 0.16
    cam.scale += (targetCam.scale - cam.scale) * 0.16
    if (
      Math.abs(targetCam.x - cam.x) < 0.35 &&
      Math.abs(targetCam.y - cam.y) < 0.35 &&
      Math.abs(targetCam.scale - cam.scale) < 0.002
    ) {
      cam.x = targetCam.x
      cam.y = targetCam.y
      cam.scale = targetCam.scale
      targetCam = null
    }
  }

  const dpr = Math.min(window.devicePixelRatio || 1, 2)
  const targetW = Math.round(viewW * dpr)
  const targetH = Math.round(viewH * dpr)
  if (canvas.width !== targetW || canvas.height !== targetH) {
    canvas.width = targetW
    canvas.height = targetH
  }

  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.clearRect(0, 0, viewW, viewH)

  // 纯净 Obsidian 式微底色 + 极淡参考点阵
  ctx.fillStyle = isDark ? '#111418' : '#fafbfc'
  ctx.fillRect(0, 0, viewW, viewH)

  const gridGap = 40 * cam.scale
  if (gridGap >= 18) {
    ctx.fillStyle = isDark ? 'rgba(148, 163, 184, 0.07)' : 'rgba(15, 23, 42, 0.05)'
    const ox = ((cam.x % gridGap) + gridGap) % gridGap
    const oy = ((cam.y % gridGap) + gridGap) % gridGap
    for (let gx = ox; gx < viewW; gx += gridGap) {
      for (let gy = oy; gy < viewH; gy += gridGap) {
        ctx.fillRect(gx, gy, 1, 1)
      }
    }
  }

  const focusId = linkSourceNode.value?.id || hoveredNode.value?.id || props.selectedId || ''
  const focusNeighbors = focusId ? (adjMap.get(focusId) || new Set()) : null
  const searchSet = getSearchMatches()
  const activeManualLabels = []

  ctx.save()
  ctx.translate(cam.x, cam.y)
  ctx.scale(cam.scale, cam.scale)

  // 1. 干净细线（Obsidian 风格，按边类型分色分粗细）
  const invScale = 1 / Math.max(0.6, Math.min(1.6, cam.scale))
  for (let i = 0; i < simEdges.length; i++) {
    const e = simEdges[i]
    const a = e.source
    const b = e.target
    const isIncident = focusId && (a.id === focusId || b.id === focusId)
    const isSearchEdge = searchSet && (searchSet.has(a.id) || searchSet.has(b.id))
    const dimmed = !linkMode.value && ((focusId && !isIncident) || (searchSet && !isSearchEdge))

    const st = edgeStyle(e.kind, isIncident)
    ctx.save()
    ctx.beginPath()
    ctx.moveTo(a.x, a.y)
    ctx.lineTo(b.x, b.y)
    if (st.dash.length) ctx.setLineDash(st.dash)
    ctx.lineWidth = st.width * invScale
    ctx.strokeStyle = st.color
    ctx.globalAlpha = dimmed ? st.alpha * 0.22 : st.alpha
    ctx.stroke()
    ctx.restore()

    if (e.kind === 'manual' && e.label && isIncident) {
      activeManualLabels.push({
        text: e.label,
        mx: (a.x + b.x) * 0.5,
        my: (a.y + b.y) * 0.5,
      })
    }
  }

  // 1b. 连线模式橡皮筋虚线预览
  if (linkMode.value && linkSourceNode.value) {
    const src = linkSourceNode.value
    const snapTarget = hoveredNode.value && hoveredNode.value.id !== src.id ? hoveredNode.value : null
    const tx = snapTarget ? snapTarget.x : pointerWorld.x
    const ty = snapTarget ? snapTarget.y : pointerWorld.y
    ctx.save()
    ctx.beginPath()
    ctx.moveTo(src.x, src.y)
    ctx.lineTo(tx, ty)
    ctx.setLineDash([6 * invScale, 4 * invScale])
    ctx.lineWidth = 1.8 * invScale
    ctx.strokeStyle = accentColor
    ctx.globalAlpha = snapTarget ? 0.95 : 0.72
    ctx.stroke()
    ctx.restore()
  }

  // 2. 克制精致的小圆点（无霓虹发光球、无杂乱多色）
  for (const n of simNodes) {
    const isLinkSrc = linkSourceNode.value && n.id === linkSourceNode.value.id
    const isLinkDst = linkMode.value && linkSourceNode.value && hoveredNode.value && n.id === hoveredNode.value.id && !isLinkSrc
    const isFocused = n.id === focusId || isLinkSrc || isLinkDst
    const isNeighbor = focusNeighbors ? focusNeighbors.has(n.id) : false
    const isMatched = searchSet ? searchSet.has(n.id) : false
    const dimmed =
      !linkMode.value && (
        (focusId && !isFocused && !isNeighbor) ||
        (searchSet && !isMatched && !isFocused)
      )

    const baseAlpha = dimmed ? 0.16 : (n.dimmedState ? 0.45 : 1)
    const r = n.r * (isFocused ? 1.18 : 1)

    ctx.save()
    ctx.globalAlpha = baseAlpha

    // 柔和焦点外环（悬停/选中/搜索命中/连线起终点）
    if (isFocused || isMatched) {
      ctx.beginPath()
      ctx.arc(n.x, n.y, r + (isLinkSrc ? 5 : 3.5) * invScale, 0, Math.PI * 2)
      ctx.lineWidth = (isLinkSrc ? 2 : 1.5) * invScale
      ctx.strokeStyle = isMatched && !isFocused ? (isDark ? '#fbbf24' : '#d97706') : accentColor
      ctx.globalAlpha = isLinkSrc ? 0.92 : 0.72
      ctx.stroke()
      ctx.globalAlpha = baseAlpha
    }

    // 节点主体
    ctx.beginPath()
    ctx.arc(n.x, n.y, r, 0, Math.PI * 2)
    if (n.role === 'hub') {
      ctx.fillStyle = isFocused
        ? accentColor
        : (isDark ? '#64748b' : '#475569')
      ctx.fill()
      ctx.lineWidth = 1.25 * invScale
      ctx.strokeStyle = isDark ? '#1e293b' : '#ffffff'
      ctx.stroke()
    } else if (n.role === 'doc') {
      ctx.fillStyle = accentColor
      ctx.fill()
      ctx.lineWidth = 1.1 * invScale
      ctx.strokeStyle = isDark ? '#111418' : '#ffffff'
      ctx.stroke()
    } else {
      ctx.fillStyle = isFocused
        ? accentColor
        : (n.isCore
            ? (isDark ? '#cbd5e1' : '#334155')
            : (isDark ? '#94a3b8' : '#94a3b8'))
      ctx.fill()
      ctx.lineWidth = 0.9 * invScale
      ctx.strokeStyle = isDark ? '#111418' : '#ffffff'
      ctx.stroke()
    }

    // 置顶极细琥珀标记环
    if (n.pinned) {
      ctx.beginPath()
      ctx.arc(n.x, n.y, r + 2.4 * invScale, 0, Math.PI * 2)
      ctx.lineWidth = 1.15 * invScale
      ctx.strokeStyle = isDark ? '#fbbf24' : '#d97706'
      ctx.stroke()
    }

    ctx.restore()
  }

  ctx.restore()

  // 2b. 手动连线可选中点备注标签（仅在悬停/选中关联节点时浮现）
  if (activeManualLabels.length) {
    ctx.save()
    ctx.font = '500 10.5px "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif'
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    for (const ml of activeManualLabels) {
      const sx = ml.mx * cam.scale + cam.x
      const sy = ml.my * cam.scale + cam.y
      const txt = truncateLabel(ml.text, 14)
      const tw = ctx.measureText(txt).width
      const bw = tw + 10
      const bh = 18
      ctx.beginPath()
      ctx.roundRect(sx - bw / 2, sy - bh / 2, bw, bh, bh / 2)
      ctx.fillStyle = isDark ? 'rgba(17, 20, 24, 0.92)' : 'rgba(255, 255, 255, 0.94)'
      ctx.fill()
      ctx.lineWidth = 1
      ctx.strokeStyle = accentColor
      ctx.stroke()
      ctx.fillStyle = isDark ? '#f8fafc' : '#0f172a'
      ctx.fillText(txt, sx, sy + 0.5)
    }
    ctx.restore()
  }

  // 3. 屏幕空间 LOD 自适应标签 + 防压字矩形碰撞剔除
  const detailAlpha = Math.max(0, Math.min(1, (cam.scale - 0.85) / 0.28))
  const docAlpha = Math.max(0, Math.min(1, (cam.scale - 0.55) / 0.24))

  const candidates = []
  for (const n of simNodes) {
    const isLinkDst =
      linkMode.value &&
      linkSourceNode.value &&
      hoveredNode.value &&
      n.id === hoveredNode.value.id &&
      n.id !== linkSourceNode.value.id
    const isFocused = n.id === focusId || isLinkDst
    const isNeighbor = focusNeighbors ? focusNeighbors.has(n.id) : false
    const isMatched = searchSet ? searchSet.has(n.id) : false
    const dimmed =
      !linkMode.value && (
        (focusId && !isFocused && !isNeighbor) ||
        (searchSet && !isMatched && !isFocused)
      )

    let alpha = 0
    let prio = 0
    if (isFocused) {
      alpha = 1; prio = 100
    } else if (isMatched) {
      alpha = 1; prio = 90
    } else if (focusId && isNeighbor) {
      alpha = 0.95; prio = 80
    } else if (n.role === 'hub') {
      alpha = dimmed ? 0.2 : (cam.scale < 0.36 ? 0.72 : 0.92); prio = 70
    } else if (dimmed) {
      continue
    } else if (n.role === 'doc') {
      alpha = docAlpha; prio = 60
    } else if (n.pinned) {
      alpha = docAlpha; prio = 50
    } else if (n.isCore) {
      alpha = detailAlpha; prio = 35
    } else {
      alpha = detailAlpha; prio = 20
    }

    if (alpha <= 0.05) continue
    const sx = n.x * cam.scale + cam.x
    const sy = n.y * cam.scale + cam.y
    const sr = n.r * cam.scale
    if (sx < -120 || sx > viewW + 120 || sy < -60 || sy > viewH + 60) continue
    candidates.push({ n, isFocused, isMatched, dimmed, alpha, prio, sx, sy, sr })
  }

  candidates.sort((a, b) => b.prio - a.prio)
  const placedRects = []
  const padX = 6
  const padY = 3

  for (const item of candidates) {
    const { n, isFocused, dimmed, alpha, prio, sx, sy, sr } = item
    const isHub = n.role === 'hub'
    const maxLen = isFocused
      ? 26
      : isHub
        ? (cam.scale < 0.55 ? 10 : 16)
        : (cam.scale < 1.05 ? 12 : 16)
    const text = truncateLabel(n.label, maxLen)
    const fontSize = isFocused ? 12 : (isHub ? 11.5 : 11)
    ctx.font = `${isHub || isFocused ? '600' : '400'} ${fontSize}px "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif`

    const tw = ctx.measureText(text).width
    const th = fontSize + 4
    const ly = sy + sr + (isHub ? 6 : 5)
    const rect = {
      l: sx - tw / 2 - padX,
      r: sx + tw / 2 + padX,
      t: ly - padY,
      b: ly + th + padY,
    }

    if (prio < 100) {
      let overlaps = false
      for (const pr of placedRects) {
        if (!(rect.r < pr.l || rect.l > pr.r || rect.b < pr.t || rect.t > pr.b)) {
          overlaps = true
          break
        }
      }
      if (overlaps) continue
    }
    placedRects.push(rect)

    ctx.save()
    ctx.globalAlpha = alpha
    ctx.textAlign = 'center'
    ctx.textBaseline = 'top'

    if (isFocused) {
      const bx = sx - tw / 2 - 6
      const by = ly - 2
      const bw = tw + 12
      const bh = th + 2
      ctx.beginPath()
      ctx.roundRect(bx, by, bw, bh, bh / 2)
      ctx.fillStyle = isDark ? 'rgba(17, 20, 24, 0.9)' : 'rgba(255, 255, 255, 0.94)'
      ctx.fill()
      ctx.lineWidth = 1
      ctx.strokeStyle = isDark ? 'rgba(148, 163, 184, 0.28)' : 'rgba(15, 23, 42, 0.12)'
      ctx.stroke()
    } else if (!dimmed) {
      ctx.lineWidth = 2.6
      ctx.strokeStyle = isDark ? 'rgba(17, 20, 24, 0.85)' : 'rgba(250, 251, 252, 0.92)'
      ctx.strokeText(text, sx, ly)
    }

    ctx.fillStyle = isDark
      ? (isFocused ? '#f8fafc' : isHub ? '#e2e8f0' : '#94a3b8')
      : (isFocused ? '#0f172a' : isHub ? '#1e293b' : '#475569')
    ctx.fillText(text, sx, ly)
    ctx.restore()
  }
}

function tick() {
  // KeepAlive 后台隐藏或窗口最小化时跳过重绘，避免无谓消耗 CPU/GPU
  if (!document.hidden && canvasRef.value && canvasRef.value.offsetParent !== null) {
    drawFrame()
  }
  rafId = requestAnimationFrame(tick)
}

function toggleLinkMode() {
  linkMode.value = !linkMode.value
  linkSourceNode.value = null
}

function onKeyDown(ev) {
  if (ev.key === 'Escape') {
    if (linkSourceNode.value) {
      linkSourceNode.value = null
    } else if (linkMode.value) {
      linkMode.value = false
    }
  }
}

// ---------- 鼠标与滚轮交互 ----------
function getLocalPos(ev) {
  const rect = canvasRef.value?.getBoundingClientRect()
  if (!rect) return { x: 0, y: 0 }
  return { x: ev.clientX - rect.left, y: ev.clientY - rect.top }
}

function onPointerDown(ev) {
  if (ev.button !== 0) return
  const pos = getLocalPos(ev)
  pointerWorld = screenToWorld(pos.x, pos.y)
  pointerDown = true
  downPos = pos
  lastPos = pos
  movedDist = 0
  targetCam = null

  const hit = hitTest(pos.x, pos.y)
  if (hit) {
    draggingNode = hit
    panning = false
  } else {
    draggingNode = null
    panning = true
  }
}

function onPointerMove(ev) {
  const pos = getLocalPos(ev)
  pointerWorld = screenToWorld(pos.x, pos.y)
  if (pointerDown) {
    const dx = pos.x - lastPos.x
    const dy = pos.y - lastPos.y
    movedDist += Math.hypot(dx, dy)
    lastPos = pos

    if (movedDist > 4 && hoveredNode.value) {
      hoveredNode.value = null
    }
    if (draggingNode && !linkMode.value) {
      draggingNode.x = pointerWorld.x
      draggingNode.y = pointerWorld.y
      draggingNode.vx = 0
      draggingNode.vy = 0
    } else if (panning) {
      cam.x += dx
      cam.y += dy
    }
    return
  }

  const hit = hitTest(pos.x, pos.y)
  hoveredNode.value = hit
  if (hit) {
    const tipX = Math.min(Math.max(12, viewW - 268), Math.max(12, pos.x + 14))
    const tipY = pos.y > viewH - 132
      ? Math.max(12, pos.y - 108)
      : Math.max(12, pos.y - 12)
    tooltipPos.value = { x: tipX, y: tipY }
  }
}

function onPointerUp(ev) {
  if (!pointerDown) return
  const pos = getLocalPos(ev)
  const wasClick = movedDist < 5
  const clicked = draggingNode
  const wasDraggingNode = !wasClick && !!draggingNode && !linkMode.value
  pointerDown = false
  draggingNode = null
  panning = false

  if (wasDraggingNode) {
    settleFrames = 42
    return
  }

  if (linkMode.value) {
    if (wasClick && clicked) {
      if (!linkSourceNode.value) {
        linkSourceNode.value = clicked
      } else if (linkSourceNode.value.id === clicked.id) {
        linkSourceNode.value = null
      } else {
        const srcId = linkSourceNode.value.id
        const dstId = clicked.id
        linkSourceNode.value = null
        emit('create-link', { srcId, dstId })
      }
    } else if (wasClick && !clicked) {
      linkSourceNode.value = null
    }
    return
  }

  if (wasClick && clicked) {
    if (clicked.role === 'doc' || clicked.role === 'fact') {
      emit('select-node', clicked.raw)
    } else if (clicked.role === 'hub') {
      const cluster = [clicked]
      for (const nid of adjMap.get(clicked.id) || []) {
        const nb = nodeById.get(nid)
        if (nb) cluster.push(nb)
      }
      fitView(true, cluster)
    }
  } else if (wasClick && !clicked) {
    hoveredNode.value = hitTest(pos.x, pos.y)
  }
}

function onPointerLeave() {
  pointerDown = false
  draggingNode = null
  panning = false
  hoveredNode.value = null
}

function onWheel(ev) {
  ev.preventDefault()
  const pos = getLocalPos(ev)
  const factor = ev.deltaY < 0 ? 1.12 : 0.89
  zoomBy(factor, pos.x, pos.y)
}

watch(
  () => [props.nodes, props.edges, props.mode],
  () => buildSimulation(),
  { deep: false },
)

watch(
  () => props.searchQuery,
  (q) => {
    const trimmed = (q || '').trim()
    if (!trimmed) return
    const matches = getSearchMatches()
    if (matches && matches.size > 0) {
      const matchedNodes = simNodes.filter((n) => matches.has(n.id))
      fitView(true, matchedNodes)
    }
  },
)

watch(locale, () => {
  for (const n of simNodes) {
    n.label = formatNodeLabel(n.raw)
  }
})

onMounted(() => {
  syncTheme()
  themeObserver = new MutationObserver(() => syncTheme())
  const root = document.querySelector('.fb-root')
  if (root) {
    themeObserver.observe(root, { attributes: true, attributeFilter: ['class', 'style'] })
  }
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style'] })
  if (wrapRef.value) {
    const rect = wrapRef.value.getBoundingClientRect()
    viewW = Math.max(320, rect.width || 640)
    viewH = Math.max(320, rect.height || 440)
    resizeObserver = new ResizeObserver((entries) => {
      for (const ent of entries) {
        const w = Math.max(320, ent.contentRect.width)
        const h = Math.max(320, ent.contentRect.height)
        if (Math.abs(w - viewW) > 2 || Math.abs(h - viewH) > 2) {
          viewW = w
          viewH = h
          fitView(false)
        }
      }
    })
    resizeObserver.observe(wrapRef.value)
  }
  window.addEventListener('keydown', onKeyDown)
  buildSimulation()
  rafId = requestAnimationFrame(tick)
})

onUnmounted(() => {
  window.removeEventListener('keydown', onKeyDown)
  if (rafId) cancelAnimationFrame(rafId)
  themeObserver?.disconnect()
  resizeObserver?.disconnect()
})

defineExpose({ resetView, zoomIn, zoomOut, toggleLinkMode })
</script>

<template>
  <div class="fb-neural-wrap">
    <div ref="wrapRef" class="fb-neural-stage">
      <template v-if="hasNodes">
        <canvas
          ref="canvasRef"
          class="fb-neural-canvas"
          :class="{ 'is-pointer': !!hoveredNode, 'is-linking': linkMode }"
          @mousedown="onPointerDown"
          @mousemove="onPointerMove"
          @mouseup="onPointerUp"
          @mouseleave="onPointerLeave"
          @wheel="onWheel"
        />

        <!-- 右上角连线模式与缩放复位控制 -->
        <div class="fb-neural-controls">
          <n-button
            v-if="allowLinking"
            size="tiny"
            :type="linkMode ? 'primary' : 'default'"
            :quaternary="!linkMode"
            :secondary="linkMode"
            @click="toggleLinkMode"
            :title="t('kb.linkModeTip')"
          >
            ⛓ {{ t('kb.linkMode') }}
          </n-button>
          <span v-if="allowLinking" class="fb-neural-ctrl-sep"></span>
          <n-button size="tiny" quaternary @click="zoomIn" :title="t('kb.neuralZoomIn')">＋</n-button>
          <n-button size="tiny" quaternary @click="zoomOut" :title="t('kb.neuralZoomOut')">－</n-button>
          <n-button size="tiny" quaternary @click="resetView" :title="t('kb.mapReset')">⌖</n-button>
          <n-button size="tiny" quaternary @click="relayout" :title="t('kb.mapRelayout')">↻</n-button>
        </div>

        <!-- 左下角极简图例（节点 + 边类型） -->
        <div class="fb-neural-legend">
          <span class="fb-neural-leg-item">
            <i class="fb-neural-dot is-hub"></i>{{ t('kb.mapLegendHub') }}
          </span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-dot is-doc"></i>{{ t('kb.mapLegendDoc') }}
          </span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-dot is-core"></i>{{ t('kb.mapLegendCore') }}
          </span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-dot is-pinned"></i>{{ t('kb.mapLegendPinned') }}
          </span>
          <span class="fb-neural-leg-sep"></span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-line is-manual"></i>{{ t('kb.edgeKindManual') }}
          </span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-line is-semantic"></i>{{ t('kb.edgeKindSemantic') }}
          </span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-line is-cooccur"></i>{{ t('kb.edgeKindCooccur') }}
          </span>
          <span class="fb-neural-leg-item">
            <i class="fb-neural-line is-wikilink"></i>{{ t('kb.edgeKindWikilink') }}
          </span>
        </div>

        <!-- 悬浮节点详情提示 -->
        <div
          v-if="hoveredNode"
          class="fb-neural-tip"
          :style="{ left: tooltipPos.x + 'px', top: tooltipPos.y + 'px' }"
        >
          <div class="fb-neural-tip-title">{{ hoveredNode.label }}</div>
          <div v-if="hoveredNode.role === 'fact' && hoveredNode.raw?.text && hoveredNode.raw.text !== hoveredNode.label" class="fb-neural-tip-body">
            {{ hoveredNode.raw.text }}
          </div>
          <div class="fb-neural-tip-sub">
            <template v-if="linkMode">
              {{ linkSourceNode ? t('kb.linkModePickDst', { src: linkSourceNode.label }) : t('kb.linkModePickSrc') }}
            </template>
            <template v-else-if="hoveredNode.role === 'hub'">{{ t('kb.neuralTipHub') }}</template>
            <template v-else-if="hoveredNode.role === 'doc'">{{ t('kb.neuralTipDoc') }}</template>
            <template v-else>{{ t('kb.neuralTipFact') }}</template>
          </div>
        </div>
      </template>

      <div v-else class="fb-neural-empty">
        <n-empty :description="emptyText || t('kb.mapEmpty')">
          <template #extra v-if="emptyCta">
            <n-button size="small" type="primary" secondary @click="emit('add-first')">{{ emptyCta }}</n-button>
          </template>
        </n-empty>
      </div>
    </div>

    <!-- 底部一行克制操作引导 -->
    <div
      class="fb-neural-guide"
      :class="{ 'is-linking': linkMode }"
      :title="linkMode ? t('kb.linkModeHint') : t('kb.neuralHint')"
    >
      <template v-if="linkMode && linkSourceNode">
        {{ t('kb.linkModePickDst', { src: linkSourceNode.label }) }}
      </template>
      <template v-else-if="linkMode">
        {{ t('kb.linkModeHint') }}
      </template>
      <template v-else>
        {{ t('kb.neuralHint') }}
      </template>
    </div>
  </div>
</template>

<style scoped>
.fb-neural-wrap {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: clamp(460px, 64vh, 700px);
  border-radius: 12px;
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
  background: var(--fb-card-bg, #fafbfc);
  overflow: hidden;
  user-select: none;
}

.fb-neural-stage {
  position: relative;
  flex: 1;
  min-height: 0;
  width: 100%;
}

.fb-neural-guide {
  flex-shrink: 0;
  padding: 6px 14px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--fb-text-dim, inherit);
  border-top: 1px solid var(--fb-border, rgba(15, 23, 42, 0.07));
  background: color-mix(in srgb, var(--fb-body-bg, #f4f6f4) 55%, var(--fb-card-bg, #ffffff));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.fb-neural-guide.is-linking {
  color: var(--fb-accent, #0e9f6e);
  font-weight: 500;
}

.fb-neural-canvas {
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
}

.fb-neural-canvas:active {
  cursor: grabbing;
}

.fb-neural-canvas.is-pointer {
  cursor: pointer;
}

.fb-neural-canvas.is-linking {
  cursor: crosshair;
}

.fb-neural-controls {
  position: absolute;
  top: 10px;
  right: 10px;
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 2px 4px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--fb-card-bg, #ffffff) 88%, transparent);
  backdrop-filter: blur(8px);
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
}

.fb-neural-ctrl-sep {
  width: 1px;
  height: 14px;
  margin: 0 3px;
  background: var(--fb-border, rgba(15, 23, 42, 0.12));
}

.fb-neural-leg-sep {
  width: 1px;
  height: 11px;
  background: var(--fb-border, rgba(15, 23, 42, 0.14));
}

.fb-neural-line {
  display: inline-block;
  width: 13px;
  height: 2px;
  border-radius: 1px;
}

.fb-neural-line.is-manual {
  background: var(--fb-accent, #0e9f6e);
}

.fb-neural-line.is-semantic {
  background: #8b5cf6;
}

.fb-neural-line.is-cooccur {
  background: #0ea5e9;
}

.fb-neural-line.is-wikilink {
  background: #0f766e;
}

.fb-neural-legend {
  position: absolute;
  left: 10px;
  bottom: 10px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  padding: 5px 10px;
  border-radius: 8px;
  font-size: 11px;
  background: color-mix(in srgb, var(--fb-card-bg, #ffffff) 88%, transparent);
  backdrop-filter: blur(8px);
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.08));
  color: var(--fb-text-dim, inherit);
}

.fb-neural-leg-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.fb-neural-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
}

.fb-neural-dot.is-hub {
  width: 9px;
  height: 9px;
  background: #475569;
}

.fb-neural-dot.is-doc {
  background: var(--fb-accent, #0e9f6e);
}

.fb-neural-dot.is-core {
  background: #94a3b8;
}

.fb-neural-dot.is-pinned {
  background: transparent;
  border: 1.5px solid #d97706;
}

.fb-neural-tip {
  position: absolute;
  max-width: 260px;
  padding: 8px 10px;
  border-radius: 8px;
  pointer-events: none;
  background: color-mix(in srgb, var(--fb-card-bg, #ffffff) 96%, transparent);
  backdrop-filter: blur(10px);
  border: 1px solid var(--fb-border, rgba(15, 23, 42, 0.1));
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.1);
  z-index: 4;
}

.fb-neural-tip-title {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.4;
  word-break: break-word;
}

.fb-neural-tip-body {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.45;
  opacity: 0.82;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.fb-neural-tip-sub {
  margin-top: 5px;
  font-size: 11px;
  opacity: 0.55;
}

.fb-neural-empty {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
}
</style>

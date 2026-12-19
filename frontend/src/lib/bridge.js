// Tauri v2 / pywebview 双模桥接：API 调用封装 + 后端事件订阅
const listeners = {}

function dispatchEvent(data) {
  if (!data || !data.name) return
  const arr = listeners[data.name]
  if (arr) arr.forEach((fn) => fn(data.payload))
}

if (typeof window !== 'undefined') {
  window.__fbEvent = (data) => {
    dispatchEvent(data)
  }
}

export function isTauri() {
  if (typeof window === 'undefined') return false
  return Boolean(
    window.__TAURI_INTERNALS__
    || (window.__TAURI__ && window.__TAURI__.core && typeof window.__TAURI__.core.invoke === 'function'),
  )
}

function getTauriInvoke() {
  if (typeof window === 'undefined') return null
  if (window.__TAURI_INTERNALS__ && typeof window.__TAURI_INTERNALS__.invoke === 'function') {
    return window.__TAURI_INTERNALS__.invoke.bind(window.__TAURI_INTERNALS__)
  }
  if (window.__TAURI__ && window.__TAURI__.core && typeof window.__TAURI__.core.invoke === 'function') {
    return window.__TAURI__.core.invoke.bind(window.__TAURI__.core)
  }
  return null
}

let tauriEventBound = false
let tauriUnlisten = null

function ensureTauriEventListener() {
  if (!isTauri() || tauriEventBound) return
  const listen = typeof window !== 'undefined'
    && window.__TAURI__
    && window.__TAURI__.event
    && typeof window.__TAURI__.event.listen === 'function'
    ? window.__TAURI__.event.listen.bind(window.__TAURI__.event)
    : null
  if (!listen) return

  tauriEventBound = true
  Promise.resolve(listen('fb-event', (event) => {
    const data = event && event.payload !== undefined ? event.payload : event
    dispatchEvent(data)
  })).then((unlisten) => {
    if (typeof unlisten === 'function') {
      if (tauriEventBound) {
        tauriUnlisten = unlisten
      } else {
        // 绑定完成前若已调用 resetBridge，立即释放旧监听
        try { unlisten() } catch (_) { /* 忽略 */ }
      }
    }
  }).catch(() => {
    tauriEventBound = false
  })
}

export function on(name, fn) {
  ;(listeners[name] = listeners[name] || []).push(fn)
  ensureTauriEventListener()
  return () => {
    listeners[name] = (listeners[name] || []).filter((f) => f !== fn)
  }
}

// 实时汇报桥接状态（白屏防御：让顶层 UI 在后端未就绪时显示"等待/重试"）
let ready = false
let lastError = null
export function bridgeStatus() { return { ready, lastError } }

let apiPromise = null
export function resetBridge() {
  // 允许调用方清空 apiPromise，下次调用重新等待后端桥接就绪
  apiPromise = null
  ready = false
  lastError = null
  tauriEventBound = false
  if (typeof tauriUnlisten === 'function') {
    const fn = tauriUnlisten
    tauriUnlisten = null
    try { fn() } catch (_) { /* 忽略 */ }
  }
}

function waitApi(timeout = 15000) {
  return new Promise((resolve, reject) => {
    const t0 = Date.now()
    const check = () => {
      if (typeof window !== 'undefined' && window.pywebview && window.pywebview.api) {
        ready = true
        return resolve(window.pywebview.api)
      }
      if (Date.now() - t0 > timeout) {
        const e = new Error('pywebview API 未就绪（后端启动超时）')
        lastError = e
        return reject(e)
      }
      setTimeout(check, 100)
    }
    check()
  })
}

export function api(method, ...args) {
  if (isTauri()) {
    const invoke = getTauriInvoke()
    if (!invoke) {
      const err = new Error('Tauri invoke 不可用')
      lastError = err
      ready = false
      return Promise.reject(err)
    }
    ensureTauriEventListener()
    ready = true
    return Promise.resolve()
      .then(() => invoke('dispatch', { method, args }))
      .then((res) => {
        ready = true
        lastError = null
        return res
      }, (err) => {
        lastError = err
        throw err
      })
  }

  if (!apiPromise) apiPromise = waitApi()
  // 关键防御：任一次调用失败时，丢弃 apiPromise 让下次自动重连
  // 否则首次 waitApi 超时后整个应用将永久瘫痪（白屏的真正成因）
  return apiPromise.then((a) => a[method](...args), (err) => {
    apiPromise = null
    lastError = err
    throw err
  })
}

export function migrationStatus() {
  if (!isTauri()) return Promise.resolve({ active: false, done: true })
  const invoke = getTauriInvoke()
  if (!invoke) return Promise.resolve({ active: false, done: true })
  return Promise.resolve()
    .then(() => invoke('dispatch', { method: 'v2_migration_status', args: [] }))
    .catch(() => ({ active: false, done: true }))
}

export function usnServiceStatus() {
  if (!isTauri()) return Promise.resolve({ ok: false, installed: false, running: false, state: 'unsupported', exe_found: false })
  const invoke = getTauriInvoke()
  if (!invoke) return Promise.resolve({ ok: false, installed: false, running: false, state: 'unsupported', exe_found: false })
  return Promise.resolve()
    .then(() => invoke('dispatch', { method: 'usn_service_status', args: [] }))
    .catch((e) => ({ ok: false, installed: false, running: false, state: 'error', error: String(e) }))
}

export function usnServiceControl(action) {
  if (!isTauri()) return Promise.resolve({ ok: false, error: 'Not running in Tauri desktop runtime' })
  const invoke = getTauriInvoke()
  if (!invoke) return Promise.resolve({ ok: false, error: 'Tauri invoke unavailable' })
  const method = action === 'uninstall' ? 'usn_service_uninstall' : 'usn_service_install'
  return Promise.resolve()
    .then(() => invoke('dispatch', { method, args: [] }))
    .catch((e) => ({ ok: false, error: String(e) }))
}

import { ref } from 'vue'

/**
 * 后端异步开关并发防连点锁。
 * 同一 key 在上一次异步操作结束前忽略重复点击，并提供响应式的 switchBusy 状态供
 * Naive UI <n-switch :loading="..." :disabled="..." /> 绑定。
 */
export function useSwitchLock() {
  const switchBusy = ref({})

  async function withSwitchLock(key, fn) {
    if (switchBusy.value[key]) return
    switchBusy.value = { ...switchBusy.value, [key]: true }
    try {
      return await fn()
    } finally {
      switchBusy.value = { ...switchBusy.value, [key]: false }
    }
  }

  return { switchBusy, withSwitchLock }
}

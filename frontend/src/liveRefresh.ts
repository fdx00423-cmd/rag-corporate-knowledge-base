import { onMounted, onUnmounted } from 'vue'

const signal = 'kb-workflow-change'
export function notifyWorkflowChange() {
  window.dispatchEvent(new Event(signal))
  try { localStorage.setItem(signal, String(Date.now())) } catch { /* polling remains available */ }
}

// Cross-account changes are pulled with this viewer's credentials. The signal carries no business data.
export function useLiveRefresh(update: () => void | Promise<void>, period = 5000) {
  let running = false
  let active = false
  let timer: number
  async function tick() {
    if (!active || running || document.hidden) return
    running = true
    try { await update() } catch { /* Keep the current view and retry on the next tick. */ }
    finally { running = false }
  }
  function storage(event: StorageEvent) {
    if (event.key === signal) void tick()
  }
  onMounted(() => {
    active = true
    timer = window.setInterval(tick, period)
    document.addEventListener('visibilitychange', tick)
    window.addEventListener('focus', tick)
    window.addEventListener('online', tick)
    window.addEventListener('storage', storage)
    window.addEventListener(signal, tick)
  })
  onUnmounted(() => {
    active = false
    window.clearInterval(timer)
    document.removeEventListener('visibilitychange', tick)
    window.removeEventListener('focus', tick)
    window.removeEventListener('online', tick)
    window.removeEventListener('storage', storage)
    window.removeEventListener(signal, tick)
  })
}

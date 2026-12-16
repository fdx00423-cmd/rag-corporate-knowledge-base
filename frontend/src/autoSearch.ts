import { onUnmounted, ref, shallowRef, watch } from 'vue'
import { readData } from './api'

// An empty URL disables search, including retries from an older query.
export function useAutoSearch<T>(path: () => string, onError?: (error: unknown) => void,
                                 revision: () => string = () => '') {
  const rows = shallowRef<T[]>([])
  const loading = ref(false)
  const searched = ref(false)
  const errorMessage = ref('')
  let timer: number | undefined
  let active: AbortController | undefined

  function reset() {
    window.clearTimeout(timer)
    active?.abort()
    active = undefined
    rows.value = []
    loading.value = searched.value = false
    errorMessage.value = ''
  }
  async function search() {
    reset()
    const url = path()
    if (!url) return
    const request = new AbortController()
    active = request
    loading.value = true
    try {
      const data = await readData<T[]>(url, request.signal)
      if (active !== request) return
      rows.value = data
      searched.value = true
    } catch (error) {
      if (active !== request) return
      errorMessage.value = error instanceof Error ? error.message : '搜索暂时不可用'
      onError?.(error)
    } finally {
      if (active === request) loading.value = false
    }
  }
  watch([path, revision], ([url]) => {
    reset()
    if (url) timer = window.setTimeout(search, url.endsWith('?q=') ? 0 : 350)
  }, { immediate: true })
  onUnmounted(reset)
  return { rows, loading, searched, errorMessage, search }
}

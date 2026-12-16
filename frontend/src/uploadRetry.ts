// Only for the content-deduplicated document batch endpoint.
export async function uploadWithRetry<T>(
  send: (signal: AbortSignal) => Promise<T>,
  current: () => boolean,
  onRetry: (attempt: number) => void,
  wait = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms)),
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    if (!current()) throw new DOMException('上传上下文已变化', 'AbortError')
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 120000)
    try {
      return await send(controller.signal)
    } catch (error) {
      const status = error && typeof error === 'object' && 'status' in error ? error.status : undefined
      const temporary = controller.signal.aborted || error instanceof TypeError ||
        (typeof status === 'number' && [408, 500, 502, 503, 504].includes(status))
      if (!temporary || attempt >= 2) {
        if (controller.signal.aborted) throw new Error('上传超时，请稍后重试')
        throw error
      }
    } finally {
      clearTimeout(timeout)
    }
    onRetry(attempt + 1)
    await wait(1000 * 2 ** attempt)
  }
}

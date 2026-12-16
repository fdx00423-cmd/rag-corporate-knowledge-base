import assert from 'node:assert/strict'
import test from 'node:test'
import { uploadWithRetry } from '../src/uploadRetry.ts'

test('retry transient failures only, with fresh signals and bounded delays', async () => {
  const signals = new Set(), waits = [], retries = []
  const result = await uploadWithRetry(async signal => {
    signals.add(signal)
    if (signals.size === 1) throw new TypeError('offline')
    if (signals.size === 2) throw { status: 503 }
    return [{ id: 'existing', reused: true }, { error: 'invalid file' }]
  }, () => true, n => retries.push(n), async ms => { waits.push(ms) })
  assert.deepEqual(retries, [1, 2])
  assert.deepEqual(waits, [1000, 2000])
  assert.equal(result.length, 2)
  assert.equal(signals.size, 3)
})

test('do not replay rejected requests or exceed the retry limit', async () => {
  for (const status of [401, 403, 409, 413, 422, 429, 502, 504]) {
    let calls = 0
    await assert.rejects(uploadWithRetry(async () => {
      calls++
      throw { status }
    }, () => true, () => {}, async () => {}), { status })
    assert.equal(calls, status >= 500 ? 3 : 1)
  }
})

test('stop when the account or book changes while waiting', async () => {
  let current = true, calls = 0
  await assert.rejects(uploadWithRetry(async () => {
    calls++
    throw { status: 503 }
  }, () => current, () => {}, async () => { current = false }), { name: 'AbortError' })
  assert.equal(calls, 1)
})

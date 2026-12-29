import test from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'vite'

test('设置仅发送用户覆盖值，留空保留密钥，显式清除发送 null', async t => {
  const vite = await createServer({ configFile: false, server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true } })
  t.after(() => vite.close())
  const { savePreferences, testConnection } = await vite.ssrLoadModule('/src/api/settings.ts')
  const writes = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    writes.push([url, JSON.parse(init.body)])
    return Response.json({})
  })
  const provider = { name: '硅基流动', base_url: 'https://example.org', api_key: '', configured: true }
  const state = {
    version: '1',
    providers: { a: provider },
    assignments: { daily: { provider_id: 'a', model: 'demo' } },
    values: { 'recall.enabled': false },
    defaults: { 'recall.total_timeout_seconds': 30 },
  }
  await savePreferences(state)
  assert.deepEqual(writes[0][1], {
    version: '1',
    providers: { a: { name: '硅基流动', base_url: 'https://example.org' } },
    assignments: { daily: { provider_id: 'a', model: 'demo' } },
    values: { 'recall.enabled': false },
  })
  provider.api_key = null
  await savePreferences(state)
  assert.equal(writes[1][1].providers.a.api_key, null)
  provider.api_key = 'test'
  await testConnection('a', provider, 'probe-model')
  assert.ok(writes[2][0].endsWith('/preferences/test/a'))
  assert.equal(writes[2][1].api_key, 'test')
  assert.equal(writes[2][1].model, 'probe-model')
})

// 在 frontend 目录执行 node --test tests/v2.test.mjs。通过 Vite 加载和页面相同的 Vue 组合函数。
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { setImmediate as tick } from 'node:timers/promises'
import { createServer } from 'vite'
import { ref, effectScope } from 'vue'

const vite = await createServer({
  configFile: false,
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
after(() => vite.close())
const { useMessageQueue } = await vite.ssrLoadModule('/src/composables/useMessageQueue.ts')
const { useConversations } = await vite.ssrLoadModule('/src/composables/useConversations.ts')
const { useMessages } = await vite.ssrLoadModule('/src/composables/useMessages.ts')
const { useSeal } = await vite.ssrLoadModule('/src/composables/useSeal.ts')
const { resolveSprite } = await vite.ssrLoadModule('/src/composables/useCharacters.ts')
const { request, ApiError } = await vite.ssrLoadModule('/src/api/http.ts')
const { uploadDraftAsset } = await vite.ssrLoadModule('/src/api/characterWizard.ts')
const { useCharacterWizard } = await vite.ssrLoadModule('/src/composables/useCharacterWizard.ts')
const { getAudio } = await vite.ssrLoadModule('/src/api/tts.ts')
const { savePreferences, testVector } = await vite.ssrLoadModule('/src/api/settings.ts')
const { listMessages } = await vite.ssrLoadModule('/src/api/message.ts')
const { queryString } = await vite.ssrLoadModule('/src/api/http.ts')

test('向量测试仅发送连接草稿，普通保存保留旧值，恢复环境配置显式提交 null', async t => {
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  const sent = []
  globalThis.fetch = async (url, options) => {
    sent.push({ url, body: JSON.parse(options.body) })
    return Response.json({})
  }
  const form = { version: 'v', providers: {}, assignments: {}, values: {}, voice_key: 'voice' }
  await savePreferences(form)
  assert.equal('vector' in sent[0].body, false)
  form.vectorDraft = { base_url: 'https://example.org/v1', api_key: 'vector' }
  await testVector(form, 'embedding')
  assert.ok(sent[1].url.endsWith('/preferences/vector/test/embedding'))
  assert.deepEqual(sent[1].body, { version: 'v', vector: form.vectorDraft })
  await savePreferences(form)
  assert.deepEqual(sent[2].body.vector, form.vectorDraft)
  form.vectorDraft = null
  await savePreferences(form)
  assert.equal(sent[3].body.vector, null)
})

const active = id => ({ character_id: id, conversation_id: 'chat-' + id, sealed_at: null })
const saved = body => ({ request_id: body.request_id, save_state: 'saved' })

test('自动朗读默认开启，重新创建播放器时保留手动关闭的选择', async t => {
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const values = new Map()
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
  } })
  t.after(() => {
    if (storage) Object.defineProperty(globalThis, 'localStorage', storage)
    else delete globalThis.localStorage
  })
  const { createPlayer } = await vite.ssrLoadModule('/src/composables/speech.ts')
  const player = createPlayer()
  assert.equal(player.auto.value, true)
  player.auto.value = false
  await Promise.resolve()
  assert.equal(createPlayer().auto.value, false)
})

test('语音忽略迟到的请求，支持暂停、继续和停止', async t => {
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: () => null, setItem() {} } })
  const audio = globalThis.Audio, fetchBefore = globalThis.fetch
  t.after(() => {
    if (storage) Object.defineProperty(globalThis, 'localStorage', storage)
    else delete globalThis.localStorage
    globalThis.Audio = audio
    globalThis.fetch = fetchBefore
  })
  const { createPlayer } = await vite.ssrLoadModule('/src/composables/speech.ts')
  const player = createPlayer()
  let starts = 0, detached = false
  globalThis.Audio = class {
    async play() { starts++ }
    pause() {}
    removeAttribute(key) { detached = key === 'src' }
  }
  const slow = Promise.withResolvers()
  globalThis.fetch = async (url, options) => {
    assert.equal(options.cache, 'no-store')
    return url.includes('/first/') ? slow.promise : new Response('second')
  }
  const late = player.play('first')
  await player.play('second')
  slow.resolve(new Response('first'))
  await late
  assert.equal(starts, 1)
  assert.equal(player.current.value, 'second')
  await player.play('second')
  assert.equal(player.state.value, 'paused')
  await player.play('second')
  assert.equal(starts, 2)
  player.stop()
  assert.equal(player.state.value, 'idle')
  assert.equal(detached, true)
})

test('流式播放在下载结束前启动，跨块还原采样，播放完最后一段才结束', async t => {
  const previous = globalThis.AudioContext
  t.after(() => { globalThis.AudioContext = previous })
  const { PcmPlayback } = await vite.ssrLoadModule('/src/composables/pcmPlayback.ts')
  const sources = []
  globalThis.AudioContext = class {
    currentTime = 0
    createGain() { return { gain: {}, connect() {} } }
    async resume() {}
    createBuffer(_, frames, rate) {
      const samples = new Float32Array(frames)
      return { duration: frames / rate, getChannelData: () => samples }
    }
    createBufferSource() {
      return { connect() {}, start(time) { sources.push({ source: this, time }) } }
    }
  }
  let ended = false
  const started = Promise.withResolvers()
  const player = new PcmPlayback(1, () => { ended = true })
  let stream
  const data = new ReadableStream({ start(controller) { stream = controller } })
  const playing = player.play(data, 24000, started.resolve)
  stream.enqueue(new Uint8Array([0, 128, 0]))
  await started.promise
  assert.equal(sources[0].source.buffer.getChannelData(0)[0], -1)
  sources[0].source.onended()
  assert.equal(ended, false)
  stream.enqueue(new Uint8Array([64]))
  stream.close()
  await playing
  assert.equal(sources[1].source.buffer.getChannelData(0)[0], 0.5)
  assert.equal(sources[1].time, sources[0].time + 1 / 24000)
  assert.equal(ended, false)
  sources[1].source.onended()
  assert.equal(ended, true)
})

test('首条消息创建对话期间允许连续输入，等待保存回执，不阻塞其他对话', async () => {
  const gate = Promise.withResolvers()
  const sent = []
  const received = []
  const queue = useMessageQueue(async id => active(id), (_, receipt) => received.push(receipt),
    async (id, body) => {
      sent.push([id, body.content])
      if (body.content === 'A') await gate.promise
      return saved(body)
    })
  queue.enqueue('one', 'A')
  queue.enqueue('one', 'B')
  queue.enqueue('two', 'C')
  await tick()
  assert.deepEqual(sent, [['chat-one', 'A'], ['chat-two', 'C']])
  assert.equal(received.length, 1)
  gate.resolve()
  await tick()
  assert.deepEqual(sent[2], ['chat-one', 'B'])
  assert.equal(queue.pendingFor('one', 'chat-one').length, 0)
})

test('建对话失败、超时和错误回执均保留队首，重试使用同一请求标识', async () => {
  let first = true
  const sent = []
  const queue = useMessageQueue(async id => {
    if (first) { first = false; throw new Error('open') }
    return active(id)
  }, () => {}, async (_, body) => {
    sent.push({ ...body })
    if (sent.length === 1) throw new Error('timeout')
    if (sent.length === 2) return { ...saved(body), request_id: 'other' }
    if (sent.length === 3) return { ...saved(body), save_state: 'committed' }
    return saved(body)
  })
  queue.enqueue('one', 'A')
  await tick()
  assert.equal(queue.pendingFor('one')[0].failure, 'open')
  queue.retry('one')
  await tick()
  queue.enqueue('one', 'B')
  await tick()
  assert.equal(sent.length, 1)
  for (let i = 0; i < 3; i++) {
    assert.ok(queue.pendingFor('one', 'chat-one')[0].failure)
    queue.retry('one', active('one'))
    await tick()
  }
  assert.deepEqual(sent.map(item => item.content), ['A', 'A', 'A', 'A', 'B'])
  assert.equal(new Set(sent.map(item => item.request_id)).size, 2)
})

test('封存冲突时整批退回草稿，不把后续消息发给新对话', async () => {
  const restored = []
  const queue = useMessageQueue(async id => active(id), assert.fail, async () => {
    throw new ApiError(409, { code: 'conversation_sealed' }, null)
  }, (item, contents) => restored.push([item.conversation_id, contents]))
  queue.enqueue('one', 'A')
  queue.enqueue('one', 'B')
  await tick()
  assert.deepEqual(restored, [['chat-one', ['A', 'B']]])
  assert.equal(queue.pendingFor('one', 'chat-one').length, 0)
})

test('手动换窗只更新窗口，原对话可以继续发送', async t => {
  const scope = effectScope()
  t.after(() => scope.stop())
  const selected = ref({ ...active('one'), current_window_id: 'old' })
  let seal = null
  let reloads = 0
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (init.method === 'GET') return Response.json({ seal })
    const body = JSON.parse(init.body)
    assert.equal(body.target, 'window')
    seal = { ...body, state:'pending' }
    return Response.json(seal, { status:202 })
  })
  const state = scope.run(() => useSeal(selected, async () => {
    reloads++
    selected.value = { ...selected.value, current_window_id:'new' }
  }, () => {}))
  await tick()
  await state.changeSeal('start','window')
  assert.equal(state.blocked.value,true)
  seal.state = 'done'
  await state.syncSeal()
  assert.equal(selected.value.conversation_id,'chat-one')
  assert.equal(selected.value.current_window_id,'new')
  assert.equal(state.blocked.value,false)
  await state.syncSeal()
  assert.equal(reloads,1)
})

test('不同语音引擎保留已有参数，情绪映射支持往返和冲突检查', async () => {
  const { voiceOptions, readEmotions } = await vite.ssrLoadModule('/src/chat/voiceOptions.ts')
  const ref = { ref_audio_path:'happy.wav',prompt_text:'你好',prompt_lang:'zh' }
  for (const [provider, config] of [
    ['gpt_sovits',{emotion_refs:{happy:ref},seed:0,temperature:0.7}],
    ['style_bert_vits2',{emotion_styles:{happy:'Joy'},auto_split:false,sdp_ratio:0}],
    ['qwen_cloud',{emotion_instructions:{happy:'开心'},optimize_instructions:false}],
  ]) {
    const rows = readEmotions(provider, config)
    assert.deepEqual(voiceOptions(provider,config,rows),config)
    assert.throws(()=>voiceOptions(provider,config,[...rows,{...rows[0],name:' Happy '}]),/重复/)
  }
  assert.throws(()=>voiceOptions('gpt_sovits',{top_k:1.5},[]),/整数/)
})

test('恢复封存、取消、重复点击以及取消时刚好完成', async t => {
  const scope = effectScope()
  t.after(() => scope.stop())
  const selected = ref(active('one'))
  let seal = { state: 'pending', request_id: 'old', target: 'conversation' }
  const writes = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.includes('chat-two')) return Response.json({ seal: null })
    if (init.method === 'GET') return Response.json({ seal })
    const body = JSON.parse(init.body)
    writes.push(body)
    if (url.endsWith('/cancel')) {
      seal.state = body.request_id === 'old' ? 'cancelled' : 'done'
      return Response.json({ cancelled: seal.state === 'cancelled' })
    }
    seal = { ...body, state: 'pending' }
    return Response.json(seal, { status: 202 })
  })
  const state = scope.run(() => useSeal(selected, async () => { selected.value = active('two') }, () => {}))
  await tick()
  assert.equal(state.blocked.value, true)
  await state.changeSeal('cancel')
  assert.equal(state.blocked.value, false)
  await Promise.all([state.changeSeal('start'), state.changeSeal('start')])
  assert.equal(writes.length, 2)
  assert.equal(writes[1].target, 'conversation')
  assert.ok(writes[1].request_id)
  await state.changeSeal('cancel')
  assert.equal(writes[2].request_id, writes[1].request_id)
  assert.equal(selected.value.conversation_id, 'chat-two')
  assert.equal(state.blocked.value, false)
})

test('摘要未启用时只限制归档，旧对话的封存结果不影响新角色', async t => {
  const scope = effectScope()
  t.after(() => scope.stop())
  const gate = Promise.withResolvers()
  const selected = ref(active('one'))
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.includes('chat-one')) {
      await gate.promise
      return Response.json({ seal: { state: 'pending' } })
    }
    return Response.json({ code: 'service_unavailable' }, { status: 503 })
  })
  const state = scope.run(() => useSeal(selected, assert.fail, assert.fail))
  selected.value = active('two')
  await tick()
  gate.resolve()
  await tick()
  assert.equal(state.unavailable.value, true)
  assert.equal(state.blocked.value, false)
})

test('跨窗口翻页复用对话游标，重复点击只请求一次，交接后刷新概览', async t => {
  const original = globalThis.EventSource
  let stream
  globalThis.EventSource = class extends EventTarget {
    constructor() { super(); stream = this }
    close() {}
  }
  const scope = effectScope()
  t.after(() => { scope.stop(); globalThis.EventSource = original })
  let pages = 0
  let handoffs = 0
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/reply')) return Response.json({ state: 'idle' })
    if (url.endsWith('/messages')) return Response.json({ items: [{ message_id: 'B' }], next_cursor: 'prev' })
    assert.equal(url, '/api/v1/conversations/chat-one/messages?cursor=prev')
    pages++
    return Response.json({ items: [{ message_id: 'A' }], next_cursor: null })
  })
  const state = scope.run(() => useMessages(ref(active('one')), assert.fail, undefined, () => handoffs++))
  await tick()
  await Promise.all([state.older(), state.older()])
  stream.dispatchEvent(new Event('handoff_ready'))
  await new Promise(resolve => setTimeout(resolve, 220))
  assert.equal(handoffs, 1)
  assert.equal(pages, 1)
  assert.deepEqual(state.messages.value.map(item => item.message_id), ['A', 'B'])
  assert.equal(state.messageCursor.value, null)
})

test('迟到的创建结果不能切回旧角色，归档记录不会成为当前对话', async t => {
  const character = ref({ character_id: 'one' })
  const state = useConversations(character)
  const gate = Promise.withResolvers()
  const paths = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    paths.push(url)
    if (init.method === 'POST') {
      assert.deepEqual(JSON.parse(init.body), { character_id: 'one' })
      await gate.promise
      return Response.json({ conversation_id: 'chat-one' })
    }
    if (url.includes('?')) return Response.json({ items: [{ ...active('two'), sealed_at: '2026-01-01' }] })
    return Response.json(active('one'))
  })
  const opening = state.ensureActive('one')
  assert.equal(opening, state.ensureActive('one'))
  character.value = { character_id: 'two' }
  state.resetList()
  await state.loadList()
  gate.resolve()
  assert.equal((await opening).conversation_id, 'chat-one')
  assert.equal(state.selected.value, undefined)
  assert.equal(state.visible.value.length, 0)
  state.filter.value = 'archived'
  assert.equal(state.visible.value.length, 1)
  assert.equal(paths[1], '/api/v1/conversations?character_id=two')
})

test('向导先保存姿势再逐张上传，校验失败不能提交', async t => {
  const state = useCharacterWizard(assert.fail)
  const writes = []
  const draft = { draft_id: 'd', backgrounds: [], expressions: [], poses: { standing: '站姿' } }
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.endsWith('/schema')) return Response.json({ steps: [{ id: 'basic' }, { id: 'review' }] })
    if (url.endsWith('/drafts')) return Response.json(init.method === 'GET' ? [] : draft)
    if (url.endsWith('/check')) return Response.json({ ok: false, issues: [] })
    if (init.method === 'PATCH') {
      Object.assign(draft, JSON.parse(init.body))
      writes.push(draft.poses.sit, draft.outfits.coat, draft.pose_outfits.sit)
    } else if (url.endsWith('/assets')) {
      writes.push(init.body.get('pose_id'))
      draft.expressions.push({ asset_id: init.body.get('file').name, pose_id: 'sit' })
    } else assert.fail(url)
    return Response.json(draft)
  })
  await state.load()
  await state.open()
  state.draft.value.outfits = { default: '默认', coat: '外套' }
  state.draft.value.pose_outfits = { standing: 'default', sit: 'coat' }
  state.draft.value.poses.sit = '坐姿'
  await state.upload('expression', ['a','b'].map(name => new File(['png'], name, {type:'image/png'})), 'sit')
  assert.deepEqual(writes, ['坐姿','外套','coat','sit','sit'])
  assert.equal(state.draft.value.expressions.length, 2)
  await state.go(1)
  assert.equal(state.review.value.ok, false)
  assert.equal(state.commit(), undefined)
})

test('角色名称映射为立绘 ID，不存在的组合回退到所选服装默认值', () => {
  const normal = { outfit_id: 'coat', pose_id: 'p', expression_id: 'n' }
  const smile = { ...normal, expression_id: 's' }
  const assets = {
    poses: [{ option_id: 'p', name: '站立' }],
    expressions: [{ option_id: 's', name: '笑' }],
    outfits: [{ outfit_id: 'coat', default_pose_id: 'p', default_expression_id: 'n' }],
    assets: [normal, smile],
  }
  assert.equal(resolveSprite(assets, 'coat', { pose_name: '站立', expression_name: '笑' }), smile)
  assert.equal(resolveSprite(assets, 'coat', { expression_name: '未知' }), normal)
  const sitting = { ...smile, pose_id: 'sit' }
  assets.poses.push({ option_id: 'sit', name: '坐姿' })
  assets.assets.push(sitting)
  assert.equal(resolveSprite(assets, 'coat', { pose_name: '坐姿', expression_name: '未知' }), sitting)
})

test('切换对话关闭旧事件流，迟到的消息页不覆盖当前记录', async t => {
  const pending = Promise.withResolvers()
  const streams = []
  const previous = globalThis.EventSource
  globalThis.EventSource = class extends EventTarget {
    constructor(url) { super(); this.url = url; streams.push(this) }
    close() { this.closed = true }
  }
  const scope = effectScope()
  t.after(() => { scope.stop(); globalThis.EventSource = previous })
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.includes('chat-one')) await pending.promise
    if (url.endsWith('/reply')) return Response.json({ job_id: url })
    return Response.json({ items: [{ message_id: url }], next_cursor: null })
  })
  const selected = ref(active('one'))
  const state = scope.run(() => useMessages(selected, assert.fail))
  selected.value = active('two')
  await tick()
  pending.resolve()
  await tick()
  assert.equal(state.reply.value.job_id, '/api/v1/conversations/chat-two/reply')
  assert.equal(streams[0].closed, true)
  assert.equal(streams[1].url, '/api/v1/conversations/chat-two/events/stream')
  assert.equal(state.messages.value[0].message_id, '/api/v1/conversations/chat-two/messages')
})

test('取消和重试锁定当前任务，断线重连后补读最终回复', async t => {
  const original = globalThis.EventSource
  let stream
  globalThis.EventSource = class extends EventTarget {
    static CLOSED = 2
    constructor() { super(); stream = this }
    close() {}
  }
  const scope = effectScope()
  t.after(() => { scope.stop(); globalThis.EventSource = original })
  const actions = []
  let phase = 'running'
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (init.method === 'POST') {
      actions.push(url.split('/').pop())
      phase = url.includes('/cancel') ? 'cancelled' : 'running'
      return Response.json({ retried: phase === 'running' })
    }
    if (url.endsWith('/reply')) return Response.json({
      state: phase, job_id: phase === 'idle' ? null : 'job1', dispatcher_enabled: true,
      can_cancel: phase === 'running', can_retry: ['failed', 'cancelled'].includes(phase),
    })
    return Response.json({ items: phase === 'idle' ? [{ message_id: 'done' }] : [], next_cursor: null })
  })
  const retries = []
  const state = scope.run(() => useMessages(ref(active('one')), assert.fail, item => retries.push(item.conversation_id)))
  await tick()
  await Promise.all([state.changeReply('cancel'), state.changeReply('cancel')])
  assert.equal(state.reply.value.state, 'cancelled')
  await state.changeReply('retry')
  phase = 'failed'
  stream.dispatchEvent(new Event('reply_failed'))
  await new Promise(resolve => setTimeout(resolve, 200))
  assert.equal(state.reply.value.state, 'failed')
  await state.changeReply('retry')
  assert.deepEqual(actions, ['cancel?job_id=job1', 'retry?job_id=job1', 'retry?job_id=job1'])
  assert.deepEqual(retries, ['chat-one', 'chat-one'])
  const closed = stream
  stream.readyState = EventSource.CLOSED
  stream.onerror()
  assert.equal(state.disconnected.value, true)
  phase = 'idle'
  await new Promise(resolve => setTimeout(resolve, 2100))
  assert.notEqual(stream, closed)
  assert.equal(state.messages.value[0].message_id, 'done')
  stream.onopen()
  await new Promise(resolve => setTimeout(resolve, 200))
  assert.equal(state.disconnected.value, false)
  assert.equal(state.reply.value.state, 'idle')
  assert.equal(state.messages.value[0].message_id, 'done')
})

test('HTTP 层处理路径编码、表单、音频、204、错误码及取消', async t => {
  const calls = []
  const responses = [
    Response.json({}), Response.json({}),
    new Response(null, { status: 204, headers: { 'X-TTS-Skip-Reason': 'disabled' } }),
    new Response('audio', { headers: { 'X-TTS-Cache-Hit': 'true' } }),
    new Response(null, { status: 204 }),
    Response.json({ code: 'conflict', detail: '重复提交' }, { status: 409, headers: { 'X-Request-ID': 'r' } }),
  ]
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([url, init])
    init.signal.throwIfAborted()
    return responses.shift()
  })
  assert.equal(queryString({ after: 0 }), '?after=0')
  await listMessages('a b', { window_id: 'w 1', cursor: 'older' })
  assert.equal(calls[0][0], '/api/v1/conversations/a%20b/messages?window_id=w+1&cursor=older')
  await uploadDraftAsset('d', 'background', new File(['test'], 'test.png'))
  assert.equal(calls[1][1].headers, undefined)
  assert.equal(calls[1][1].body.get('kind'), 'background')
  assert.equal((await getAudio('m')).skipReason, 'disabled')
  const audio = await getAudio('m')
  assert.equal(audio.cacheHit, true)
  assert.equal(await audio.blob.text(), 'audio')
  assert.equal(await request('/empty'), undefined)
  await assert.rejects(request('/bad'), error => error instanceof ApiError && error.status === 409 &&
    error.requestId === 'r' && error.code === 'conflict' && error.message === '重复提交')
  await assert.rejects(request('/abort', { signal: AbortSignal.abort() }), { name: 'AbortError' })
})

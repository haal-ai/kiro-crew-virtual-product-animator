import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

test('app token can reach the dictation and wording endpoints', () => {
  const manifest = JSON.parse(fs.readFileSync(new URL('../app.json', import.meta.url), 'utf8'))
  assert.ok(manifest.permissions.api.includes('/api/stt/transcribe'))
  assert.ok(manifest.permissions.api.includes('/api/optimizer/optimize'))
})

// Run the actual bundle, without installing React or a browser toolchain.
const source = process.env.PROSE_SOURCE ? fs.readFileSync(process.env.PROSE_SOURCE, 'utf8') : fs.readFileSync(new URL('../ui/index.mjs', import.meta.url), 'utf8')
function load(overrides = {}) {
  const sandbox = { ...overrides }
  vm.runInNewContext(source.replace(/^import .*$/gm, '').replace('export default ', '') + '\nglobalThis.exports = { createProseTools: typeof createProseTools === "undefined" ? null : createProseTools, ProseEditor: typeof ProseEditor === "undefined" ? null : ProseEditor, ReviewPage, ChannelsPage };', sandbox)
  return sandbox.exports
}
function harness(value = 'original') {
  let current = value, state, calls = [], tracksStopped = 0, recorder
  const timers = new Map()
  let timerId = 0
  const env = {
    AbortController, Blob, FormData,
    setTimeout: fn => { timers.set(++timerId, fn); return timerId },
    clearTimeout: id => timers.delete(id),
    navigator: { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => tracksStopped++ }] }) } },
    MediaRecorder: class {
      static isTypeSupported(t) { return t === 'audio/mp4' }
      constructor() { recorder = this; this.state = 'inactive'; this.mimeType = 'audio/mp4' }
      start() { this.state = 'recording' }
      stop() { this.state = 'inactive'; this.ondataavailable({ data: new Blob(['voice']) }); this.stopped = this.onstop() }
    },
    fetch: async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({ text: 'spoken text', changed: true, optimized: 'Improved text' }) } },
  }
  const tools = load().createProseTools({ getValue: () => current, onChange: text => { current = text }, onState: s => { state = s }, label: 'body', env })
  return { tools, env, timers, calls, edit: text => { current = text }, get value() { return current }, get state() { return state }, get recorder() { return recorder }, get tracksStopped() { return tracksStopped } }
}

test('typed text improves directly through host optimizer without saving', async () => {
  const h = harness(); await h.tools.improve()
  assert.equal(h.value, 'Improved text')
  assert.deepEqual(h.calls.map(c => c.url), ['/api/optimizer/optimize'])
  assert.equal(JSON.parse(h.calls[0].options.body).prompt, 'original')
  assert.equal(h.state.improving, false)
  h.tools.dispose()
})
test('empty text never requests improvement', async () => {
  const h = harness('  '); await h.tools.improve(); assert.equal(h.calls.length, 0)
})
test('HTTP, network, malformed and empty responses preserve text', async () => {
  for (const fetch of [async () => ({ ok: false, status: 503, json: async () => ({}) }), async () => { throw Error('offline') }, async () => ({ ok: true, json: async () => { throw Error('JSON') } }), async () => ({ ok: true, json: async () => ({ changed: true, optimized: ' ' }) }), async () => ({ ok: true, json: async () => ({ changed: false }) })]) {
    const h = harness(); h.env.fetch = fetch; await h.tools.improve()
    assert.equal(h.value, 'original'); assert.equal(h.state.improving, false)
  }
})
test('late improvement preserves newer edits and never updates an unmounted field', async () => {
  for (const unmount of [false, true]) {
    const h = harness(); let resolve
    h.env.fetch = () => new Promise(r => { resolve = r })
    const pending = h.tools.improve()
    if (unmount) h.tools.dispose(); else h.edit('newer text')
    resolve({ ok: true, json: async () => ({ changed: true, optimized: 'late replacement' }) })
    await pending; assert.equal(h.value, unmount ? 'original' : 'newer text')
  }
})
test('literal links, IDs, paths, code and numbers cannot be removed by improvement', async () => {
  for (const value of ['See https://example.org/a', 'Fix APP-123', 'Read /repo/file.md', 'Use `some_id`', 'Limit is 42']) {
    const h = harness(value); await h.tools.improve(); assert.equal(h.value, value)
  }
})
test('dictation appends to latest typed text and stops microphone', async () => {
  const h = harness(); await h.tools.dictate(); assert.equal(h.state.voice, 'recording')
  h.edit('edited while recording'); h.tools.stop(); await h.recorder.stopped
  assert.equal(h.value, 'edited while recording spoken text')
  assert.equal(h.tracksStopped, 1); assert.equal(h.state.voice, 'idle')
  assert.deepEqual(h.calls.map(c => c.url), ['/api/stt/transcribe'])
  assert.equal(h.calls[0].options.body.get('audio').name, 'dictation.mp4')
})
test('permission denial and unsupported recording leave typing intact', async () => {
  const h = harness(); h.env.navigator.mediaDevices.getUserMedia = async () => { throw { name: 'NotAllowedError' } }
  await h.tools.dictate(); assert.match(h.state.note, /permission denied/); assert.equal(h.value, 'original')
  delete h.env.MediaRecorder; await h.tools.dictate(); assert.match(h.state.note, /system dictation/)
})
test('transcription failure and empty recognition preserve text', async () => {
  for (const fetch of [async () => { throw Error('offline') }, async () => ({ ok: true, json: async () => ({ text: '' }) })]) {
    const h = harness(); h.env.fetch = fetch; await h.tools.dictate(); h.tools.stop(); await h.recorder.stopped
    assert.equal(h.value, 'original'); assert.equal(h.tracksStopped, 1); assert.equal(h.state.voice, 'idle')
  }
})
test('cancel discards recording; pending microphone permission is cleaned after unmount', async () => {
  const h = harness(); await h.tools.dictate(); const recorder = h.recorder
  h.tools.cancel(); await recorder.stopped
  assert.equal(h.calls.length, 0); assert.equal(h.tracksStopped, 1)
  let resolve
  h.env.navigator.mediaDevices.getUserMedia = () => new Promise(r => { resolve = r })
  const pending = h.tools.dictate(); h.tools.dispose()
  resolve({ getTracks: () => [{ stop: () => h.edit('released') }] }); await pending
  assert.equal(h.value, 'released'); assert.equal(h.calls.length, 0)
})
test('recording auto-stops at the bounded timer; construction failure releases microphone', async () => {
  const h = harness(); await h.tools.dictate(); [...h.timers.values()][0](); await h.recorder.stopped
  assert.equal(h.tracksStopped, 1); assert.equal(h.state.voice, 'idle')
  h.env.MediaRecorder = class { constructor() { throw Error('unsupported codec') } }
  await h.tools.dictate(); assert.equal(h.tracksStopped, 2); assert.equal(h.state.voice, 'idle')
})
test('only one editor records at a time', async () => {
  // Both controllers must share one loaded module to share recording ownership.
  const h = harness(), second = harness(); const create = load().createProseTools
  const a = create({ getValue: () => '', onChange() {}, onState() {}, label: 'a', env: h.env })
  const b = create({ getValue: () => '', onChange() {}, onState() {}, label: 'b', env: second.env })
  await a.dictate(); await b.dictate(); assert.equal(h.tracksStopped, 1)
  a.dispose(); b.dispose()
})
test('prose controls have exact text labels, non-submit buttons and unsupported fallback', () => {
  for (const voice of ['idle', 'recording', 'transcribing']) {
    const jsx = (type, props) => ({ type, props })
    const ui = load({ useState: () => [{ voice, improving: false, note: '' }, () => {}], useRef: () => ({}), useEffect() {}, _jsx: jsx, _jsxs: jsx })
    const tree = ui.ProseEditor({ label: 'body', value: 'typed', onChange() {} })
    const controls = tree.props.children[1].props.children
    assert.equal(controls[0].props.children, voice === 'recording' ? 'Stop dictation' : 'Dictate')
    assert.equal(controls[1].props.children, 'Improve wording')
    for (const button of controls) assert.equal(button.props.type, 'button')
    assert.match(tree.props.children[2].props.children, /system dictation/)
  }
})

// A regression at the user-facing page boundary, also runnable on the base bundle.
test('review page exposes all three prose fields and retains the AI rewrite action', () => {
  let stateIndex = 0
  const values = [[{ id: 1, headline: 'Draft', body: 'Text', warnings: [], deliveries: [], status: 'draft' }], 'draft', 1, { headline: 'Draft', body: 'Text' }, '', null, '', false]
  const jsx = (type, props) => ({ type, props })
  const ui = load({ useState: () => [values[stateIndex++], () => {}], useEffect() {}, useCallback: fn => fn, _jsx: jsx, _jsxs: jsx })
  const tree = ui.ReviewPage({})
  const fields = [], buttons = []
  function visit(node) {
    if (Array.isArray(node)) return node.forEach(visit)
    if (!node || !node.props) return
    if (typeof node.type === 'function' && node.type.name === 'ProseEditor') fields.push(node.props.label)
    if (node.type === 'button') buttons.push(node.props.children)
    visit(node.props.children)
  }
  visit(tree)
  assert.deepEqual(fields, ['headline', 'body', 'rewrite instruction'])
  assert.ok(buttons.includes('AI rewrite'))
})

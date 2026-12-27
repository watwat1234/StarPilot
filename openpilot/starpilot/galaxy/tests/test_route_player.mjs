import assert from 'node:assert/strict'

process.env.TZ = 'America/Los_Angeles'
globalThis.Element = class {}
globalThis.HTMLButtonElement = class extends Element {}
const { RoutePlayer, timeOf } = await import('../web/js/route-player.js')
const { RouteTimeline, routeClock } = await import('../web/js/route-timeline.js')
const { RouteWorkspace } = await import('../web/js/route-workspace.js')

const route = '00000042--abcdef1234'
const row = (number, start, duration = 60, extra = {}) => ({ segment: `${route}--${number}`, number, start, duration, ...extra })
const flush = () => new Promise(resolve => setImmediate(resolve))
const realFetch = globalThis.fetch
const reply = (status, body) => ({ ok: status === 200, status, json: async () => body })

// A component without Vue: data, methods and computed getters on one object; emitted events are recorded.
function mount(component, props) {
  const self = { ...props, $refs: {}, events: [] }
  Object.assign(self, component.data.call(self))
  for (const [name, method] of Object.entries(component.methods)) self[name] = method.bind(self)
  for (const [name, get] of Object.entries(component.computed)) Object.defineProperty(self, name, { get: () => get.call(self) })
  self.$emit = (name, value) => self.events.push([name, value])
  return self
}

// Clock: 14:08:36 PDT; segments 0, 1 and, after an aged-out gap, 5 back to back in the playlist.
{
  const segments = [row(0, 0), row(1, 60), row(5, 120, 30)]
  const started = Date.UTC(2026, 9, 1, 21, 8, 36) / 1000
  assert.deepEqual([0, 59.9, 60, 130].map(t => routeClock(t, segments, [[0, started]])),
    ['14:08:36 – 0', '14:09:35 – 0', '14:09:36 – 1', '14:13:46 – 5'])
  assert.equal(routeClock(130, segments, [[0, started], [5, started + 400]]), '14:15:26 – 5', "a minute's own start wins")
  assert.equal(routeClock(0, segments, [[1, started]]), '14:07:36 – 0', 'counts back from the nearest known minute')
  assert.deepEqual([routeClock(130, segments), routeClock(75, [])], ['5:10 – 5', '1:15'])
}

// Stops of 10 s or more are drawn as not engaged, joined across consecutive minutes only; alerts and unknown states.
{
  const green = '#178644', aol = '#173349', dark = '#211b3a', orange = '#da6f25'
  const colors = (segments, spans) => {
    const timeline = mount(RouteTimeline, { segments, time: 0, routeStart: null, unauthorized() {} })
    timeline.info = Object.fromEntries(Object.entries(spans).map(([number, value]) => [`${route}--${number}`, { spans: value }]))
    return timeline.bars.map(bar => bar.color)
  }
  assert.deepEqual(colors([row(0, 0), row(1, 60)], {
    0: [[0, 10, 'engaged', 0, false], [10, 19, 'engaged', 0, true], [19, 50, 'aol', 0, false], [50, 54, 'aol', 0, false],
      [54, 56, 'aol', 0, true], [56, 59.9, 'engaged', 1, true]],
    1: [[0, 6, 'engaged', 0, true], [6, 30, 'engaged', 0], [30, 59.9, 'newState', 0, false]],
  }), [green, green, aol, aol, dark, orange, dark, green, dark])
  assert.deepEqual(colors([row(1, 0), row(5, 60, 61), row(6, 121)], {
    1: [[0, 54, 'engaged', 0, false], [54, 59.9, 'engaged', 0, true]],
    5: [[0, 6, 'engaged', 0, true], [6, 55, 'engaged', 0, false], [55, 59, 'engaged', 0, true]],
    6: [[0, 6, 'engaged', 0, true], [6, 59.9, 'engaged', 0, false]],
  }), [green, green, green, green, dark, dark, green])
}

// Timeline requests: cached minutes are not asked for, the rest one by one from the playing minute outward.
try {
  const asked = []
  let pending = 0, revoked = 0
  const answers = { 2: [503, { code: 'preparing' }], 0: [404, {}] }
  globalThis.fetch = async url => {
    assert.equal(++pending, 1, 'one request at a time')
    await flush()
    pending--
    const number = Number(/--(\d+)\/timeline\/timeline\.json$/.exec(url)[1])
    asked.push(number)
    const answer = answers[number]
    delete answers[number]
    return reply(...(answer || [200, { spans: [], thumbnailAt: 1, startedAt: number === 3 ? 1000 : null }]))
  }
  const segments = [row(0, 0), row(1, 60, 60, { timeline: { spans: [], thumbnailAt: null, startedAt: null } }), row(2, 120), row(3, 180)]
  const timeline = mount(RouteTimeline, { segments, time: 130, routeStart: 940, unauthorized() { revoked++ } })
  assert.deepEqual(timeline.starts, [[0, 940]])
  const realTimeout = globalThis.setTimeout
  const waits = []
  globalThis.setTimeout = (fn, ms) => { if (ms === 3000 || ms === 60000) { waits.push(ms); return realTimeout(fn, 0) } return realTimeout(fn, ms) }
  timeline.load()
  timeline.load()
  for (let i = 0; i < 60 && timeline.fetching; i++) await new Promise(resolve => realTimeout(resolve, 1))
  assert.deepEqual(asked, [2, 2, 3, 0])
  assert.deepEqual(waits, [3000])
  assert.equal(timeline.info[`${route}--0`], null, 'a minute without a log stays empty and is not asked for again')
  assert.deepEqual(timeline.starts, [[3, 1000]])
  assert.match(timeline.tiles[2].src, /^\.\/api\/recordings\/playback\/segment\/00000042--abcdef1234--2\/timeline\/thumbnail\.jpg$/)
  assert.equal(timeline.thumbnailAt(70), null)

  // Onroad: a note and a slow retry. A lost session stops it.
  timeline.info = {}
  let calls = 0
  globalThis.fetch = async () => ++calls === 1 ? reply(503, { code: 'onroad' }) : reply(401, {})
  globalThis.setTimeout = (fn, ms) => {
    if (ms !== 60000) return realTimeout(fn, ms)
    assert.equal(timeline.onroad, true)
    return realTimeout(fn, 0)
  }
  await timeline.fetchSegments()
  assert.equal(calls, 2)
  assert.equal(revoked, 1)
  globalThis.setTimeout = realTimeout
} finally { globalThis.fetch = realFetch }

// Dragging: only the pointer that started it counts, and it seeks on release.
{
  const timeline = mount(RouteTimeline, { segments: [row(0, 0), row(1, 60, 40)], time: 0, routeStart: null, unauthorized() {} })
  timeline.$refs.track = { getBoundingClientRect: () => ({ left: 0, width: 100 }), setPointerCapture() {} }
  const at = (clientX, pointerId = 1, pointerType = 'touch') => ({ clientX, pointerId, pointerType, button: 0 })
  timeline.onPointerDown(at(10))
  timeline.onPointerDown(at(90, 2))
  timeline.onPointerMove(at(80, 2))
  assert.equal(timeline.dragTime, 10)
  timeline.onPointerMove(at(50))
  timeline.onPointerUp(at(80, 2))
  assert.deepEqual(timeline.events, [])
  timeline.onPointerUp(at(150))
  assert.deepEqual(timeline.events, [['seek', 100]])
  assert.equal(timeline.hoverTime, null, 'touch has no hover')
}

// A position is a segment number and offset: another camera's playlist can start elsewhere or miss that segment.
{
  const segments = [row(2, 0), row(4, 60, 20)]
  assert.equal(timeOf({ number: 4, offset: 5 }, segments), 65)
  assert.equal(timeOf({ number: 3, offset: 5 }, segments), 60)
  assert.equal(timeOf({ number: 9, offset: 5 }, segments), 60)
  assert.ok(timeOf({ number: 4, offset: 60 }, segments) < 80)
  assert.equal(timeOf(null, segments), 0)
}

// The player, on native HLS (no Media Source Extensions here).
const realWindow = globalThis.window
globalThis.window = {}
try {
  const files = (...cameras) => Object.fromEntries(['fcamera', 'dcamera', 'ecamera', 'qcamera'].map(camera => [camera, cameras.includes(camera)]))
  const saved = [{ number: 0, files: files('qcamera', 'fcamera') }, { number: 1, files: files('qcamera') }, { number: 2, files: files('qcamera', 'fcamera', 'ecamera') }]
  let hevc = true, revoked = 0
  const video = { paused: true, currentTime: 0, src: '', canPlayType: type => hevc || !type.includes('hvc1') ? 'maybe' : '',
    play() { this.paused = false; return Promise.resolve() }, pause() { this.paused = true }, removeAttribute() { this.src = '' }, load() { this.currentTime = 0 } }
  const indexes = { qcamera: [row(0, 0), row(1, 60), row(2, 120)], fcamera: [row(0, 0), row(2, 60)], ecamera: [row(2, 0)] }
  let status = 200
  globalThis.fetch = async url => {
    const camera = /playback\/00000042--abcdef1234\/(\w+)\.json$/.exec(url)[1]
    return reply(status, { segments: indexes[camera] })
  }
  const player = mount(RoutePlayer, { routeId: route, camera: 'qcamera', segment: 1, saved, routeStart: null, unauthorized() { revoked++ } })
  player.$refs.video = video
  const select = number => { player.segment = number; RoutePlayer.watch.segment.call(player, number) }
  const change = camera => { player.camera = camera; RoutePlayer.watch.source.call(player) }
  const arrive = () => { player.onMetadata(); player.onSeeked() }

  RoutePlayer.mounted.call(player)
  await flush(); await flush()
  assert.equal(video.src, `./api/recordings/playback/${route}/qcamera.m3u8`)
  assert.equal(player.playing, 1, 'opens at the selected segment')
  player.live = true
  video.currentTime = 0
  player.onTimeUpdate()
  assert.equal(player.playing, 1, 'time 0 of a video still on its way is not the playing time')
  arrive()
  assert.equal(video.currentTime, 60)

  video.currentTime = 135
  player.onTimeUpdate()
  assert.equal(player.playing, 2)
  RoutePlayer.watch.playing.call(player, 2)
  assert.deepEqual(player.events.pop(), ['segment', 2])
  select(2)
  assert.equal(video.currentTime, 135, 'the page following playback does not seek')

  // Same point after a camera switch, and paused stays paused.
  video.pause()
  change('fcamera')
  await flush(); await flush()
  arrive()
  assert.equal(video.currentTime, 75)
  assert.equal(video.paused, true)

  // A segment this camera lacks: a notice, playback stays; the next camera that has it goes there.
  select(1)
  assert.match(player.notice, /not saved for segment 1/)
  assert.equal(video.currentTime, 75)
  change('qcamera')
  await flush(); await flush()
  arrive()
  assert.equal(video.currentTime, 60)
  assert.equal(player.notice, '')

  // Seeking during a switch wins over the old point.
  change('fcamera')
  select(2)
  await flush(); await flush()
  arrive()
  assert.equal(video.currentTime, 60)

  // Undecodable road video falls back to quick at the same point; other cameras say so.
  hevc = false
  video.currentTime = 70
  player.onTimeUpdate()
  player.onVideoError()
  assert.deepEqual(player.events.pop(), ['camera', 'qcamera'])
  change('qcamera')
  await flush(); await flush()
  arrive()
  assert.equal(video.currentTime, 130)
  assert.match(player.notice, /quick video instead/)
  change('ecamera')
  assert.match(player.error, /cannot play full-quality video/)
  assert.equal(player.events.length, 0)

  // Failures: a notice that keeps the point, and a lost session leaves the page.
  hevc = true
  change('qcamera')
  await flush(); await flush()
  arrive()
  status = 404
  player.attach(player.position())
  await flush(); await flush()
  assert.match(player.error, /No playable video/)
  status = 200
  player.attach(player.position())
  await flush(); await flush()
  arrive()
  assert.equal(video.currentTime, 130)
  assert.equal(player.error, '')
  status = 401
  player.attach(player.position())
  await flush(); await flush()
  assert.equal(revoked, 1)

  // hls.js: one recovery from a media error, which goes on playing at the same point; then quick video, or an error.
  class FakeHls {
    static Events = { ERROR: 'error' }
    static ErrorTypes = { MEDIA_ERROR: 'media' }
    constructor(config) { this.config = config; this.calls = [] }
    on(_event, handler) { this.report = data => handler('error', data) }
    loadSource(url) { this.calls.push(url) }
    attachMedia(element) { assert.equal(element, video) }
    recoverMediaError() { this.calls.push('recover'); video.paused = true }
    destroy() { this.calls.push('destroy') }
  }
  const mediaError = { fatal: true, type: 'media' }
  const attachFake = async camera => {
    status = 200
    change(camera)
    await flush(); await flush()
    arrive()
    player.attachHls(FakeHls, 'list.m3u8', 60)
    player.events.length = 0
    return player.hls
  }
  let hls = await attachFake('fcamera')
  assert.deepEqual(hls.config, { startPosition: 60, enableWorker: false }, "Galaxy's content policy has no worker-src")
  video.paused = false
  hls.report({ ...mediaError, fatal: false })
  assert.deepEqual(hls.calls, ['list.m3u8'])
  hls.report(mediaError)
  assert.deepEqual(hls.calls, ['list.m3u8', 'recover'])
  assert.equal(video.paused, false, 'recovery goes on playing')
  hls.report(mediaError)
  assert.deepEqual(hls.calls, ['list.m3u8', 'recover', 'destroy'])
  assert.deepEqual(player.events, [['camera', 'qcamera']])
  hls = await attachFake('qcamera')
  video.pause()
  hls.report(mediaError)
  assert.equal(video.paused, true, 'recovery does not start a paused video')
  hls.report({ fatal: true, type: 'network', response: { code: 503 } })
  assert.match(player.error, /Could not play/)
  hls = await attachFake('ecamera')
  RoutePlayer.beforeUnmount.call(player)
  assert.equal(hls.calls.at(-1), 'destroy')
  assert.equal(player.hls, null)

  // Speeds outside the list (the browser's own menu) step to the nearest listed one.
  player.rate = 1.5
  player.stepRate(1)
  assert.equal(player.rate, 2)
  player.rate = 0.1
  player.stepRate(-1)
  assert.equal(player.rate, 0.1)
} finally { globalThis.fetch = realFetch; globalThis.window = realWindow }

assert.match(RouteWorkspace.template, /<RoutePlayer v-else-if="viewMode === 'footage' && !remote" ref="footage"/)
assert.match(RouteWorkspace.template, /<CameraViewer v-else-if="viewMode === 'footage'" ref="footage"/)

// Remote footage plays one segment at a time: at its end, move to the next segment that has the chosen camera.
{
  assert.match(RouteWorkspace.template, /<CameraViewer [^>]*@ended="nextFootage"/)
  const files = [{ qcamera: true, fcamera: true }, { qcamera: true }, { qcamera: true, fcamera: true }, { qcamera: true }]
  const workspace = mount(RouteWorkspace, { routeId: route, remote: true, initialMode: 'footage' })
  workspace.route = { segments: files.map((files, number) => ({ number, files })) }
  workspace.segmentNumber = 0
  workspace.camera = 'fcamera'
  workspace.nextFootage()
  await flush()
  assert.equal(workspace.segmentNumber, 2, 'skips a segment without this camera')
  workspace.nextFootage()
  await flush()
  assert.equal(workspace.segmentNumber, 2, 'stops when no later segment has this camera')
  workspace.camera = 'qcamera'
  workspace.nextFootage()
  await flush()
  assert.equal(workspace.segmentNumber, 3)
}
assert.equal(typeof RoutePlayer.methods.pause, 'function', 'deleting videos pauses the player first')
console.log('Route player: clock, stops, timeline requests, drags, switches, fallback and failures passed')

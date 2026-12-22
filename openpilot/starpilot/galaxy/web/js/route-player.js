// Whole-route player: plays one camera of a route as one HLS stream with a single seekable timeline. The quick video
// is the road camera's qcamera.ts; the others are the raw HEVC, remuxed per segment to fMP4 on the device.
// Uses the vendored hls.js (loaded on first use) wherever Media Source Extensions exist, so every browser gets the
// same playback and error handling; the browser's native HLS player is only the fallback (e.g. older iPhones).
// The route timeline (engagement and thumbnails) sits under the video and seeks it; a control bar (±10 s, time of day
// and segment, speed, fullscreen) sits next to the browser's own controls (play, volume, buffering, picture in
// picture), which stay on the video; the native fullscreen button is hidden because ours takes the whole player.
import { GxIconButton } from "./icon-button.js"
import { GxNotice } from "./notice.js"
import { GalaxySelect } from "./galaxy-select.js"
import { requestJson } from "./startup.js"
import { LEGEND, RouteTimeline, playbackUrl, routeClock, segmentAt } from "./route-timeline.js"

const HLS_MIME = "application/vnd.apple.mpegurl"
const HEVC_MIME = 'video/mp4; codecs="hvc1.1.6.L150.B0"'
const QUICK = "qcamera"
const SPEEDS = [0.1, 0.25, 0.5, 1, 2, 4, 8]
const SKIP_SECONDS = 10
const INDEX_TIMEOUT_MS = 20000
const ARRIVED_SECONDS = 0.5

let hlsModule = null
function loadHls() {
  hlsModule ||= import("../vendor/hls.js/hls.light-1.7.3.min.js").then(module => module.default).catch(error => {
    hlsModule = null
    throw error
  })
  return hlsModule
}

const accessLost = error => error.status === 401 || ["setup_required", "access_unavailable"].includes(error.code)
const typing = target => target instanceof Element && !!target.closest("input, select, textarea, dialog, [contenteditable]")

// Where a {number, offset} position is in this camera's playlist. Cameras can have different segments: a missing one
// gives the start of the next saved segment, or of the last when there is none.
export function timeOf(position, segments) {
  if (!position || !segments.length) return 0
  const exact = segments.find(segment => segment.number === position.number)
  if (exact) return exact.start + Math.min(position.offset, Math.max(0, exact.duration - 0.1))
  return (segments.find(segment => segment.number > position.number) || segments.at(-1)).start
}

// Its own component so the player's per-tick re-render (time changes on every timeupdate) doesn't touch an open menu.
const SpeedSelect = {
  name: "SpeedSelect",
  components: { GalaxySelect },
  props: { rate: { type: Number, required: true } },
  emits: ["change"],
  computed: {
    // The browser's own controls can pick a speed that is not in the list.
    speeds() { return SPEEDS.includes(this.rate) ? SPEEDS : [...SPEEDS, this.rate].sort((a, b) => a - b) },
  },
  template: `<GalaxySelect class="gx-route-player__speed" aria-label="Playback speed" :value="String(rate)" @change="$emit('change', Number($event.target.value))">
    <option v-for="speed in speeds" :key="speed" :value="String(speed)">{{ speed }}×</option></GalaxySelect>`,
}

export const RoutePlayer = {
  name: "RoutePlayer",
  components: { GxIconButton, GxNotice, RouteTimeline, SpeedSelect },
  props: {
    routeId: { type: String, required: true },
    camera: { type: String, required: true },
    // The page's selected segment number. The player reports the playing one, so the two stay in step.
    segment: { type: Number, default: null },
    // The page's segments: the stream is reloaded when the camera's saved ones change (videos deleted).
    saved: { type: Array, required: true },
    routeStart: { type: Number, default: null },
    unauthorized: { type: Function, required: true },
  },
  emits: ["segment", "camera"],
  data: () => ({ time: 0, segments: [], starts: [], rate: 1, error: "", notice: "", legend: LEGEND }),
  computed: {
    source() { return [this.camera, ...this.saved.filter(segment => segment.files[this.camera]).map(segment => segment.number)].join(" ") },
    total() {
      const last = this.segments.at(-1)
      return last ? last.start + last.duration : 0
    },
    playing() { return segmentAt(this.time, this.segments)?.number ?? null },
    clockText() { return routeClock(this.time, this.segments, this.starts) },
    knownStart() { return this.saved[0]?.number === 0 ? this.routeStart : null },
  },
  watch: {
    source() {
      // The notice about falling back to quick video outlives the switch it announces.
      if (this.camera !== this.fallback) this.notice = ""
      this.fallback = null
      // A segment picked while the last camera did not have it is where the page is; go there.
      const waiting = !this.target && this.segment !== null && this.segment !== this.playing
      this.attach(waiting ? { number: this.segment, offset: 0 } : this.position())
    },
    segment(number) {
      if (number === null || number === this.playing) return
      this.notice = ""
      if (this.loadingIndex || this.segments.some(segment => segment.number === number)) this.goTo({ number, offset: 0 })
      else this.notice = `This camera is not saved for segment ${number}.`
    },
    playing(number) { if (number !== null && number !== this.segment) this.$emit("segment", number) },
    rate: "applyRate",
  },
  mounted() {
    this.wantsPlay = true
    this.attach(this.segment === null ? null : { number: this.segment, offset: 0 })
  },
  beforeUnmount() { this.detach() },
  methods: {
    pause() {
      this.wantsPlay = false
      this.$refs.video?.pause()
    },
    // The point to continue from: where a switch still under way is headed, else where the video is.
    position() {
      if (this.target) return this.target
      const segment = segmentAt(this.time, this.segments)
      return segment && { number: segment.number, offset: Math.max(0, this.time - segment.start) }
    },
    // Plays from `position` once the camera's index is in. Until the video gets there `target` holds the position, so
    // a second quick switch keeps it and the emptied video's time 0 is not taken for the playing time.
    async attach(position) {
      const video = this.$refs.video
      if (this.live) this.wantsPlay = !video.paused
      this.detach()
      const token = this.token
      this.target = position || { number: -1, offset: 0 }
      this.error = ""
      const quick = this.camera === QUICK
      const mediaSource = window.ManagedMediaSource || window.MediaSource
      const mseHevc = !!mediaSource?.isTypeSupported?.(HEVC_MIME)
      if (!quick && !mseHevc && !(video.canPlayType(HLS_MIME) && video.canPlayType(HEVC_MIME))) {
        if (!this.fallBack()) this.error = "This browser cannot play full-quality video. Choose Quick, or download it to watch in another player."
        return
      }

      this.loadingIndex = true
      this.request = new AbortController()
      const module = mediaSource && (quick || mseHevc) ? loadHls().catch(() => null) : null
      let segments, Hls
      try {
        ({ segments } = await requestJson(playbackUrl(this.routeId, `${this.camera}.json`), { timeout: INDEX_TIMEOUT_MS, request: { signal: this.request.signal } }))
        Hls = await module
      } catch (error) {
        if (token !== this.token) return
        this.loadingIndex = false
        this.fail(error)
        return
      }
      if (token !== this.token) return // Closed or switched while loading.
      this.loadingIndex = false
      if (!segments.length) { this.fail({ status: 404 }); return }
      const start = timeOf(this.target, segments)
      this.segments = segments
      this.time = this.startAt = start

      const url = playbackUrl(this.routeId, `${this.camera}.m3u8`)
      if (Hls?.isSupported()) this.attachHls(Hls, url, start)
      else if (video.canPlayType(HLS_MIME)) {
        this.native = true
        video.src = url
      } else {
        this.error = "This browser cannot play route video. Download it to watch in another player."
        return
      }
      if (this.wantsPlay) video.play().catch(() => {})
    },
    attachHls(Hls, url, startPosition) {
      // Loads from the wanted point instead of fetching (and remuxing) the first segment. Galaxy's content policy
      // allows no blob workers.
      const hls = this.hls = new Hls({ startPosition, enableWorker: false })
      let recovered = false
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal || hls !== this.hls) return
        const media = data.type === Hls.ErrorTypes.MEDIA_ERROR
        if (media && !recovered) {
          recovered = true
          this.target = this.position() // The media is attached anew, from time 0.
          this.startAt = this.time
          const playing = this.live ? !this.$refs.video.paused : this.wantsPlay
          hls.recoverMediaError() // Leaves the video paused.
          if (playing) this.$refs.video.play().catch(() => {})
        } else if (!media || !this.fallBack()) this.fail({ status: data.response?.code })
      })
      hls.loadSource(url)
      hls.attachMedia(this.$refs.video)
    },
    fail(error) {
      this.target = this.position()
      this.detach()
      if (accessLost(error)) this.unauthorized()
      else this.error = error.status === 404 ? "No playable video was found for this camera." : "Could not play this route."
    },
    // Full-quality road video that this browser cannot decode: the quick video at the same point.
    fallBack() {
      if (this.camera !== "fcamera" || !this.saved.some(segment => segment.files[QUICK])) return false
      this.target = this.position()
      this.detach()
      this.fallback = QUICK
      this.notice = "This browser cannot play full-quality video. Showing quick video instead."
      this.$emit("camera", QUICK)
      return true
    },
    detach() {
      this.token = (this.token || 0) + 1
      this.request?.abort()
      this.request = null
      this.loadingIndex = this.live = this.native = false
      this.hls?.destroy()
      this.hls = null
      const video = this.$refs.video
      if (video) {
        video.pause()
        video.removeAttribute("src")
        video.load()
      }
    },
    goTo(position) {
      if (this.loadingIndex) {
        this.target = position // attach() reads it when the index is in.
        this.time = timeOf(position, this.segments)
      } else if (this.target || !this.live) this.attach(position) // Still on its way elsewhere, or failed: start over there.
      else this.time = this.$refs.video.currentTime = timeOf(position, this.segments)
    },
    seek(seconds) {
      const segment = segmentAt(seconds, this.segments)
      if (!segment) return
      this.notice = ""
      this.goTo({ number: segment.number, offset: Math.max(0, seconds - segment.start) })
    },
    skip(seconds) { this.seek(Math.min(Math.max(this.time + seconds, 0), this.total)) },
    onMetadata() {
      this.live = true
      this.applyRate()
      // hls.js goes to its start position itself; native HLS needs the seek.
      if (this.native && this.startAt > 0) this.$refs.video.currentTime = this.startAt
      if (this.startAt < ARRIVED_SECONDS) this.target = null
    },
    onSeeked() {
      if (this.live) this.target = null
      this.onTimeUpdate()
    },
    onTimeUpdate() {
      if (!this.live) return
      const time = this.$refs.video.currentTime
      if (this.target && time > this.startAt - ARRIVED_SECONDS) this.target = null
      if (!this.target) this.time = time
    },
    onVideoError() {
      // hls.js reports its own errors; this covers native playback, which does not say why. The index does.
      if (!this.native || this.fallBack()) return
      this.fail({})
      const token = this.token
      requestJson(playbackUrl(this.routeId, `${this.camera}.json`)).catch(error => { if (token === this.token && accessLost(error)) this.unauthorized() })
    },
    applyRate() {
      // load() (every source change) resets playbackRate to the default, so both are set; loadedmetadata reapplies.
      const video = this.$refs.video
      if (!video) return
      video.defaultPlaybackRate = this.rate
      video.playbackRate = this.rate
    },
    stepRate(step) {
      this.rate = (step > 0 ? SPEEDS.find(speed => speed > this.rate) : SPEEDS.findLast(speed => speed < this.rate)) ?? this.rate
    },
    togglePlay() {
      const video = this.$refs.video
      if (video.paused) video.play().catch(() => {})
      else video.pause()
    },
    toggleMute() { this.$refs.video.muted = !this.$refs.video.muted },
    toggleFullscreen() {
      const wrapper = this.$refs.wrapper
      if (document.fullscreenElement || document.webkitFullscreenElement) {
        (document.exitFullscreen || document.webkitExitFullscreen).call(document)?.catch?.(() => {})
      } else if (wrapper.requestFullscreen) {
        wrapper.requestFullscreen().catch(() => {})
      } else if (wrapper.webkitRequestFullscreen) {
        wrapper.webkitRequestFullscreen()
      } else {
        // iPhone: only the video itself goes fullscreen, with the system's controls.
        try { this.$refs.video.webkitEnterFullscreen?.() } catch { /* Not before the video has metadata. */ }
      }
    },
    onKey(event) {
      if (event.ctrlKey || event.metaKey || event.altKey || typing(event.target)) return
      // Space on a button (only reachable by keyboard, see onBarMouseDown) presses that button. On the focused video it
      // is the native controls' own play/pause; handling it too would toggle twice.
      if (event.key === " " && (event.target instanceof HTMLButtonElement || event.target === this.$refs.video)) return
      const action = {
        " ": () => this.togglePlay(), k: () => this.togglePlay(), j: () => this.skip(-SKIP_SECONDS), l: () => this.skip(SKIP_SECONDS),
        "<": () => this.stepRate(-1), ">": () => this.stepRate(1), m: () => this.toggleMute(), f: () => this.toggleFullscreen(),
      }[event.key.length === 1 ? event.key.toLowerCase() : event.key]
      if (!action) return
      event.preventDefault()
      action()
    },
    onBarMouseDown(event) {
      // A clicked button doesn't take focus, so space still plays/pauses instead of pressing it again.
      if (!event.target.closest("button") || event.target.closest(".gx-select")) return
      event.preventDefault()
      this.$refs.wrapper.focus({ preventScroll: true })
    },
  },
  template: `<div ref="wrapper" class="gx-route-player" tabindex="-1" @keydown="onKey">
    <div class="gx-route-workspace__camera"><video ref="video" aria-label="Recorded camera footage" muted playsinline controls controlsList="nodownload nofullscreen" preload="metadata"
      @loadedmetadata="onMetadata" @seeked="onSeeked" @timeupdate="onTimeUpdate" @ratechange="rate = $refs.video.playbackRate" @error="onVideoError"></video></div>
    <div class="gx-route-player__bar" @mousedown="onBarMouseDown">
      <GxIconButton label="Back 10 seconds (J)" icon="bi-arrow-counterclockwise" @click="skip(-10)" />
      <GxIconButton label="Forward 10 seconds (L)" icon="bi-arrow-clockwise" @click="skip(10)" />
      <span class="gx-route-player__time">{{ clockText }}</span>
      <SpeedSelect :rate="rate" @change="rate = $event" />
      <GxIconButton label="Fullscreen (F)" icon="bi-fullscreen" @click="toggleFullscreen" />
    </div>
    <RouteTimeline :segments="segments" :time="time" :route-start="knownStart" :unauthorized="unauthorized" @seek="seek" @starts="starts = $event" />
    <details v-if="segments.length" class="gx-route-workspace__help"><summary>Timeline colors</summary><p class="gx-replay__legend"><span v-for="[label, color] in legend" :key="label"><i :style="{ backgroundColor: color }" aria-hidden="true"></i>{{ label }}</span></p></details>
    <GxNotice v-if="error" tone="danger">{{ error }}<template #actions><button type="button" class="gx-btn gx-btn--tonal" @click="attach(position())">Retry</button></template></GxNotice>
    <GxNotice v-else-if="notice" tone="info">{{ notice }}</GxNotice>
  </div>`,
}

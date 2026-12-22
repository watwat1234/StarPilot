// Route timeline under the whole-route video: an engagement bar and one road camera thumbnail per minute, both from
// each segment's qlog (parsed on the device, only while parked). Drag or click along it to seek; arrows step 10 s.
// Dragging, or a mouse hovering over it, shows the time there above that minute's thumbnail (the strip's tiles get
// too narrow to see on long routes).
import { requestJson } from "./startup.js"

const BUSY_RETRY_MS = 3000
const ONROAD_RETRY_MS = 60000
const REQUEST_TIMEOUT_MS = 25000 // above the device's own 20 s wait for a parse
const KEY_STEP_SECONDS = 10
const SEGMENT_SECONDS = 60
const STATE_COLORS = { engaged: "#178644", aol: "#173349", overriding: "#919b95", disengaged: "#211b3a" }
const ALERT_COLORS = [null, "#da6f25", "#c92231"]
const STOPPED_COLOR = STATE_COLORS.disengaged
const STOP_SECONDS = 10
export const LEGEND = [["Engaged", STATE_COLORS.engaged], ["Steering only", STATE_COLORS.aol], ["Driver override", STATE_COLORS.overriding],
  ["Not engaged, or stopped 10 s or more", STATE_COLORS.disengaged], ["Alert", ALERT_COLORS[1]], ["Critical alert", ALERT_COLORS[2]]]

export const playbackUrl = (...parts) => `./api/recordings/playback/${parts.map(encodeURIComponent).join("/")}`

export const segmentAt = (seconds, segments) => segments.findLast(segment => segment.start <= seconds) || segments[0] || null

export function clock(seconds) {
  const s = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(s / 60) % 60
  const rest = String(s % 60).padStart(2, "0")
  return s >= 3600 ? `${Math.floor(s / 3600)}:${String(minutes).padStart(2, "0")}:${rest}` : `${minutes}:${rest}`
}

// "16:59:34 – 12": time of day (24 h) and segment number at `seconds` into the playlist. `starts` holds the known
// [segment number, start time] pairs; a minute without its own counts from the nearest one, so gaps (aged-out
// segments) still give the right time. Without any the time is since the route start.
export function routeClock(seconds, segments, starts = []) {
  const segment = segmentAt(seconds, segments)
  if (!segment) return clock(seconds)
  const offset = Math.max(0, seconds - segment.start)
  const nearest = starts.reduce((best, entry) => !best || Math.abs(entry[0] - segment.number) < Math.abs(best[0] - segment.number) ? entry : best, null)
  const time = !nearest ? clock(segment.number * SEGMENT_SECONDS + offset)
    : new Date((nearest[1] + (segment.number - nearest[0]) * SEGMENT_SECONDS + offset) * 1000)
      .toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" })
  return `${time} – ${segment.number}`
}

export const RouteTimeline = {
  name: "RouteTimeline",
  props: {
    // The playing camera's segments, as its index lists them: {segment, number, start, duration, timeline?}.
    segments: { type: Array, required: true },
    time: { type: Number, default: 0 },
    routeStart: { type: Number, default: null },
    unauthorized: { type: Function, required: true },
  },
  emits: ["seek", "starts"],
  data: () => ({ info: {}, onroad: false, dragTime: null, hoverTime: null }),
  computed: {
    total() {
      const last = this.segments.at(-1)
      return last ? last.start + last.duration : 0
    },
    shownTime() { return Math.min(this.dragTime ?? this.time, this.total) },
    fraction() { return this.total ? this.shownTime / this.total : 0 },
    hoverFraction() { return this.total ? Math.min(this.hoverTime, this.total) / this.total : 0 },
    starts() {
      const starts = this.segments.filter(({ segment }) => this.info[segment]?.startedAt != null)
        .map(({ segment, number }) => [number, this.info[segment].startedAt])
      return starts.length || this.routeStart == null ? starts : [[0, this.routeStart]]
    },
    bars() {
      const bars = []
      for (const { segment, number, start, duration } of this.segments) {
        const spans = this.info[segment]?.spans || []
        spans.forEach(([from, to, state, alert, stopped], index) => {
          const begin = start + from, end = start + Math.min(to, duration)
          bars.push({ key: `${segment}/${from}`, begin, end, state, alert, stopped, segment, number,
            first: index === 0, last: index === spans.length - 1, style: this.place(begin, end - begin) })
        })
      }
      // A stop of STOP_SECONDS or more is drawn as not engaged, so it stands out to skip. It carries on from one
      // minute's last span into the next minute's first (not across aged-out minutes, which sit back to back here).
      const continues = (bar, previous) => bar.segment === previous.segment || (previous.last && bar.first && bar.number === previous.number + 1)
      let stop = []
      const endStop = () => {
        const long = stop.length > 0 && stop.at(-1).end - stop[0].begin >= STOP_SECONDS
        for (const bar of stop) bar.longStop = long
        stop = []
      }
      for (const bar of bars) {
        if (!bar.stopped || (stop.length && !continues(bar, stop.at(-1)))) endStop()
        if (bar.stopped) stop.push(bar)
      }
      endStop()
      for (const bar of bars) {
        // An unknown state (newer spans than this page's code) is drawn as not engaged rather than not at all.
        bar.color = ALERT_COLORS[bar.alert] || (bar.longStop ? STOPPED_COLOR : STATE_COLORS[bar.state] || STATE_COLORS.disengaged)
      }
      return bars
    },
    tiles() {
      return this.segments.map(({ segment, start, duration }) => ({
        key: segment,
        style: this.place(start, duration),
        src: this.info[segment]?.thumbnailAt != null ? playbackUrl("segment", segment, "timeline", "thumbnail.jpg") : null,
      }))
    },
    // The label over the playhead while dragging, or over the mouse.
    popup() {
      const seconds = this.dragTime ?? this.hoverTime
      if (seconds === null || !this.total) return null
      const fraction = this.dragTime !== null ? this.fraction : this.hoverFraction
      return { left: `${fraction * 100}%`, shift: `translateX(-${fraction * 100}%)`, image: this.thumbnailAt(seconds), text: this.label(seconds), hover: this.dragTime === null }
    },
  },
  watch: {
    segments: { immediate: true, handler: "load" },
    starts: { immediate: true, handler(starts) { this.$emit("starts", starts) } },
  },
  beforeUnmount() { this.request?.abort(); this.closed = true; clearTimeout(this.timer); this.wake?.() },
  methods: {
    label(seconds) { return routeClock(seconds, this.segments, this.starts) },
    // The minute's strip tile, so the popup shows exactly what the strip has (and nothing where it has none).
    thumbnailAt(seconds) { return this.tiles.find(tile => tile.key === segmentAt(seconds, this.segments)?.segment)?.src || null },
    place(start, duration) { return { left: `${(start / this.total) * 100}%`, width: `${(Math.max(0, duration) / this.total) * 100}%` } },
    load() {
      // Minutes the device already parsed come with the list; only the rest are fetched one by one. They are kept per
      // segment, so they survive a camera switch.
      for (const { segment, timeline } of this.segments) if (timeline && !this.info[segment]) this.info[segment] = timeline
      this.fetchSegments()
    },
    nextSegment() {
      const playing = this.segments.findIndex(segment => segment.start + segment.duration > this.time)
      const from = playing < 0 ? this.segments.length - 1 : playing
      return this.segments.map((segment, index) => [segment.segment, Math.abs(index - from)]).filter(([segment]) => !(segment in this.info))
        .reduce((best, entry) => !best || entry[1] < best[1] ? entry : best, null)?.[0]
    },
    async fetchSegments() {
      // One request at a time (each may parse a qlog on the device), from the minute in view outward.
      if (this.fetching) return
      this.fetching = true
      try {
        for (let segment; !this.closed && (segment = this.nextSegment());) {
          this.request = new AbortController()
          try {
            this.info[segment] = await requestJson(playbackUrl("segment", segment, "timeline", "timeline.json"),
              { timeout: REQUEST_TIMEOUT_MS, request: { signal: this.request.signal } })
            this.onroad = false
          } catch (error) {
            if (this.closed) return
            if (error.status === 401 || ["setup_required", "access_unavailable"].includes(error.code)) { this.unauthorized(); return }
            if (error.status && error.status !== 503) {
              this.info[segment] = null // Unreadable or without a log: an empty minute.
              continue
            }
            // Uncached while driving: check again now and then until parked. Busy or unreachable: shortly.
            this.onroad = error.code === "onroad"
            await new Promise(resolve => { this.wake = resolve; this.timer = setTimeout(resolve, this.onroad ? ONROAD_RETRY_MS : BUSY_RETRY_MS) })
          }
        }
      } finally { this.fetching = false; this.onroad = false }
    },
    timeAt(event) {
      const rect = this.$refs.track.getBoundingClientRect()
      return Math.min(Math.max((event.clientX - rect.left) / rect.width, 0), 1) * this.total
    },
    onPointerDown(event) {
      if (!this.total || event.button > 0 || this.dragTime !== null) return
      // Only the pointer that started the drag moves it (a second finger is ignored).
      this.pointer = event.pointerId
      this.$refs.track.setPointerCapture?.(event.pointerId)
      this.dragTime = this.timeAt(event)
    },
    onPointerMove(event) {
      if (this.dragTime !== null && event.pointerId === this.pointer) this.dragTime = this.timeAt(event)
      // Touch has no hover: a finger only shows the time while dragging.
      else if (this.dragTime === null && event.pointerType === "mouse" && this.total) this.hoverTime = this.timeAt(event)
    },
    onPointerUp(event) {
      if (this.dragTime === null || event.pointerId !== this.pointer) return
      this.dragTime = null
      this.hoverTime = event.pointerType === "mouse" ? this.timeAt(event) : null
      this.$emit("seek", this.timeAt(event))
    },
    onPointerCancel(event) { if (event.pointerId === this.pointer) this.dragTime = null },
    onKey(event) {
      const step = { ArrowLeft: -KEY_STEP_SECONDS, ArrowDown: -KEY_STEP_SECONDS, ArrowRight: KEY_STEP_SECONDS, ArrowUp: KEY_STEP_SECONDS }[event.key]
      const target = event.key === "Home" ? 0 : event.key === "End" ? this.total : step ? this.time + step : null
      if (target === null || !this.total) return
      event.preventDefault()
      this.$emit("seek", Math.min(Math.max(target, 0), this.total))
    },
  },
  template: `<div v-if="total" class="gx-route-timeline">
    <div ref="track" class="gx-route-timeline__track" role="slider" tabindex="0" aria-label="Route position"
      aria-valuemin="0" :aria-valuemax="Math.round(total)" :aria-valuenow="Math.round(shownTime)" :aria-valuetext="label(shownTime)"
      @pointerdown="onPointerDown" @pointermove="onPointerMove" @pointerup="onPointerUp" @pointercancel="onPointerCancel"
      @pointerleave="hoverTime = null" @keydown="onKey">
      <div class="gx-route-timeline__bar"><span v-for="bar in bars" :key="bar.key" :style="{ ...bar.style, background: bar.color }"></span></div>
      <div class="gx-route-timeline__film"><span v-for="tile in tiles" :key="tile.key" :style="tile.style"><img v-if="tile.src" :src="tile.src" alt="" draggable="false"></span></div>
      <div class="gx-route-timeline__playhead" :style="{ left: fraction * 100 + '%' }"></div>
      <div v-if="popup" class="gx-route-timeline__popup" :class="{ 'gx-route-timeline__popup--hover': popup.hover }" :style="{ left: popup.left }">
        <span class="gx-route-timeline__label" :style="{ transform: popup.shift }"><img v-if="popup.image" :src="popup.image" alt="" draggable="false">{{ popup.text }}</span>
      </div>
    </div>
    <p v-if="onroad" class="gx-note">Timeline fills in after the drive.</p>
  </div>`,
}

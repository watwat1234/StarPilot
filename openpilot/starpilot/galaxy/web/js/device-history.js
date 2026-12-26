import { GxState } from "./state.js"
import { GxNotice } from "./notice.js"
import { WikiHelp } from "./wiki-help.js"
import { HistoryChart, downsample, findBreaks } from "./history-chart.js"

export const RANGES = [{ days: 7, label: "7 days" }, { days: 30, label: "30 days" }, { days: 90, label: "90 days" }]
const OFF_GAP_S = 900 // the recorder writes a row every 10 minutes while it runs; nothing for longer means it was off
const MAX_POINTS = 400
const END_REASONS = { ignition: "Ignition", shutdown: "Shutdown", low_voltage: "Low voltage", unknown: "Unclear" }

const num = (value) => (typeof value === "number" && Number.isFinite(value) ? value : null)
const mean = (values) => (values.length ? values.reduce((a, b) => a + b, 0) / values.length : null)
export const volts = (v) => (num(v) === null ? "—" : `${v.toFixed(2)} V`)
export const degrees = (v) => (num(v) === null ? "—" : `${v.toFixed(1)} °C`)

export function duration(seconds) {
  if (num(seconds) === null || seconds < 0) return "—"
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes} min`
  const hours = Math.floor(minutes / 60)
  return hours < 48 ? `${hours} h ${String(minutes % 60).padStart(2, "0")} m` : `${Math.round(hours / 24)} days`
}

export function endReason(session) { return session.end_reason === null || session.end_reason === undefined ? "In progress" : END_REASONS[session.end_reason] || session.end_reason }

// A reply that is not the documented shape reads as no history rather than breaking the page.
export function normalizeHistory(raw) {
  if (!raw || typeof raw !== "object" || !Array.isArray(raw.samples) || !Array.isArray(raw.sessions)) throw new Error("Invalid history")
  const rows = (list) => list.filter((row) => row && typeof row === "object")
  return {
    metric: raw.metric === "thermal" ? "thermal" : "battery", days: num(raw.days) ?? 30,
    samples: rows(raw.samples).filter((s) => num(s.ts_start) !== null && num(s.ts_end) !== null),
    sessions: rows(raw.sessions).filter((s) => num(s.start_ts) !== null && num(s.end_ts) !== null),
    cutoffV: num(raw.cutoffV) ?? 11.8,
    limits: { dangerC: num(raw.thermalLimits?.dangerC), overheatedC: num(raw.thermalLimits?.overheatedC), parkedFanCapPct: num(raw.thermalLimits?.parkedFanCapPct) },
  }
}

const mid = (s) => (s.ts_start + s.ts_end) / 2

export function timeRange(history) {
  const times = [...history.samples.flatMap((s) => [s.ts_start, s.ts_end]), ...history.sessions.flatMap((s) => [s.start_ts, s.end_ts])]
  if (!times.length) return null
  let from = Math.min(...times), to = Math.max(...times)
  if (to - from < 3600) { from = to - 3600 }
  return { from, to }
}

const parks = (history) => history.sessions.filter((s) => s.kind === "park")
const withMark = (park, key) => num(park[key]) !== null

export function batteryModel(history, range) {
  const rows = history.samples.filter((s) => num(s.v_mean) !== null).map((s) => ({ t: mid(s), mid: s.v_mean, lo: s.v_min, hi: s.v_max }))
  const breaks = findBreaks(history.samples, OFF_GAP_S)
  const binned = downsample(rows, range.from, range.to, MAX_POINTS, breaks)
  const marks = [["v_at_1h", "1 h", "var(--secondary)"], ["v_at_3h", "3 h", "var(--primary)"], ["v_at_6h", "6 h", "var(--warning)"]]
  const ordered = [...parks(history)].sort((a, b) => a.start_ts - b.start_ts)
  const latest = [...ordered].reverse().find((p) => withMark(p, "v_at_1h") || withMark(p, "v_at_3h") || withMark(p, "v_at_6h"))
  const latestMark = latest && [[3, latest.v_at_3h], [1, latest.v_at_1h], [6, latest.v_at_6h]].find(([, v]) => num(v) !== null)
  // Parked only: starting the engine pulls the voltage far below the cutoff for a moment, which says nothing about it
  const lowest = history.samples.filter((s) => s.onroad === false).map((s) => num(s.v_min)).filter((v) => v !== null)
  return {
    series: [{ key: "mean", label: "Average", color: "var(--primary)", points: binned.map((r) => [r.t, r.mid]) }],
    band: binned.map((r) => [r.t, r.lo, r.hi]), breaks,
    restSeries: marks.map(([key, label, color]) => ({ key, label: `After ${label}`, color, dots: true,
      points: ordered.filter((p) => withMark(p, key)).map((p) => [(p.rest_start_ts ?? p.start_ts) + { v_at_1h: 3600, v_at_3h: 10800, v_at_6h: 21600 }[key], p[key]]) })).filter((s) => s.points.length),
    latest, latestHours: latestMark?.[0] ?? null, latestVolts: latestMark?.[1] ?? null, lowest: lowest.length ? Math.min(...lowest) : null,
    parkCount: ordered.length, driveCount: history.sessions.length - ordered.length,
    overallMean: mean(rows.map((r) => r.mid)),
  }
}

export function thermalModel(history, range) {
  const rows = history.samples.filter((s) => num(s.soc_mean) !== null).map((s) => ({ t: mid(s), mid: s.soc_mean, lo: s.soc_mean, hi: num(s.soc_max) ?? s.soc_mean }))
  const breaks = findBreaks(history.samples, OFF_GAP_S)
  const binned = downsample(rows, range.from, range.to, MAX_POINTS, breaks)
  const intake = history.samples.filter((s) => num(s.intake_mean) !== null).map((s) => ({ t: mid(s), mid: s.intake_mean, lo: s.intake_mean, hi: s.intake_mean }))
  const intakeBinned = downsample(intake, range.from, range.to, MAX_POINTS, breaks)
  const ordered = [...parks(history)].sort((a, b) => a.start_ts - b.start_ts)
  const peaks = history.sessions.map((s) => num(s.soc_max)).filter((v) => v !== null)
  const parkPeaks = ordered.map((p) => num(p.soc_max)).filter((v) => v !== null)
  const hot = ordered.reduce((sum, p) => sum + (num(p.s_hot) ?? 0), 0)
  return {
    series: [
      { key: "mean", label: "SoC average", color: "var(--primary)", points: binned.map((r) => [r.t, r.mid]) },
      ...(intakeBinned.length ? [{ key: "intake", label: "Cabin air", color: "var(--secondary)", points: intakeBinned.map((r) => [r.t, r.mid]) }] : []),
    ],
    band: binned.map((r) => [r.t, r.lo, r.hi]), breaks,
    parkSeries: [
      { key: "soc", label: "Peak SoC", color: "var(--error)", dots: true, points: ordered.filter((p) => num(p.soc_max) !== null).map((p) => [p.start_ts, p.soc_max]) },
      { key: "intake", label: "Peak cabin air", color: "var(--secondary)", dots: true, points: ordered.filter((p) => num(p.intake_max) !== null).map((p) => [p.start_ts, p.intake_max]) },
    ].filter((s) => s.points.length),
    peak: peaks.length ? Math.max(...peaks) : null,
    hottestPark: parkPeaks.length ? Math.max(...parkPeaks) : null,
    hotSeconds: hot, selfHeat: mean(ordered.map((p) => num(p.self_heat_mean)).filter((v) => v !== null)),
    parkCount: ordered.length,
  }
}

export const DeviceHistory = {
  name: "DeviceHistory",
  components: { GxState, GxNotice, WikiHelp, HistoryChart },
  props: { mode: { type: String, required: true }, unauthorized: { type: Function, required: true } },
  data: () => ({ metric: "battery", days: 30, history: null, status: "loading", error: "", ranges: RANGES }),
  created() { this.generation = 0 },
  mounted() { if (this.mode === "local") this.load() },
  beforeUnmount() { this.generation++; this.request?.abort() },
  computed: {
    range() { return this.history ? timeRange(this.history) : null },
    empty() { return !this.history || !this.range },
    model() { return this.empty ? null : (this.metric === "battery" ? batteryModel : thermalModel)(this.history, this.range) },
    batteryLines() { return [{ y: this.history.cutoffV, label: `Shutdown cutoff ${this.history.cutoffV.toFixed(1)} V`, tone: "error" }] },
    thermalLines() {
      const { dangerC, overheatedC } = this.history.limits
      return [...(dangerC === null ? [] : [{ y: dangerC, label: `Parked limit ${dangerC} °C`, tone: "warning" }]),
        ...(overheatedC === null ? [] : [{ y: overheatedC, label: `Overheated ${overheatedC} °C`, tone: "error" }])]
    },
    spanDays() { return this.range ? Math.max(1, Math.round((this.range.to - this.range.from) / 86400)) : 0 },
    recent() { return [...this.history.sessions].sort((a, b) => b.start_ts - a.start_ts).slice(0, 25) },
    hotMinutes() { return Math.round((this.model?.hotSeconds ?? 0) / 60) },
  },
  methods: {
    volts, degrees, duration, endReason,
    date(seconds) { return new Date(seconds * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) },
    pick(metric, days) {
      if (metric === this.metric && days === this.days && this.status !== "unavailable") return
      if (metric !== this.metric) this.history = null // the other metric's rows lack these columns
      this.metric = metric
      this.days = days
      this.load()
    },
    async load() {
      this.generation++
      const generation = this.generation
      this.request?.abort()
      const request = this.request = new AbortController()
      this.status = "loading"
      this.error = ""
      try {
        const response = await fetch(`./api/system/history?days=${this.days}&metric=${this.metric}`, { signal: request.signal, cache: "no-store" })
        if (generation !== this.generation) return
        if (response.status === 401) { this.unauthorized(); return }
        if (!response.ok) throw new Error("History unavailable")
        const history = normalizeHistory(await response.json())
        if (generation !== this.generation) return
        this.history = history
        this.status = "ready"
      } catch (error) {
        if (generation !== this.generation || error?.name === "AbortError") return
        this.history = null
        this.status = "unavailable"
        this.error = "Device history could not be loaded."
      }
    },
  },
  template: `
    <div class="gx-history">
      <div class="gx-monitor__toolbar gx-page-header"><div><h2>Device History</h2><div class="gx-note">12V battery and device temperature, recorded on this device</div></div><WikiHelp /></div>
      <GxState v-if="mode !== 'local'">Device history is unavailable in the offline preview.</GxState>
      <template v-else>
        <div class="gx-history__controls">
          <div class="gx-tabs" role="group" aria-label="History type"><button type="button" class="gx-btn gx-btn--tonal" :aria-pressed="metric === 'battery'" @click="pick('battery', days)">Battery</button><button type="button" class="gx-btn gx-btn--tonal" :aria-pressed="metric === 'thermal'" @click="pick('thermal', days)">Temperature</button></div>
          <div class="gx-tabs" role="group" aria-label="Time range"><button v-for="range in ranges" :key="range.days" type="button" class="gx-btn gx-btn--tonal" :aria-pressed="days === range.days" @click="pick(metric, range.days)">{{ range.label }}</button></div>
        </div>
        <GxNotice tone="danger" v-if="error">{{ error }}</GxNotice>
        <GxState v-else-if="status === 'loading' && !history" loading>Loading history…</GxState>
        <GxState v-else-if="empty" title="No history yet">History is recorded while the device is running. Charts appear after the first drive or park.</GxState>
        <template v-else>
          <p class="gx-note">Showing {{ spanDays }} {{ spanDays === 1 ? 'day' : 'days' }} of recorded data. Gaps are times the device was off. The oldest data is dropped automatically.</p>
          <div v-if="metric === 'battery'" class="gx-history__tiles">
            <section class="gx-card gx-monitor__metric"><span>Latest resting voltage</span><strong>{{ volts(model.latestVolts) }}</strong><small>{{ model.latest ? 'After ' + model.latestHours + ' h at rest, parked ' + date(model.latest.start_ts) : 'No park of an hour or more yet' }}</small></section>
            <section class="gx-card gx-monitor__metric"><span>Lowest parked voltage</span><strong>{{ volts(model.lowest) }}</strong><small>Cutoff {{ history.cutoffV.toFixed(1) }} V</small></section>
            <section class="gx-card gx-monitor__metric"><span>Parks</span><strong>{{ model.parkCount }}</strong><small>{{ model.driveCount }} {{ model.driveCount === 1 ? 'drive' : 'drives' }}</small></section>
          </div>
          <div v-else class="gx-history__tiles">
            <section class="gx-card gx-monitor__metric"><span>Hottest reading</span><strong>{{ degrees(model.peak) }}</strong><small>SoC, any time</small></section>
            <section class="gx-card gx-monitor__metric"><span>Hottest park</span><strong>{{ degrees(model.hottestPark) }}</strong><small>Device on, car off</small></section>
            <section class="gx-card gx-monitor__metric"><span>Over parked limit</span><strong>{{ hotMinutes }} min</strong><small>Mean self-heating {{ model.selfHeat === null ? '—' : model.selfHeat.toFixed(1) + ' °C' }}</small></section>
          </div>
          <section class="gx-card gx-history__chart" v-if="metric === 'battery'">
            <HistoryChart title="Battery voltage (range and average)" :series="model.series" :band="model.band" :lines="batteryLines" :include="[history.cutoffV]" :from="range.from" :to="range.to" unit=" V" :breaks="model.breaks" />
          </section>
          <section class="gx-card gx-history__chart" v-if="metric === 'battery' && model.restSeries.length">
            <HistoryChart title="Resting voltage after parking" :series="model.restSeries" :lines="batteryLines" :include="[history.cutoffV]" :from="range.from" :to="range.to" unit=" V" :reach="1e12" />
            <p class="gx-note">Voltage 1, 3 and 6 hours after the car was switched off (or after the last charge while parked), with the device's own load included. A lower value than before can mean an aging battery or a parasitic drain.</p>
          </section>
          <section class="gx-card gx-history__chart" v-if="metric === 'thermal'">
            <HistoryChart title="Device temperature (average and peak)" :series="model.series" :band="model.band" :lines="thermalLines" :from="range.from" :to="range.to" unit=" °C" :decimals="1" :breaks="model.breaks" />
          </section>
          <section class="gx-card gx-history__chart" v-if="metric === 'thermal' && model.parkSeries.length">
            <HistoryChart title="Peak temperature of each park" :series="model.parkSeries" :lines="thermalLines" :from="range.from" :to="range.to" unit=" °C" :decimals="1" :reach="1e12" />
            <p class="gx-note">The fan is limited to {{ history.limits.parkedFanCapPct ?? 30 }}% while the car is off.</p>
          </section>
          <section class="gx-card gx-history__table" tabindex="0" aria-label="Recent drives and parks; scroll horizontally for more columns">
            <table v-if="metric === 'battery'"><thead><tr><th>Start</th><th>Type</th><th>Length</th><th>Start V</th><th>End V</th><th>1 h</th><th>3 h</th><th>6 h</th><th>Ended</th></tr></thead>
            <tbody><tr v-for="s in recent" :key="s.id"><td>{{ date(s.start_ts) }}</td><td>{{ s.kind === 'park' ? 'Park' : 'Drive' }}</td><td>{{ duration(s.end_ts - s.start_ts) }}</td><td>{{ volts(s.v_start) }}</td><td>{{ volts(s.v_end) }}</td><td>{{ s.kind === 'park' ? volts(s.v_at_1h) : '' }}</td><td>{{ s.kind === 'park' ? volts(s.v_at_3h) : '' }}</td><td>{{ s.kind === 'park' ? volts(s.v_at_6h) : '' }}</td><td>{{ endReason(s) }}</td></tr></tbody></table>
            <table v-else><thead><tr><th>Start</th><th>Type</th><th>Length</th><th>Peak SoC</th><th>Average SoC</th><th>Cabin air</th><th>Over limit</th><th>Ended</th></tr></thead>
            <tbody><tr v-for="s in recent" :key="s.id"><td>{{ date(s.start_ts) }}</td><td>{{ s.kind === 'park' ? 'Park' : 'Drive' }}</td><td>{{ duration(s.end_ts - s.start_ts) }}</td><td>{{ degrees(s.soc_max) }}</td><td>{{ degrees(s.soc_mean) }}</td><td>{{ degrees(s.intake_mean) }}</td><td>{{ duration(s.s_hot) }}</td><td>{{ endReason(s) }}</td></tr></tbody></table>
          </section>
        </template>
      </template>
    </div>`,
}

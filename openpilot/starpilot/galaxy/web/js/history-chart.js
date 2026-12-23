// Small SVG line and dot chart for the device history. The model functions are pure (and tested in Node); the
// component only measures its width, draws the model and shows a readout for the point under the pointer.

export function niceTicks(lo, hi, count = 4) {
  if (!(hi > lo)) return [lo]
  const raw = (hi - lo) / count
  const base = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 2.5, 5, 10].map((m) => m * base).find((s) => s >= raw)
  const ticks = []
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) ticks.push(Math.round(v / step) * step)
  return ticks
}

const DAY = 86400
const STEPS = [3600, 3 * 3600, 6 * 3600, 12 * 3600, DAY, 2 * DAY, 7 * DAY, 14 * DAY, 30 * DAY]

export function timeTicks(from, to, count = 5) {
  const span = to - from
  if (!(span > 0)) return [from]
  const step = STEPS.find((s) => span / s <= count) || STEPS.at(-1)
  const ticks = []
  // Align to local midnight for day steps and above, to the local hour otherwise.
  const origin = new Date(from * 1000)
  origin.setMinutes(0, 0, 0)
  if (step >= DAY) origin.setHours(0)
  for (let t = origin.getTime() / 1000; t <= to; t += step) if (t >= from) ticks.push(t)
  return ticks
}

export function formatTick(t, span) {
  const d = new Date(t * 1000)
  if (span <= 2 * DAY) return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
  return d.toLocaleDateString([], { month: "short", day: "numeric" })
}

// Merge rows into at most `bins` columns across [from, to] so a long range stays light to draw. Band and mean survive:
// min of the lows, max of the highs, mean of the means.
export function downsample(rows, from, to, bins) {
  if (rows.length <= bins) return rows
  const width = (to - from) / bins || 1
  const out = []
  let current = null
  for (const row of rows) {
    const index = Math.min(bins - 1, Math.floor((row.t - from) / width))
    if (current?.index !== index) { current = { index, n: 0, t: 0, lo: Infinity, hi: -Infinity, mid: 0 }; out.push(current) }
    current.n++
    current.t += row.t
    current.mid += row.mid
    current.lo = Math.min(current.lo, row.lo)
    current.hi = Math.max(current.hi, row.hi)
  }
  return out.map((c) => ({ t: c.t / c.n, mid: c.mid / c.n, lo: c.lo, hi: c.hi }))
}

// Break a line wherever the device was off (the gap between points is longer than maxGap seconds).
export function segments(points, maxGap) {
  const out = []
  let run = []
  for (const point of points) {
    if (run.length && point[0] - run.at(-1)[0] > maxGap) { out.push(run); run = [] }
    run.push(point)
  }
  if (run.length) out.push(run)
  return out
}

const fixed = (n) => (Math.round(n * 10) / 10).toString()

// series: [{ key, label, color, points: [[t, v]], dots }], band: [[t, lo, hi]], lines: [{ y, label, tone }]
export function buildChart({ width, height, from, to, series, band = [], lines = [], include = [], maxGap = 1500, format = (v) => String(+v.toFixed(2)) }) {
  const pad = { left: 44, right: 10, top: 10, bottom: 22 }
  const values = [...include, ...lines.map((l) => l.y), ...series.flatMap((s) => s.points.map((p) => p[1])), ...band.flatMap((b) => [b[1], b[2]])]
    .filter(Number.isFinite)
  let lo = Math.min(...values), hi = Math.max(...values)
  if (!values.length) { lo = 0; hi = 1 }
  const margin = (hi - lo) * 0.08 || 0.5
  lo -= margin; hi += margin
  const yTicks = niceTicks(lo, hi)
  lo = Math.min(lo, yTicks[0]); hi = Math.max(hi, yTicks.at(-1))
  const span = to - from || 1
  const x = (t) => pad.left + ((t - from) / span) * (width - pad.left - pad.right)
  const y = (v) => pad.top + (1 - (v - lo) / (hi - lo)) * (height - pad.top - pad.bottom)
  const path = (run) => run.map((p, i) => `${i ? "L" : "M"}${fixed(x(p[0]))} ${fixed(y(p[1]))}`).join("")
  const bandPaths = segments(band.map((b) => [b[0], b[1], b[2]]), maxGap).map((run) =>
    `${run.map((p, i) => `${i ? "L" : "M"}${fixed(x(p[0]))} ${fixed(y(p[2]))}`).join("")}${[...run].reverse().map((p) => `L${fixed(x(p[0]))} ${fixed(y(p[1]))}`).join("")}Z`)
  return {
    width, height, pad, from, to, x, y,
    xTicks: timeTicks(from, to).map((t) => ({ x: x(t), label: formatTick(t, to - from) })),
    yTicks: yTicks.map((v) => ({ y: y(v), label: format(v) })),
    band: bandPaths,
    lines: lines.map((l) => ({ ...l, y: y(l.y) })),
    series: series.map((s) => ({
      ...s,
      path: s.dots ? "" : segments(s.points, maxGap).map(path).join(""),
      dots: s.dots ? s.points.map((p) => ({ cx: x(p[0]), cy: y(p[1]) })) : s.points.length === 1 ? [{ cx: x(s.points[0][0]), cy: y(s.points[0][1]) }] : [],
    })),
  }
}

// The point of each series nearest to time t, if it is within `reach` seconds.
export function nearest(series, t, reach) {
  const out = []
  for (const s of series) {
    let best = null
    for (const p of s.points) if (best === null || Math.abs(p[0] - t) < Math.abs(best[0] - t)) best = p
    if (best && Math.abs(best[0] - t) <= reach) out.push({ key: s.key, label: s.label, color: s.color, t: best[0], v: best[1] })
  }
  return out
}

export const HistoryChart = {
  name: "HistoryChart",
  props: {
    title: { type: String, required: true }, series: { type: Array, required: true }, band: { type: Array, default: () => [] },
    lines: { type: Array, default: () => [] }, include: { type: Array, default: () => [] }, from: { type: Number, required: true },
    to: { type: Number, required: true }, unit: { type: String, default: "" }, decimals: { type: Number, default: 2 },
    maxGap: { type: Number, default: 1500 }, height: { type: Number, default: 220 },
  },
  data: () => ({ width: 640, hover: null }),
  mounted() {
    const measure = () => { const w = this.$refs.box?.clientWidth; if (w) this.width = Math.max(260, Math.round(w)) }
    measure()
    if (typeof ResizeObserver === "function") { this.observer = new ResizeObserver(measure); this.observer.observe(this.$refs.box) }
  },
  beforeUnmount() { this.observer?.disconnect() },
  computed: {
    model() {
      return buildChart({ width: this.width, height: this.height, from: this.from, to: this.to, series: this.series, band: this.band,
        lines: this.lines, include: this.include, maxGap: this.maxGap })
    },
    readout() {
      if (!this.hover) return ""
      const when = new Date(this.hover[0].t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })
      return `${when} · ${this.hover.map((h) => `${h.label} ${h.v.toFixed(this.decimals)}${this.unit}`).join(" · ")}`
    },
    hoverX() { return this.hover ? this.model.x(this.hover[0].t) : null },
  },
  methods: {
    move(event) {
      const box = this.$refs.svg.getBoundingClientRect()
      const px = ((event.clientX - box.left) / box.width) * this.width
      const m = this.model
      const t = m.from + ((px - m.pad.left) / (this.width - m.pad.left - m.pad.right)) * (m.to - m.from)
      const found = nearest(this.series, t, Math.max(this.maxGap, (m.to - m.from) / 40))
      this.hover = found.length ? found : null
    },
    leave() { this.hover = null },
  },
  template: `
    <figure class="gx-hchart" ref="box">
      <figcaption>{{ title }}</figcaption>
      <svg ref="svg" :viewBox="'0 0 ' + width + ' ' + height" :width="width" :height="height" role="img" :aria-label="title"
        @pointermove="move" @pointerdown="move" @pointerleave="leave">
        <g class="gx-hchart__grid">
          <g v-for="tick in model.yTicks" :key="'y' + tick.label"><line :x1="model.pad.left" :x2="width - model.pad.right" :y1="tick.y" :y2="tick.y" /><text :x="model.pad.left - 6" :y="tick.y + 4" text-anchor="end">{{ tick.label }}</text></g>
          <text v-for="tick in model.xTicks" :key="'x' + tick.x" :x="tick.x" :y="height - 6" :text-anchor="tick.x > width - 34 ? 'end' : 'middle'">{{ tick.label }}</text>
        </g>
        <path v-for="(d, i) in model.band" :key="'b' + i" :d="d" class="gx-hchart__band" />
        <g v-for="line in model.lines" :key="line.label" :class="'gx-hchart__ref gx-hchart__ref--' + (line.tone || 'warning')">
          <line :x1="model.pad.left" :x2="width - model.pad.right" :y1="line.y" :y2="line.y" /><text :x="model.pad.left + 4" :y="line.y - 4">{{ line.label }}</text>
        </g>
        <g v-for="s in model.series" :key="s.key" :style="{ '--series': s.color }">
          <path v-if="s.path" :d="s.path" class="gx-hchart__line" />
          <circle v-for="(dot, i) in s.dots" :key="i" :cx="dot.cx" :cy="dot.cy" r="4" class="gx-hchart__dot" />
        </g>
        <line v-if="hoverX !== null" :x1="hoverX" :x2="hoverX" :y1="model.pad.top" :y2="height - model.pad.bottom" class="gx-hchart__cursor" />
      </svg>
      <div class="gx-hchart__legend"><span v-for="s in series" :key="s.key" :style="{ '--series': s.color }"><i :class="{ 'gx-hchart__swatch--dots': s.dots }"></i>{{ s.label }}</span></div>
      <p class="gx-hchart__readout" aria-live="off">{{ readout || 'Touch or hover the chart for values.' }}</p>
    </figure>`,
}

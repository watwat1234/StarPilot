import assert from "node:assert/strict"
import { niceTicks, timeTicks, downsample, findBreaks, segments, buildChart, nearest } from "../web/js/history-chart.js"
import { DeviceHistory, normalizeHistory, timeRange, batteryModel, thermalModel, volts, degrees, duration, endReason } from "../web/js/device-history.js"

// Chart helpers
assert.deepEqual(niceTicks(11.9, 13.1), [12, 12.5, 13])
assert.deepEqual(niceTicks(5, 5), [5])
const day = 86400
const ticks = timeTicks(1_700_000_000, 1_700_000_000 + 30 * day)
assert.ok(ticks.length >= 2 && ticks.length <= 8)
assert.ok(ticks.every((t, i) => i === 0 || t > ticks[i - 1]))
assert.deepEqual(timeTicks(100, 100), [100])

const rows = Array.from({ length: 1000 }, (_, i) => ({ t: i, mid: i, lo: i - 1, hi: i + 1 }))
const binned = downsample(rows, 0, 1000, 100)
assert.ok(binned.length <= 100)
assert.equal(Math.min(...binned.map((r) => r.lo)), -1)
assert.equal(Math.max(...binned.map((r) => r.hi)), 1000)
assert.equal(downsample(rows.slice(0, 5), 0, 1000, 100).length, 5)

assert.deepEqual(segments([[0, 1], [10, 1], [5000, 1]], [2500]).map((r) => r.length), [2, 1])
assert.deepEqual(segments([[0, 1], [10, 1]], [-5, 20]).map((r) => r.length), [2])
assert.deepEqual(segments([[0, 1], [10, 1]], [4, 6]).map((r) => r.length), [1, 1])
assert.deepEqual(segments([], [100]), [])
const span = (ts_start, ts_end) => ({ ts_start, ts_end })
assert.deepEqual(findBreaks([], 900), [])
assert.deepEqual(findBreaks([span(0, 600), span(600, 1200), span(2100, 2700), span(5000, 5600)], 900), [3850])
assert.deepEqual(findBreaks([span(0, 9000), span(100, 700), span(9100, 9700)], 900), []) // overlapping rows
// one column spans the break at 500: the rows on its two sides stay apart
assert.deepEqual(downsample([{ t: 400, mid: 1, lo: 1, hi: 1 }, { t: 450, mid: 3, lo: 3, hi: 3 }, { t: 600, mid: 9, lo: 9, hi: 9 }], 0, 1000, 1, [500]).map((r) => r.mid), [2, 9])

const chart = buildChart({ width: 390, height: 200, from: 0, to: 1000, series: [{ key: "a", points: [[0, 12], [500, 13]] }, { key: "one", points: [[900, 12.5]] }], lines: [{ y: 11.8, label: "Cutoff" }] })
assert.ok(chart.series[0].path.startsWith("M"))
assert.equal(chart.series[1].dots.length, 1)
assert.ok(chart.lines[0].y > chart.y(12))
// a lone reading between two shutdowns still draws something
const lone = buildChart({ width: 390, height: 200, from: 0, to: 1000, breaks: [250, 750], series: [{ key: "a", points: [[0, 12], [100, 12], [500, 13], [900, 12], [1000, 12]] }] })
assert.deepEqual(lone.series[0].path.split("M").slice(1).map((run) => run.split("L").length), [2, 2, 2])
assert.ok(chart.yTicks.every((t) => t.y >= 0 && t.y <= 200))
const empty = buildChart({ width: 390, height: 200, from: 0, to: 1000, series: [] })
assert.ok(empty.yTicks.length >= 1)
assert.deepEqual(nearest([{ key: "a", points: [[0, 1], [100, 2]] }], 90, 20).map((p) => p.v), [2])
assert.deepEqual(nearest([{ key: "a", points: [[0, 1]] }], 500, 20), [])

// Formatting
assert.equal(volts(12.345), "12.35 V")
assert.equal(volts(null), "—")
assert.equal(degrees(NaN), "—")
assert.equal(duration(90), "2 min")
assert.equal(duration(3 * 3600 + 120), "3 h 02 m")
assert.equal(duration(-1), "—")
assert.equal(duration(47 * 3600), "47 h 00 m")
assert.equal(duration(72 * 3600), "3 days")
assert.equal(endReason({ end_reason: null }), "In progress")
assert.equal(endReason({ end_reason: "ignition" }), "Ignition")

// Reply handling
assert.throws(() => normalizeHistory(null))
assert.throws(() => normalizeHistory({ samples: {}, sessions: [] }))
const history = normalizeHistory({
  metric: "battery", days: 30, cutoffV: 11.8, thermalLimits: { dangerC: 75, overheatedC: 96, parkedFanCapPct: 30 },
  samples: [
    { ts_start: 0, ts_end: 600, onroad: false, v_min: 12.1, v_mean: 12.4, v_max: 12.8, soc_mean: 50, soc_max: 60 },
    { ts_start: 600, ts_end: 1200, onroad: false, v_min: 11.9, v_mean: 12.2, v_max: 12.3, soc_mean: 55, soc_max: 70 },
    { ts_start: "bad", ts_end: 5 }, null,
  ],
  sessions: [
    { id: 1, kind: "park", start_ts: 0, end_ts: 20000, v_at_1h: 12.6, v_at_3h: 12.5, v_at_6h: null, soc_max: 70, s_hot: 120, self_heat_mean: 4, end_reason: "shutdown" },
    { id: 2, kind: "drive", start_ts: 20000, end_ts: 21000, soc_max: 65 },
    { id: 3, kind: "park", start_ts: 21000, end_ts: 21100 },
  ],
})
assert.equal(history.samples.length, 2)
assert.equal(history.limits.parkedFanCapPct, 30)
const range = timeRange(history)
assert.deepEqual(range, { from: 0, to: 21100 })
assert.deepEqual(timeRange({ samples: [], sessions: [] }), null)
const battery = batteryModel(history, range)
assert.equal(battery.lowest, 11.9)
assert.deepEqual([battery.latestHours, battery.latestVolts], [3, 12.5])
// an engine start is not the lowest parked voltage
assert.equal(batteryModel({ ...history, samples: [...history.samples, { ts_start: 1200, ts_end: 1260, onroad: true, v_min: 9.6, v_mean: 13, v_max: 14 }] }, range).lowest, 11.9)
// the newest park with a mark wins, whatever the order, and the mark's age is named
const newer = { id: 9, kind: "park", start_ts: 500000, end_ts: 505000, rest_start_ts: 500900, v_at_1h: 12.3, v_at_3h: null, v_at_6h: null }
const two = batteryModel({ ...history, sessions: [newer, ...history.sessions] }, range)
assert.deepEqual([two.latest.id, two.latestHours, two.latestVolts], [9, 1, 12.3])
assert.equal(two.restSeries[0].points[1][0], 500900 + 3600) // timed from the start of the rest, not of the park
// 90 days of 16 h on, 8 h off: every night is a gap although a column is over 5 h wide
const nights = Array.from({ length: 90 }, (_, d) => Array.from({ length: 96 }, (_, i) => ({ ts_start: d * day + i * 600, ts_end: d * day + (i + 1) * 600, onroad: false, v_min: 12, v_mean: 12.2, v_max: 12.4, soc_mean: 50, soc_max: 60, intake_mean: 30 }))).flat()
for (const make of [batteryModel, thermalModel]) {
  const long = make({ ...history, samples: nights, sessions: [] }, { from: 0, to: 90 * day })
  assert.equal(long.breaks.length, 89)
  for (const s of long.series) assert.equal(segments(s.points, long.breaks).length, 90)
  assert.ok(long.series[0].points.length <= 400 + 90)
}
assert.equal(battery.parkCount, 2)
assert.equal(battery.driveCount, 1)
assert.equal(battery.latest.id, 1)
assert.deepEqual(battery.restSeries.map((s) => s.key), ["v_at_1h", "v_at_3h"])
assert.equal(battery.restSeries[0].points[0][0], 3600)
const thermal = thermalModel(history, range)
assert.equal(thermal.peak, 70)
assert.equal(thermal.hottestPark, 70)
assert.equal(thermal.hotSeconds, 120)
assert.equal(thermal.selfHeat, 4)
assert.equal(thermal.parkSeries.length, 1)
assert.equal(thermal.series.length, 1)

// Loading: a failed load can be retried from the same button, and a metric switch drops the other metric's rows
const page = { ...DeviceHistory.data(), generation: 0, unauthorized() { this.signedOut = true }, ...DeviceHistory.methods }
let calls = 0
const reply = (status, body = {}) => { globalThis.fetch = async () => { calls++; return { ok: status === 200, status, json: async () => body } } }
const settle = () => new Promise((resolve) => setTimeout(resolve, 0))
reply(503, { error: "x" })
await page.load()
assert.deepEqual([page.status, page.history, page.error], ["unavailable", null, "Device history could not be loaded."])
reply(200, { metric: "battery", days: 30, samples: [], sessions: [] })
page.pick("battery", 30)
await settle()
assert.deepEqual([calls, page.status, page.error], [2, "ready", ""])
page.pick("battery", 30) // loaded: the pressed button does nothing
await settle()
assert.equal(calls, 2)
page.pick("battery", 7)
assert.notEqual(page.history, null) // a new range keeps the old chart until the reply
await settle()
page.pick("thermal", 7)
assert.equal(page.history, null)
await settle()
assert.deepEqual([calls, page.status], [4, "ready"])
reply(401)
await page.load()
assert.equal(page.signedOut, true)

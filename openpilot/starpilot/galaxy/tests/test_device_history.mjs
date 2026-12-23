import assert from "node:assert/strict"
import { niceTicks, timeTicks, downsample, segments, buildChart, nearest } from "../web/js/history-chart.js"
import { normalizeHistory, timeRange, batteryModel, thermalModel, volts, degrees, duration, endReason } from "../web/js/device-history.js"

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

assert.deepEqual(segments([[0, 1], [10, 1], [5000, 1]], 100).map((r) => r.length), [2, 1])
assert.deepEqual(segments([], 100), [])

const chart = buildChart({ width: 390, height: 200, from: 0, to: 1000, series: [{ key: "a", points: [[0, 12], [500, 13]] }, { key: "one", points: [[900, 12.5]] }], lines: [{ y: 11.8, label: "Cutoff" }] })
assert.ok(chart.series[0].path.startsWith("M"))
assert.equal(chart.series[1].dots.length, 1)
assert.ok(chart.lines[0].y > chart.y(12))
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
assert.equal(endReason({ end_reason: null }), "In progress")
assert.equal(endReason({ end_reason: "ignition" }), "Ignition")

// Reply handling
assert.throws(() => normalizeHistory(null))
assert.throws(() => normalizeHistory({ samples: {}, sessions: [] }))
const history = normalizeHistory({
  metric: "battery", days: 30, cutoffV: 11.8, thermalLimits: { dangerC: 75, overheatedC: 96, parkedFanCapPct: 30 },
  samples: [
    { ts_start: 0, ts_end: 600, v_min: 12.1, v_mean: 12.4, v_max: 12.8, soc_mean: 50, soc_max: 60 },
    { ts_start: 600, ts_end: 1200, v_min: 11.9, v_mean: 12.2, v_max: 12.3, soc_mean: 55, soc_max: 70 },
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

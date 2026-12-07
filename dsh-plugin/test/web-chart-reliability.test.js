import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { reliabilityChart } from '../../core/janus/web/chart-reliability.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO = resolve(HERE, '..', '..')
const RELIABILITY_SOURCE = resolve(
  REPO,
  'core',
  'janus',
  'web',
  'chart-reliability.js',
)
const AS_OF = '2026-12-01T00:00:00Z'

// The reliability diagram is a measurement, not decoration.

function reliabilityBuckets() {
  return [
    {
      bin_lower: 0,
      bin_upper: 0.1,
      count: 0,
      mean_predicted: null,
      observed_frequency: null,
    },
    {
      bin_lower: 0.1,
      bin_upper: 0.2,
      count: 2,
      mean_predicted: 0.15,
      observed_frequency: 0.5,
    },
    {
      bin_lower: 0.7,
      bin_upper: 0.8,
      count: 8,
      mean_predicted: 0.75,
      observed_frequency: 0.5,
    },
  ]
}

test('the reliability diagram draws the diagonal and one dot per populated bucket', () => {
  const view = reliabilityChart(AS_OF, reliabilityBuckets())
  assert.equal(view.state, 'ok')
  assert.equal(view.points, 2)
  assert.match(view.svg, /class="diagonal"/)
  assert.match(view.svg, /data-gap="under"/)
  assert.match(view.svg, /data-gap="over"/)
  assert.match(view.svg, /n=8/)
})

test('a larger sample draws a larger dot', () => {
  const view = reliabilityChart(AS_OF, reliabilityBuckets())
  const over = view.svg.match(/data-gap="over"[^>]*r="([\d.]+)"/)[1]
  const under = view.svg.match(/data-gap="under"[^>]*r="([\d.]+)"/)[1]
  assert.ok(Number(over) > Number(under))
  // Area, not diameter: count 2 of max 8 must draw 3 + 6 * sqrt(2 / 8) = 6.00.
  assert.equal(under, '6.00')
  assert.equal(over, '9.00')
})

test('the y axis maps observed 0 to the bottom and 1 to the top', () => {
  const view = reliabilityChart(AS_OF, [
    {
      bin_lower: 0.7,
      bin_upper: 0.8,
      count: 8,
      mean_predicted: 0.75,
      observed_frequency: 0.25,
    },
  ])
  assert.equal(view.state, 'ok')
  // y(0.25) = 44 + (1 - 0.25) * 272 = 248.00; an inverted mapping gives 112.00.
  assert.match(view.svg, /data-gap="over"[^>]*cy="248\.00"/)
})

test('the caption names the as-of instant on the drawing', () => {
  const view = reliabilityChart(AS_OF, reliabilityBuckets())
  assert.equal(view.state, 'ok')
  assert.equal(view.asOf, AS_OF)
  assert.match(view.svg, /data-as-of="2026-12-01T00:00:00Z"/)
  assert.match(view.svg, /<title>Reliability diagram at 2026-12-01T00:00:00Z<\/title>/)
  assert.match(view.svg, /as-of=2026-12-01T00:00:00Z/)
})

test('the reliability drawing is deterministic', () => {
  const first = reliabilityChart(AS_OF, reliabilityBuckets())
  const second = reliabilityChart(AS_OF, reliabilityBuckets())
  assert.equal(first.state, 'ok')
  assert.equal(first.svg, second.svg)
})

test('an empty bucket list is an explicit empty state without an instant claim', () => {
  const view = reliabilityChart(AS_OF, [])
  assert.equal(view.state, 'empty')
  assert.match(view.message, /settled/)
  assert.equal(view.asOf, undefined)
  assert.equal(view.svg, undefined)
})

test('buckets with no settled forecast are not_materialized', () => {
  const view = reliabilityChart(AS_OF, [
    {
      bin_lower: 0,
      bin_upper: 0.1,
      count: 0,
      mean_predicted: null,
      observed_frequency: null,
    },
  ])
  assert.equal(view.state, 'not_materialized')
  assert.match(view.message, /settled/)
  assert.equal(view.svg, undefined)
})

test('a probability outside [0, 1] is an error, not a clamped dot', () => {
  const buckets = reliabilityBuckets()
  buckets[1].mean_predicted = 1.2
  const view = reliabilityChart(AS_OF, buckets)
  assert.equal(view.state, 'error')
  assert.match(view.message, /\[0, 1\]/)
})

test('an observed frequency outside [0, 1] is an error, not a clamped dot', () => {
  const buckets = reliabilityBuckets()
  buckets[1].observed_frequency = 1.2
  const view = reliabilityChart(AS_OF, buckets)
  assert.equal(view.state, 'error')
  assert.match(view.message, /\[0, 1\]/)
})

test('a missing as-of selector is refused, not drawn', () => {
  const view = reliabilityChart(undefined, reliabilityBuckets())
  assert.equal(view.state, 'error')
  assert.match(view.message, /as-of selector/)
  assert.equal(view.svg, undefined)
})

test('a timezone-less as-of selector is refused', () => {
  const view = reliabilityChart('2026-12-01T00:00:00', reliabilityBuckets())
  assert.equal(view.state, 'error')
  assert.match(view.message, /timezone offset/)
  assert.equal(view.svg, undefined)
})

test('buckets must be an array', () => {
  assert.equal(reliabilityChart(AS_OF, undefined).state, 'error')
})

test('the renderer reads no clock and invents no random id', () => {
  const source = readFileSync(RELIABILITY_SOURCE, 'utf8')
  assert.doesNotMatch(source, /Date\.now\(|Math\.random\(|randomUUID/)
})

test('the reliability module imports no panel code and no console wiring', () => {
  const source = readFileSync(RELIABILITY_SOURCE, 'utf8')
  assert.doesNotMatch(source, /from ['"]\.\/chart\.js['"]/)
  assert.doesNotMatch(source, /from ['"]\.\/app\.js['"]/)
  assert.doesNotMatch(source, /^import\b/m)
})

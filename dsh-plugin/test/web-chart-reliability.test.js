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
  const view = reliabilityChart(reliabilityBuckets())
  assert.equal(view.state, 'ok')
  assert.equal(view.points, 2)
  assert.match(view.svg, /class="diagonal"/)
  assert.match(view.svg, /data-gap="under"/)
  assert.match(view.svg, /data-gap="over"/)
  assert.match(view.svg, /n=8/)
})

test('a larger sample draws a larger dot', () => {
  const view = reliabilityChart(reliabilityBuckets())
  const over = view.svg.match(/data-gap="over"[^>]*r="([\d.]+)"/)[1]
  const under = view.svg.match(/data-gap="under"[^>]*r="([\d.]+)"/)[1]
  assert.ok(Number(over) > Number(under))
})

test('the reliability drawing is deterministic', () => {
  const first = reliabilityChart(reliabilityBuckets())
  const second = reliabilityChart(reliabilityBuckets())
  assert.equal(first.state, 'ok')
  assert.equal(first.svg, second.svg)
})

test('no populated bucket is an explicit empty state', () => {
  const view = reliabilityChart([
    {
      bin_lower: 0,
      bin_upper: 0.1,
      count: 0,
      mean_predicted: null,
      observed_frequency: null,
    },
  ])
  assert.equal(view.state, 'empty')
  assert.match(view.message, /settled/)
})

test('a probability outside [0, 1] is an error, not a clamped dot', () => {
  const buckets = reliabilityBuckets()
  buckets[1].mean_predicted = 1.2
  const view = reliabilityChart(buckets)
  assert.equal(view.state, 'error')
  assert.match(view.message, /\[0, 1\]/)
})

test('buckets must be an array', () => {
  assert.equal(reliabilityChart(undefined).state, 'error')
})

test('the renderer reads no clock and invents no random id', () => {
  const source = readFileSync(RELIABILITY_SOURCE, 'utf8')
  assert.doesNotMatch(source, /Date\.now\(|Math\.random\(|randomUUID/)
})

test('the reliability module imports no panel code', () => {
  const source = readFileSync(RELIABILITY_SOURCE, 'utf8')
  assert.doesNotMatch(source, /from ['"]\.\/chart\.js['"]/)
})

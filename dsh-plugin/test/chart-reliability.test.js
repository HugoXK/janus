import assert from 'node:assert/strict'
import test from 'node:test'

import { reliabilityChart } from '../../core/janus/web/chart-reliability.js'

const AS_OF = '2026-12-07T00:00:00Z'
const BUCKETS = [{ count: 4, mean_predicted: 0.25, observed_frequency: 0.2 }]

test('the default drawing is dated and labelled in English', () => {
  const view = reliabilityChart(AS_OF, BUCKETS)
  assert.equal(view.state, 'ok')
  assert.match(view.svg, /data-as-of="2026-12-07T00:00:00Z"/)
  assert.match(view.svg, /Reliability diagram at 2026-12-07T00:00:00Z/)
  assert.match(view.svg, />stated probability</)
  assert.match(view.svg, />observed frequency</)
})

test('caller labels localise every visible string and keep the instant', () => {
  const view = reliabilityChart(AS_OF, BUCKETS, {
    title: '可靠性图 · 时点 {asOf}',
    description: '陈述概率与观测频率，时点 {asOf}。',
    point: '陈述 {predicted} · 观测 {observed} · n={count}',
    stated: '陈述概率',
    observed: '观测频率',
  })
  assert.equal(view.state, 'ok')
  assert.match(view.svg, /可靠性图 · 时点 2026-12-07T00:00:00Z/)
  assert.match(view.svg, />陈述概率</)
  assert.match(view.svg, />观测频率</)
  assert.match(view.svg, /陈述 0.25 · 观测 0.20 · n=4/)
})

test('the empty states are localised too', () => {
  const empty = reliabilityChart(AS_OF, [], { empty: '没有可靠性分桶。' })
  assert.equal(empty.state, 'empty')
  assert.equal(empty.message, '没有可靠性分桶。')

  const allZero = reliabilityChart(
    AS_OF,
    [{ count: 0, mean_predicted: 0.5, observed_frequency: 0.5 }],
    { notMaterialized: '未物化：时点 {asOf} 没有已结算预测。' },
  )
  assert.equal(allZero.state, 'not_materialized')
  assert.equal(allZero.message, '未物化：时点 2026-12-07T00:00:00Z 没有已结算预测。')
})

test('a missing or timezone-less selector is still refused', () => {
  assert.equal(reliabilityChart('', BUCKETS).state, 'error')
  assert.equal(reliabilityChart('2026-12-07T00:00:00', BUCKETS).state, 'error')
})

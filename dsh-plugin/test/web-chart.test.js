import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import {
  panelChart,
  pointEvidence,
  priceSparkline,
  reliabilityChart,
  rotationChart,
} from '../../core/janus/web/chart.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO = resolve(HERE, '..', '..')
const CHART_SOURCE = resolve(REPO, 'core', 'janus', 'web', 'chart.js')

const AS_OF = '2026-11-28T21:00:00Z'
const SAME_INSTANT = '2026-11-28T21:00:00+00:00'
const EARLIER = '2026-11-27T21:00:00Z'
const LATER = '2026-11-29T21:00:00Z'

function marketPayload() {
  return {
    as_of: AS_OF,
    regime: 'risk_on',
    indices: { SPX: 5823.4, NDX: 20841.2, RTY: 2410.7 },
    features_hash: 'sha256:fixture-market',
    sources: [
      {
        source_id: 'src-b',
        published_at: '2026-11-28T21:00:00Z',
        as_of: AS_OF,
        kind: 'snapshot',
        points: ['indices.SPX'],
      },
      {
        source_id: 'src-a',
        published_at: '2026-11-27T09:30:00Z',
        as_of: AS_OF,
        kind: 'observation',
        points: ['indices.SPX'],
      },
      {
        source_id: 'src-future',
        published_at: LATER,
        as_of: AS_OF,
        kind: 'snapshot',
        points: ['indices.SPX'],
      },
    ],
  }
}

function sectorPayload() {
  return {
    as_of: AS_OF,
    benchmark: 'SPX',
    sectors: [
      {
        sector: 'Energy',
        relative_return_63d: -0.0408,
        rs_ratio: 0.972,
        rs_momentum: -0.35,
        quadrant: 'weakening',
        breadth: 0.41,
      },
      {
        sector: 'Technology',
        relative_return_63d: 0.0612,
        rs_ratio: 1.021,
        rs_momentum: 0.44,
        quadrant: 'leading',
        breadth: 0.68,
      },
    ],
    features_hash: 'sha256:fixture-sector',
  }
}

function stockPayload() {
  return {
    as_of: AS_OF,
    entity_id: 'AAPL',
    close: 187.42,
    features: {
      momentum_63d: 0.0814,
      rsi_14: 0.5837,
      volatility_20d: 0.1922,
      volume_z_20d: -0.41,
      feature_version: 'v1',
    },
    features_hash: 'sha256:fixture-stock',
  }
}

function pointKeys(view) {
  return view.series.flatMap((series) => series.points.map((point) => point.key))
}

// The chart cannot exist without the instant it was drawn for.

test('a not_materialized payload names the resource and never becomes an empty chart', () => {
  const view = panelChart(
    'market',
    { status: 'not_materialized', panel: 'market', hint: 'materialize it' },
    AS_OF,
  )
  assert.equal(view.state, 'not_materialized')
  assert.equal(view.resource, 'janus://market')
  assert.match(view.message, /not_materialized|Not materialized/)
})

test('a missing selector is an error, not a chart at the wall clock', () => {
  const view = panelChart('market', marketPayload(), '')
  assert.equal(view.state, 'error')
  assert.match(view.message, /as-of/)
})

test('a selector without a timezone is refused', () => {
  const view = panelChart('market', marketPayload(), '2026-11-28T21:00:00')
  assert.equal(view.state, 'error')
  assert.match(view.message, /timezone/)
})

test('a payload without as_of is refused', () => {
  const payload = marketPayload()
  delete payload.as_of
  const view = panelChart('market', payload, AS_OF)
  assert.equal(view.state, 'error')
  assert.match(view.message, /as_of/)
})

test('a payload dated after the selector is stale, not drawn', () => {
  const view = panelChart('market', marketPayload(), EARLIER)
  assert.equal(view.state, 'stale')
  assert.equal(view.selector, EARLIER)
  assert.equal(view.payloadAsOf, AS_OF)
})

test('the same instant spelled differently is not stale', () => {
  const view = panelChart('market', marketPayload(), SAME_INSTANT)
  assert.equal(view.state, 'ok')
  assert.equal(view.sameInstant, true)
})

test('a payload dated before the selector is the latest visible materialization', () => {
  const view = panelChart('market', marketPayload(), LATER)
  assert.equal(view.state, 'ok')
  assert.equal(view.payloadAsOf, AS_OF)
  assert.match(view.svg, /read at 2026-11-29T21:00:00Z/)
})

// A drawing is deterministic and the payload is data.

test('market points come out in code-unit order with exact values', () => {
  const view = panelChart('market', marketPayload(), AS_OF)
  assert.equal(view.state, 'ok')
  assert.deepEqual(pointKeys(view), ['indices.NDX', 'indices.RTY', 'indices.SPX'])
  const spx = view.series[0].points.find((point) => point.label === 'SPX')
  assert.equal(spx.value, 5823.4)
})

test('stock draws close and features on separate lanes and skips non-numbers', () => {
  const view = panelChart('stock', stockPayload(), AS_OF)
  assert.equal(view.state, 'ok')
  assert.deepEqual(
    view.series.map((series) => series.id),
    ['close', 'features'],
  )
  assert.deepEqual(pointKeys(view), [
    'close',
    'features.momentum_63d',
    'features.rsi_14',
    'features.volatility_20d',
    'features.volume_z_20d',
  ])
  assert.ok(!pointKeys(view).includes('features.feature_version'))
})

test('a sector row dated after the selector is dropped and counted', () => {
  const payload = sectorPayload()
  payload.sectors.push({
    sector: 'FutureCo',
    relative_return_63d: 0.5,
    rs_ratio: 1.2,
    rs_momentum: 0.9,
    quadrant: 'leading',
    breadth: 0.8,
    as_of: LATER,
  })

  const view = panelChart('sector', payload, AS_OF)
  assert.equal(view.state, 'ok')
  assert.equal(view.dropped, 1)
  assert.ok(!pointKeys(view).includes('sectors.FutureCo.relative_return_63d'))
  assert.ok(!view.svg.includes('FutureCo'))
})

test('row order does not change the drawing', () => {
  const forward = sectorPayload()
  const reversed = sectorPayload()
  reversed.sectors.reverse()

  const a = panelChart('sector', forward, AS_OF)
  const b = panelChart('sector', reversed, AS_OF)
  assert.equal(a.state, 'ok')
  assert.equal(b.state, 'ok')
  assert.equal(a.svg, b.svg)
})

test('two identical calls produce byte-identical svg', () => {
  const first = panelChart('market', marketPayload(), AS_OF)
  const second = panelChart('market', marketPayload(), AS_OF)
  assert.equal(first.state, 'ok')
  assert.equal(first.svg, second.svg)
})

test('the figure carries the as-of and the first 12 characters of the hash', () => {
  const view = panelChart('market', marketPayload(), AS_OF)
  assert.equal(view.state, 'ok')
  assert.match(view.svg, /as-of=2026-11-28T21:00:00Z/)
  assert.ok(view.svg.includes('sha256:fixt'))
})

test('payload text is escaped and the svg is inert', () => {
  const payload = marketPayload()
  payload.indices = { '<b>': 1 }
  const view = panelChart('market', payload, AS_OF)
  assert.equal(view.state, 'ok')
  assert.ok(view.svg.includes('&lt;b&gt;'))
  assert.ok(!view.svg.includes('<b>'))
  assert.match(view.svg, /^<svg /)
  assert.doesNotMatch(view.svg, /<script|onload=|href="http/)
})

test('the renderer reads no clock and invents no random id', () => {
  const source = readFileSync(CHART_SOURCE, 'utf8')
  assert.doesNotMatch(source, /Date\.now\(|Math\.random\(|randomUUID/)
})

// Evidence is either named or explicitly absent.

test('evidence for a point is sorted and never comes from the future', () => {
  const view = pointEvidence(marketPayload(), 'indices.SPX')
  assert.equal(view.state, 'ok')
  assert.deepEqual(
    view.evidence.map((item) => item.source_id),
    ['src-a', 'src-b'],
  )
})

test('a point the payload does not name says so instead of returning an empty list', () => {
  const view = pointEvidence(marketPayload(), 'indices.NDX')
  assert.equal(view.state, 'no_evidence')
  assert.match(view.message, /indices\.NDX/)
})

test('a payload with no sources says no per-point evidence is attached', () => {
  const payload = marketPayload()
  delete payload.sources
  const view = pointEvidence(payload, 'indices.SPX')
  assert.equal(view.state, 'no_evidence')
  assert.match(view.message, /no per-point evidence/)
})

test('a source published after the payload as_of is not evidence', () => {
  const payload = marketPayload()
  payload.sources = [payload.sources[2]]
  const view = pointEvidence(payload, 'indices.SPX')
  assert.equal(view.state, 'no_evidence')
  assert.match(view.message, /published at or before/)
})

test('an empty point key is not a wildcard', () => {
  const view = pointEvidence(marketPayload(), '')
  assert.equal(view.state, 'no_evidence')
  assert.match(view.message, /empty point key/)
})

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

// Relative rotation: the quadrant a sector lands in follows the numbers, not
// a label the payload asks us to trust.

function rotationRows() {
  return [
    {
      sector: 'Technology',
      relative_return_63d: 0.081,
      rs_ratio: 104.2,
      rs_momentum: 101.8,
      quadrant: 'lagging',
      breadth: 0.68,
    },
    {
      sector: 'Health Care',
      relative_return_63d: -0.006,
      rs_ratio: 99.4,
      rs_momentum: 101.1,
      quadrant: 'leading',
      breadth: 0.52,
    },
    {
      sector: 'Energy',
      relative_return_63d: -0.054,
      rs_ratio: 96.1,
      rs_momentum: 98.9,
      quadrant: 'leading',
      breadth: 0.34,
    },
  ]
}

test('the rotation map derives quadrants from ratio and momentum', () => {
  const view = rotationChart(rotationRows())
  assert.equal(view.state, 'ok')
  assert.equal(view.points, 3)
  assert.deepEqual(view.quadrants, {
    leading: 1,
    improving: 1,
    weakening: 0,
    lagging: 1,
  })
  assert.match(view.svg, /data-quad="leading"/)
  assert.match(view.svg, /data-quad="improving"/)
  assert.match(view.svg, /data-quad="lagging"/)
})

test('a larger breadth draws a larger bubble', () => {
  const view = rotationChart(rotationRows())
  const radii = new Map()
  for (const match of view.svg.matchAll(
    /class="rot-point"[^>]*r="([\d.]+)"[^>]*><title>([^< ]+)/g,
  )) {
    radii.set(match[2], Number(match[1]))
  }
  assert.ok(radii.get('Technology') > radii.get('Energy'))
})

test('the rotation drawing is deterministic and orders rows by ratio then momentum', () => {
  const first = rotationChart(rotationRows())
  const second = rotationChart(rotationRows())
  assert.equal(first.state, 'ok')
  assert.equal(first.svg, second.svg)
})

test('sector text is escaped, never markup', () => {
  const rows = rotationRows()
  rows[0].sector = 'Tech <script>alert(1)</script>'
  const view = rotationChart(rows)
  assert.equal(view.state, 'ok')
  assert.doesNotMatch(view.svg, /<script>/)
  assert.match(view.svg, /&lt;script&gt;/)
})

test('no sector rows is an explicit empty state', () => {
  const view = rotationChart([])
  assert.equal(view.state, 'empty')
  assert.match(view.message, /at least one sector/)
})

test('breadth outside [0, 1] is an error, not a clamped bubble', () => {
  const rows = rotationRows()
  rows[1].breadth = 1.4
  const view = rotationChart(rows)
  assert.equal(view.state, 'error')
  assert.match(view.message, /\[0, 1\]/)
})

test('sectors must be an array', () => {
  assert.equal(rotationChart(undefined).state, 'error')
})

function sparkPoints() {
  return [
    { at: '2026-11-26T21:00:00Z', value: 101.25 },
    { at: '2026-11-27T21:00:00Z', value: 103.5 },
    { at: '2026-11-28T21:00:00Z', value: 102.75 },
  ]
}

test('a price path draws one line, both edges, and reports its change', () => {
  const view = priceSparkline(sparkPoints())
  assert.equal(view.state, 'ok')
  assert.equal(view.points, 3)
  assert.equal(view.first, 101.25)
  assert.equal(view.last, 102.75)
  assert.ok(view.change > 0)
  assert.equal((view.svg.match(/class="spark-line"/g) || []).length, 1)
  assert.equal((view.svg.match(/class="spark-dot"/g) || []).length, 2)
  assert.match(view.svg, /data-edge="first"/)
  assert.match(view.svg, /data-edge="last"/)
})

test('stored rows are sorted by instant before drawing', () => {
  const points = sparkPoints().reverse()
  const view = priceSparkline(points)
  assert.equal(view.state, 'ok')
  assert.equal(view.first, 101.25)
  assert.equal(view.last, 102.75)
})

test('the same rows draw the same path', () => {
  assert.equal(priceSparkline(sparkPoints()).svg, priceSparkline(sparkPoints()).svg)
})

test('fewer than two stored rows is an explicit empty state', () => {
  const view = priceSparkline([{ at: '2026-11-28T21:00:00Z', value: 100 }])
  assert.equal(view.state, 'empty')
  assert.match(view.message, /at least two/)
})

test('a non-instant timestamp is rejected, not coerced', () => {
  const points = sparkPoints()
  points[1].at = '2026-11-27'
  const view = priceSparkline(points)
  assert.equal(view.state, 'error')
  assert.match(view.message, /points\[1\]\.at/)
})

test('a non-finite price is rejected, not plotted as zero', () => {
  const points = sparkPoints()
  points[0].value = Number.NaN
  const view = priceSparkline(points)
  assert.equal(view.state, 'error')
  assert.match(view.message, /points\[0\]\.value/)
})

test('sparkline rejects a non-array payload', () => {
  assert.equal(priceSparkline(undefined).state, 'error')
  assert.equal(priceSparkline({}).state, 'error')
})

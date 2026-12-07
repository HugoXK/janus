import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import {
  panelChart,
  pointEvidence,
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

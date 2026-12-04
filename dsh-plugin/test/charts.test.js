import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { drillDown, renderChart, renderProvenance } from '../dist/charts.js'
import { descriptorFor, readFixtures } from '../dist/demo.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = resolve(HERE, '..')
const REPO = resolve(ROOT, '..')

const fixtures = readFixtures(resolve(ROOT, 'fixtures', 'panels.json'))

// The payload's own instant, and the same instant spelled differently: the
// as-of gate compares parsed ISO instants, never string prefixes.
const PAYLOAD_AS_OF = '2026-11-28T21:00:00+00:00'
const SAME_INSTANT = '2026-11-28T21:00:00Z'
const EARLIER = '2026-11-27T21:00:00Z'

const market = descriptorFor('market')
const sector = descriptorFor('sector')
const stock = descriptorFor('stock')

function clone(value) {
  return structuredClone(value)
}

function basePayload(resource) {
  return clone(fixtures.panels[resource])
}

/**
 * Per-panel fixtures carry their own evidence: one point with two usable
 * sources plus one future-dated source (must be filtered out of `ok`), and one
 * point deliberately without any source, which must answer `no_evidence`.
 */
function marketFixture() {
  const payload = basePayload('janus://market')
  payload.sources = [
    {
      source_id: 'src-future',
      published_at: '2026-12-05T14:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'observation',
      points: ['indices.SPX'],
    },
    {
      source_id: 'src-b',
      published_at: '2026-11-27T14:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'observation',
      points: ['indices.SPX'],
    },
    {
      source_id: 'src-a',
      published_at: '2026-11-26T14:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'snapshot',
      points: ['indices.SPX'],
    },
  ]
  return payload
}

function sectorFixture() {
  const payload = basePayload('janus://sector')
  payload.sources = [
    {
      source_id: 'src-sector',
      published_at: '2026-11-27T09:30:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'observation',
      points: ['sectors.Technology.relative_return_63d'],
    },
  ]
  return payload
}

function stockFixture() {
  const payload = basePayload('janus://stock')
  payload.sources = [
    {
      source_id: 'src-stock',
      published_at: '2026-11-27T20:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'feature_materialization',
      points: ['features.rsi_14'],
    },
  ]
  return payload
}

function seriesKeys(view) {
  return view.series.flatMap((series) => series.points.map((point) => point.key))
}

// AC1 — the as-of gate: no selector, no chart; four explicit states.

test('ac1: the same payload with two as-of values is ok once and stale once', () => {
  const payload = marketFixture()

  const ok = renderChart(market, payload, { asOf: SAME_INSTANT })
  assert.equal(ok.state, 'ok')

  const stale = renderChart(market, payload, { asOf: EARLIER })
  assert.equal(stale.state, 'stale')
  assert.equal(stale.selector, EARLIER)
  assert.equal(stale.payloadAsOf, PAYLOAD_AS_OF)
  assert.match(stale.message, /as-of/)
})

test('ac1: a missing as-of is an error, not an empty chart', () => {
  const view = renderChart(market, marketFixture(), {})
  assert.equal(view.state, 'error')
  assert.match(view.message, /as-of/)
})

test('ac1: a payload without as_of is an error', () => {
  const payload = marketFixture()
  delete payload.as_of
  const view = renderChart(market, payload, { asOf: SAME_INSTANT })
  assert.equal(view.state, 'error')
  assert.match(view.message, /as_of/)
})

test('ac1: a future row is dropped and counted, never drawn', () => {
  const payload = sectorFixture()
  payload.sectors.push({
    sector: 'FutureCo',
    relative_return_63d: 0.5,
    rs_ratio: 1.2,
    rs_momentum: 0.9,
    quadrant: 'leading',
    breadth: 0.8,
    as_of: '2026-12-02T00:00:00Z',
  })

  const view = renderChart(sector, payload, { asOf: SAME_INSTANT })
  assert.equal(view.state, 'ok')
  assert.equal(view.dropped, 1)
  assert.ok(seriesKeys(view).length > 0)
  assert.ok(!seriesKeys(view).includes('sectors.FutureCo.relative_return_63d'))
  assert.ok(!view.svg.includes('FutureCo'))
})

test('ac1: not_materialized reuses the panel state and names the resource', () => {
  const view = renderChart(market, fixtures.not_materialized['janus://market'], {
    asOf: SAME_INSTANT,
  })
  assert.equal(view.state, 'not_materialized')
  assert.equal(view.resource, 'janus://market')
})

// AC2 — deterministic inline SVG.

test('ac2: two identical calls produce byte-identical svg', () => {
  const payload = sectorFixture()
  const first = renderChart(sector, payload, { asOf: SAME_INSTANT })
  const second = renderChart(sector, payload, { asOf: SAME_INSTANT })
  assert.equal(first.state, 'ok')
  assert.equal(first.svg, second.svg)
})

test('ac2: row order in the payload does not change the drawing', () => {
  const forward = sectorFixture()
  const reversed = sectorFixture()
  reversed.sectors.reverse()
  const rotated = sectorFixture()
  rotated.sectors.push(rotated.sectors.shift())
  const a = renderChart(sector, forward, { asOf: SAME_INSTANT })
  const b = renderChart(sector, reversed, { asOf: SAME_INSTANT })
  const c = renderChart(sector, rotated, { asOf: SAME_INSTANT })
  assert.equal(a.state, 'ok')
  assert.equal(b.state, 'ok')
  assert.equal(c.state, 'ok')
  assert.equal(a.svg, b.svg)
  assert.equal(a.svg, c.svg)
  assert.deepEqual(
    a.series.flatMap((series) => series.points.map((point) => point.key)),
    b.series.flatMap((series) => series.points.map((point) => point.key)),
  )
})

test('ac2: the figure carries the as-of and the first 12 characters of the features hash', () => {
  const payload = marketFixture()
  const view = renderChart(market, payload, { asOf: SAME_INSTANT })
  assert.match(view.svg, /as-of=/)
  assert.ok(view.svg.includes(payload.features_hash.slice(0, 12)))
})

test('ac2: the svg is inline and inert', () => {
  const view = renderChart(stock, stockFixture(), { asOf: SAME_INSTANT })
  assert.equal(view.state, 'ok')
  assert.match(view.svg, /^<svg /)
  assert.doesNotMatch(view.svg, /<script|onload=|href="http/)
})

test('ac2: the renderer reads no clock and invents no random id', () => {
  const source = readFileSync(resolve(ROOT, 'src', 'charts.ts'), 'utf8')
  assert.doesNotMatch(source, /Date\.now\(|Math\.random\(|randomUUID/)
})

// AC3 — drill-down: evidence or an explicit no_evidence.

test('ac3: a point with evidence returns it sorted, and never from the future', () => {
  const payload = marketFixture()
  const view = drillDown(payload, 'indices.SPX')
  assert.equal(view.state, 'ok')
  assert.ok(Array.isArray(view.evidence))
  assert.equal(view.evidence.length, 2)
  assert.deepEqual(
    view.evidence.map((item) => item.source_id),
    ['src-a', 'src-b'],
  )
  for (const item of view.evidence) {
    assert.ok(item.published_at <= payload.as_of, `${item.source_id} published after as_of`)
    assert.ok(item.as_of)
    assert.ok(item.kind)
  }
})

test('ac3: a point without evidence says so instead of returning an empty array', () => {
  const payload = marketFixture()
  const view = drillDown(payload, 'indices.NDX')
  assert.equal(view.state, 'no_evidence')
  assert.notEqual(view.state, 'ok')
  assert.match(view.message, /indices\.NDX/)
  assert.match(view.message, /janus:\/\/market/)
})

test('ac3: all three panels have one point with evidence and one without', () => {
  const cases = [
    [marketFixture(), 'indices.SPX', 'indices.NDX', 'janus://market'],
    [
      sectorFixture(),
      'sectors.Technology.relative_return_63d',
      'sectors.Energy.relative_return_63d',
      'janus://sector',
    ],
    [stockFixture(), 'features.rsi_14', 'features.momentum_63d', 'janus://stock'],
  ]

  for (const [payload, withEvidence, withoutEvidence, resource] of cases) {
    const ok = drillDown(payload, withEvidence)
    assert.equal(ok.state, 'ok', `${resource} ${withEvidence}`)
    assert.ok(ok.evidence.length >= 1)

    const missing = drillDown(payload, withoutEvidence)
    assert.equal(missing.state, 'no_evidence', `${resource} ${withoutEvidence}`)
    assert.match(missing.message, new RegExp(withoutEvidence.replaceAll('.', '\\.')))
    assert.match(missing.message, new RegExp(resource.replaceAll('/', '\\/')))
  }
})

// AC4 — provenance panel.

function provenancePayload(order) {
  const payload = marketFixture()
  const sources = [
    { source_id: 'src-b', published_at: '2026-11-27T14:00:00Z', as_of: PAYLOAD_AS_OF, kind: 'observation' },
    { source_id: 'src-a', published_at: '2026-11-26T14:00:00Z', as_of: PAYLOAD_AS_OF, kind: 'snapshot' },
  ]
  payload.sources = order === 'reversed' ? sources.reverse() : sources
  return payload
}

test('ac4: provenance starts with as_of and features_hash and sorts sources by id', () => {
  const forward = renderProvenance(provenancePayload('forward'))
  assert.equal(forward.state, 'ok')
  assert.match(forward.lines[0], /^as_of=/)
  assert.match(forward.lines[1], /^features_hash=/)
  assert.ok(forward.lines.some((line) => line.includes('src-a')))
  assert.ok(
    forward.lines.findIndex((line) => line.includes('src-a')) <
      forward.lines.findIndex((line) => line.includes('src-b')),
  )

  const reversed = renderProvenance(provenancePayload('reversed'))
  assert.deepEqual(reversed.lines, forward.lines)
})

test('ac4: a payload without as_of is an error, not an empty panel', () => {
  const payload = marketFixture()
  delete payload.as_of
  const view = renderProvenance(payload)
  assert.equal(view.state, 'error')
  assert.equal(view.message, 'as-of missing')
})

// AC5 — the test lane is wired into the package scripts.

test('ac5: npm test runs the compiled chart tests and adds no dependency', () => {
  const pkg = JSON.parse(readFileSync(resolve(ROOT, 'package.json'), 'utf8'))
  assert.equal(pkg.scripts.test, 'node --test cron.test.js test/*.test.js')
  assert.deepEqual(Object.keys(pkg.dependencies ?? {}), [])
  assert.deepEqual(Object.keys(pkg.devDependencies).sort(), ['@types/node', 'typescript'])
})

// AC6 — the contract is documented where the other panel contracts live.

test('ac6: docs/MCP.md documents charts, drill-down and the no_evidence shape', () => {
  const doc = readFileSync(resolve(REPO, 'docs', 'MCP.md'), 'utf8')
  assert.match(doc, /## Charts and drill-down/)
  assert.match(doc, /no_evidence/)
})

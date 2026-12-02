import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { drillDown, renderChart } from '../dist/charts.js'
import { descriptorFor, readFixtures } from '../dist/demo.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = resolve(HERE, '..')
const REPO = resolve(ROOT, '..')

const fixtures = readFixtures(resolve(ROOT, 'fixtures', 'panels.json'))
const sector = descriptorFor('sector')

// The payload's own instant, and the same instant spelled differently: the
// as-of gate compares parsed ISO instants, never string prefixes.
const PAYLOAD_AS_OF = '2026-11-28T21:00:00+00:00'
const SAME_INSTANT = '2026-11-28T21:00:00Z'
const EARLIER = '2026-11-27T21:00:00Z'

/**
 * The sector fixture plus the evidence refs a materialized payload would
 * carry: Technology has two usable sources and one future-dated source (which
 * must be filtered out), while Energy has none and must answer `no_evidence`.
 */
function sectorFixture() {
  const payload = structuredClone(fixtures.panels['janus://sector'])
  payload.sources = [
    {
      source_id: 'src-future',
      published_at: '2026-12-05T14:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'observation',
      points: ['sectors.Technology.relative_return_63d'],
    },
    {
      source_id: 'src-b',
      published_at: '2026-11-27T14:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'observation',
      points: ['sectors.Technology.relative_return_63d'],
    },
    {
      source_id: 'src-a',
      published_at: '2026-11-26T14:00:00Z',
      as_of: PAYLOAD_AS_OF,
      kind: 'snapshot',
      points: ['sectors.Technology.relative_return_63d'],
    },
  ]
  return payload
}

function seriesKeys(view) {
  return view.series.flatMap((series) => series.points.map((point) => point.key))
}

// AC1 — the as-of gate: no selector, no chart; four explicit states.

test('ac1: the same payload with two as-of values is ok once and stale once', () => {
  const payload = sectorFixture()

  const ok = renderChart(sector, payload, { asOf: SAME_INSTANT })
  assert.equal(ok.state, 'ok')

  const stale = renderChart(sector, payload, { asOf: EARLIER })
  assert.equal(stale.state, 'stale')
  assert.equal(stale.selector, EARLIER)
  assert.equal(stale.payloadAsOf, PAYLOAD_AS_OF)
  assert.match(stale.message, /as-of/)
})

test('ac1: a missing as-of is an error, not an empty chart', () => {
  const view = renderChart(sector, sectorFixture(), {})
  assert.equal(view.state, 'error')
  assert.match(view.message, /as-of/)
})

test('ac1: a payload without as_of is an error', () => {
  const payload = sectorFixture()
  delete payload.as_of
  const view = renderChart(sector, payload, { asOf: SAME_INSTANT })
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
  const view = renderChart(sector, fixtures.not_materialized['janus://sector'], {
    asOf: SAME_INSTANT,
  })
  assert.equal(view.state, 'not_materialized')
  assert.equal(view.resource, 'janus://sector')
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
  const a = renderChart(sector, forward, { asOf: SAME_INSTANT })
  const b = renderChart(sector, reversed, { asOf: SAME_INSTANT })
  assert.equal(a.svg, b.svg)
})

test('ac2: the figure carries the as-of and the first 12 characters of the features hash', () => {
  const payload = sectorFixture()
  const view = renderChart(sector, payload, { asOf: SAME_INSTANT })
  assert.match(view.svg, /as-of=/)
  assert.ok(view.svg.includes(payload.features_hash.slice(0, 12)))
})

test('ac2: the svg is inline and inert', () => {
  const view = renderChart(sector, sectorFixture(), { asOf: SAME_INSTANT })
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
  const payload = sectorFixture()
  const view = drillDown(payload, 'sectors.Technology.relative_return_63d')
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
  const payload = sectorFixture()
  const view = drillDown(payload, 'sectors.Energy.relative_return_63d')
  assert.equal(view.state, 'no_evidence')
  assert.match(view.message, /sectors\.Energy\.relative_return_63d/)
  assert.match(view.message, /janus:\/\/sector/)
})

test('ac3: the sector fixture covers both an evidence point and a no_evidence point', () => {
  const payload = sectorFixture()
  const withEvidence = drillDown(payload, 'sectors.Technology.relative_return_63d')
  const withoutEvidence = drillDown(payload, 'sectors.Energy.relative_return_63d')
  assert.equal(withEvidence.state, 'ok')
  assert.ok(withEvidence.evidence.length >= 1)
  assert.equal(withoutEvidence.state, 'no_evidence')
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

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import {
  isNotMaterialized,
  loadingPanel,
  panelComponents,
  renderFrom,
  renderPanel,
  viewToLines,
} from '../dist/panel-render.js'
import { descriptorFor, fixtureReader, readFixtures, renderFixtures } from '../dist/demo.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const FIXTURES = resolve(HERE, '..', 'fixtures', 'panels.json')

const fixtures = readFixtures(FIXTURES)
const market = descriptorFor('market')
const sector = descriptorFor('sector')
const stock = descriptorFor('stock')

/**
 * No transport in this test: any call to fetch is a failure, not a slow test.
 * Restores the original and returns the calls fetch received.
 */
async function withoutNetwork(fn) {
  const original = globalThis.fetch
  const calls = []
  globalThis.fetch = (...args) => {
    calls.push(args)
    throw new Error('network call in a headless panel test')
  }
  try {
    return { value: await fn(), calls }
  } finally {
    globalThis.fetch = original
  }
}

test('ok, not_materialized and error are three distinct states', async () => {
  const ok = renderPanel(market, fixtures.panels['janus://market'])
  assert.equal(ok.state, 'ok')
  assert.equal(ok.empty, false)
  assert.ok(ok.sections.length > 0)

  const missing = renderPanel(market, fixtures.not_materialized['janus://market'])
  assert.equal(missing.state, 'not_materialized')

  const rejected = await renderFrom(market, async () => {
    throw new Error('resource reader is not configured')
  })
  assert.equal(rejected.state, 'error')

  const states = [ok.state, missing.state, rejected.state].sort()
  assert.deepEqual(states, ['error', 'not_materialized', 'ok'])
})

test('not_materialized names the resource instead of rendering an empty region', () => {
  for (const descriptor of [market, sector, stock]) {
    const view = renderPanel(descriptor, {
      status: 'not_materialized',
      panel: descriptor.id,
      hint: 'materialize features',
    })
    assert.equal(view.state, 'not_materialized')
    assert.equal(view.sections.length, 0)
    assert.ok(
      view.message.includes(descriptor.resource),
      `${descriptor.resource} missing from ${view.message}`,
    )
    const lines = panelComponents[descriptor.id](view)
    assert.ok(lines.some((line) => line.includes(descriptor.resource)))
    assert.ok(lines.some((line) => line.includes('not_materialized')))
    assert.ok(!lines.some((line) => line.trim() === 'No data.'))
  }
})

test('a rejected fetch becomes an error state carrying the reason', async () => {
  const view = await renderFrom(stock, async () => {
    throw new Error('ECONNREFUSED 127.0.0.1:8765')
  })
  assert.equal(view.state, 'error')
  assert.ok(view.message.includes('janus://stock'))
  assert.ok(view.message.includes('ECONNREFUSED'))
  assert.ok(panelComponents.stock(view).join('\n').includes('ECONNREFUSED'))
})

test('loading, empty and error are distinct visible states', () => {
  const loading = loadingPanel(market)
  const empty = renderPanel(sector, {
    as_of: '2026-11-28T21:00:00+00:00',
    benchmark: 'SPX',
    sectors: [],
    features_hash: 'sha256:empty',
  })
  const error = renderPanel(market, null)

  assert.equal(loading.state, 'loading')
  assert.equal(loading.empty, false)
  assert.match(loading.message, /Loading janus:\/\/market/)

  assert.equal(empty.state, 'ok')
  assert.equal(empty.empty, true)
  assert.match(empty.message, /No data for janus:\/\/sector/)

  assert.equal(error.state, 'error')

  const rendered = [loading, empty, error].map((view) => viewToLines(view).join('\n'))
  assert.equal(new Set(rendered).size, 3)
})

test('fixture mode renders all three panels with zero network calls', async () => {
  const payloads = fixtures.panels
  const seen = []
  const read = async (uri) => {
    seen.push(uri)
    assert.ok(Object.prototype.hasOwnProperty.call(payloads, uri), `unexpected read ${uri}`)
    return payloads[uri]
  }

  const { value: views, calls } = await withoutNetwork(() =>
    Promise.all(
      [market, sector, stock].map((descriptor) => renderFrom(descriptor, read)),
    ),
  )

  assert.deepEqual(calls, [], 'fixture mode must not call fetch')
  assert.deepEqual(views.map((view) => view.state), ['ok', 'ok', 'ok'])
  assert.deepEqual(seen.sort(), ['janus://market', 'janus://sector', 'janus://stock'])
  for (const view of views) {
    assert.ok(panelComponents[view.panel](view).length > 1, `${view.panel} rendered too little`)
  }
})

test('renderFixtures reads the committed fixture file and is deterministic', async () => {
  const first = await renderFixtures(fixtures.panels)
  const second = await renderFixtures(fixtures.panels)
  assert.deepEqual(first, second)
  assert.deepEqual(first.map((view) => view.panel), ['market', 'sector', 'stock'])
  assert.deepEqual(first.map((view) => view.state), ['ok', 'ok', 'ok'])

  const missing = await renderFixtures(fixtures.not_materialized)
  assert.deepEqual(
    missing.map((view) => view.state),
    ['not_materialized', 'not_materialized', 'not_materialized'],
  )
  assert.ok(missing.every((view) => view.message.includes(view.resource)))
})

test('fixture reader refuses an unknown resource instead of reaching the network', async () => {
  const empty = fixtureReader({})
  await assert.rejects(() => empty('janus://market'), /no fixture for janus:\/\/market/)
  const view = await renderFrom(market, empty)
  assert.equal(view.state, 'error')
  assert.ok(view.message.includes('no fixture'))
})

test('payload text cannot forge report lines', () => {
  const view = renderPanel(stock, {
    as_of: '2026-11-28T21:00:00+00:00',
    entity_id: 'AAPL\nFAKE: close 999',
    close: 187.42,
    features: { 'momentum\n63d': 0.08 },
    features_hash: 'sha256:forged',
  })
  assert.equal(view.state, 'ok')
  const lines = viewToLines(view)
  assert.ok(!lines.some((line) => line.startsWith('FAKE')), lines.join('\n'))
  assert.ok(!lines.some((line) => line.includes('\n')))
  assert.ok(lines.join('\n').includes('AAPL FAKE: close 999'))
})

test('a malformed payload is an error state, never a blank panel', () => {
  const badJson = renderPanel(market, '{"regime": ')
  assert.equal(badJson.state, 'error')
  assert.match(badJson.message, /not valid JSON/)

  const noFeatures = renderPanel(stock, { as_of: '2026-11-28T21:00:00+00:00', entity_id: 'AAPL' })
  assert.equal(noFeatures.state, 'error')
  assert.match(noFeatures.message, /features must be an object/)

  const noClose = renderPanel(stock, {
    as_of: '2026-11-28T21:00:00+00:00',
    entity_id: 'AAPL',
    features: {},
  })
  assert.equal(noClose.state, 'error')
  assert.match(noClose.message, /close must be a finite number/)

  assert.equal(isNotMaterialized({ status: 'ok' }), false)
  assert.equal(isNotMaterialized(fixtures.not_materialized['janus://market']), true)
})

test('the fixture file stays contract-shaped', () => {
  const parsed = JSON.parse(readFileSync(FIXTURES, 'utf8'))
  const resources = ['janus://market', 'janus://sector', 'janus://stock']
  assert.deepEqual(Object.keys(parsed.panels).sort(), resources)
  assert.deepEqual(Object.keys(parsed.not_materialized).sort(), resources)
  for (const payload of Object.values(parsed.not_materialized)) {
    assert.equal(payload.status, 'not_materialized')
  }
})

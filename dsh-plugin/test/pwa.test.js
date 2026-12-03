import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { buildManifest, cachePlan, viewState } from '../dist/pwa.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = resolve(HERE, '..')
const SOURCE = resolve(ROOT, 'src', 'pwa.ts')
const MANIFEST_FILE = resolve(ROOT, 'public', 'manifest.webmanifest')

const AS_OF = '2026-11-28T21:00:00+00:00'
const HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90'
const TTL = 60

const REQUIRED_MANIFEST_FIELDS = [
  'name',
  'short_name',
  'start_url',
  'display',
  'icons',
  'background_color',
  'theme_color',
]

function payload(overrides = {}) {
  return {
    as_of: AS_OF,
    features_hash: HASH,
    panels: ['market', 'sector', 'stock'],
    ...overrides,
  }
}

test('buildManifest returns the full installable manifest contract', () => {
  const manifest = buildManifest()
  assert.equal(typeof manifest.name, 'string')
  assert.equal(typeof manifest.short_name, 'string')
  assert.equal(manifest.start_url, '/')
  assert.equal(manifest.display, 'standalone')
  assert.match(manifest.background_color, /^#[0-9a-f]{6}$/i)
  assert.match(manifest.theme_color, /^#[0-9a-f]{6}$/i)
  assert.ok(Array.isArray(manifest.icons) && manifest.icons.length >= 1)
  for (const icon of manifest.icons) {
    assert.equal(typeof icon.src, 'string')
    assert.ok(icon.src.length > 0)
    assert.match(icon.sizes, /^\d+x\d+$|^any$/)
    assert.match(icon.type, /^image\//)
  }
})

test('the shipped manifest.webmanifest is exactly buildManifest()', () => {
  const onDisk = JSON.parse(readFileSync(MANIFEST_FILE, 'utf8'))
  assert.deepEqual(onDisk, buildManifest())
})

test('buildManifest names every missing required field with a TypeError', () => {
  for (const field of REQUIRED_MANIFEST_FIELDS) {
    assert.throws(
      () => buildManifest({ [field]: undefined }),
      (error) => error instanceof TypeError && error.message.includes(field),
      `expected TypeError naming ${field}`,
    )
    assert.throws(
      () => buildManifest({ [field]: null }),
      (error) => error instanceof TypeError && error.message.includes(field),
      `expected TypeError naming ${field} for null`,
    )
  }
})

test('buildManifest rejects an empty icon list and a non-empty-name contract', () => {
  assert.throws(
    () => buildManifest({ icons: [] }),
    (error) => error instanceof TypeError && error.message.includes('icons'),
  )
  assert.throws(
    () => buildManifest({ name: '   ' }),
    (error) => error instanceof TypeError && error.message.includes('name'),
  )
  assert.throws(
    () => buildManifest({ display: 'minimal-ui' }),
    (error) => error instanceof TypeError && error.message.includes('display'),
  )
})

test('buildManifest overrides merge without mutating the defaults', () => {
  const manifest = buildManifest({ name: 'Janus Brief', theme_color: '#123456' })
  assert.equal(manifest.name, 'Janus Brief')
  assert.equal(manifest.short_name, 'Janus')
  assert.equal(manifest.theme_color, '#123456')
  const first = buildManifest()
  first.icons.push({ src: '/leak.png', sizes: '1x1', type: 'image/png' })
  assert.equal(buildManifest().icons.length, 2)
})

test('cachePlan is deterministic for the same payload', () => {
  const first = cachePlan(payload(), { ttlSeconds: TTL })
  const second = cachePlan(payload(), { ttlSeconds: TTL })
  assert.deepEqual(first, second)
  assert.equal(first.ttlSeconds, TTL)
  assert.equal(first.allow, true)
  assert.equal(typeof first.key, 'string')
  assert.equal(typeof first.version, 'string')
  assert.ok(first.key.length > 0)
})

test('cachePlan key changes when as_of changes', () => {
  const base = cachePlan(payload({ as_of: AS_OF }))
  const moved = cachePlan(payload({ as_of: '2026-11-29T21:00:00+00:00' }))
  assert.notEqual(base.key, moved.key)
  assert.ok(base.key.includes(AS_OF))
  assert.ok(moved.key.includes('2026-11-29T21:00:00+00:00'))
})

test('cachePlan key changes when features_hash changes', () => {
  const base = cachePlan(payload({ features_hash: HASH }))
  const moved = cachePlan(payload({ features_hash: 'f'.repeat(64) }))
  assert.notEqual(base.key, moved.key)
  assert.ok(base.key.includes(HASH))
  assert.ok(moved.key.includes('f'.repeat(64)))
})

test('cachePlan denies every non-GET method', () => {
  for (const method of ['POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'get ']) {
    assert.equal(cachePlan(payload(), { method }).allow, false, `${method} must not be cached`)
  }
  assert.equal(cachePlan(payload(), { method: 'GET' }).allow, true)
  assert.equal(cachePlan(payload(), { method: 'get' }).allow, true)
})

test('cachePlan never leaks token or authorization fields into a key', () => {
  const plan = cachePlan(payload({ token: 'super-secret', authorization: 'Bearer nope' }))
  assert.doesNotMatch(plan.key, /token|authorization/i)
  assert.doesNotMatch(plan.version, /token|authorization/i)
  // Only these key names would ever reach localStorage/cacheStorage.
  const writtenKeys = [plan.key, `${plan.key}.meta`]
  for (const key of writtenKeys) {
    assert.doesNotMatch(key, /token|authorization/i)
  }
})

test('cachePlan rejects a non-positive ttl with a TypeError', () => {
  for (const ttlSeconds of [0, -1, -0.5]) {
    assert.throws(
      () => cachePlan(payload(), { ttlSeconds }),
      (error) => error instanceof TypeError && error.message.includes('ttl'),
    )
  }
})

test('cachePlan refuses a payload without as_of, naming as_of', () => {
  assert.throws(
    () => cachePlan(payload({ as_of: undefined })),
    (error) => error instanceof TypeError && error.message.includes('as_of'),
  )
})

test('viewState is fresh at and below the ttl boundary', () => {
  const now = 1_800_000_000_000
  const atBoundary = viewState(payload(), { cachedAt: now - TTL * 1000, now, ttlSeconds: TTL })
  assert.equal(atBoundary.state, 'fresh')
  assert.equal(atBoundary.ageSeconds, TTL)
  assert.equal(atBoundary.ttlSeconds, TTL)

  const inside = viewState(payload(), { cachedAt: now - (TTL - 1) * 1000, now, ttlSeconds: TTL })
  assert.equal(inside.state, 'fresh')
  assert.equal(inside.ageSeconds, TTL - 1)
})

test('viewState is stale with the right age on both sides of the boundary', () => {
  const now = 1_800_000_000_000
  const justPast = viewState(payload(), {
    cachedAt: now - (TTL + 1) * 1000,
    now,
    ttlSeconds: TTL,
  })
  assert.equal(justPast.state, 'stale')
  assert.equal(justPast.ageSeconds, TTL + 1)

  const muchLater = viewState(payload(), {
    cachedAt: now - 5 * TTL * 1000,
    now,
    ttlSeconds: TTL,
  })
  assert.equal(muchLater.state, 'stale')
  assert.equal(muchLater.ageSeconds, 5 * TTL)
})

test('viewState is offline when there is no cache, and never throws', () => {
  const now = 1_800_000_000_000
  for (const cachedAt of [undefined, null]) {
    const view = viewState(payload(), { cachedAt, now })
    assert.equal(view.state, 'offline')
    assert.equal(view.ageSeconds, null)
    assert.equal(view.asOf, AS_OF)
  }
})

test('viewState is error mentioning as_of when the payload has no as_of', () => {
  const view = viewState(payload({ as_of: undefined }), { cachedAt: 1, now: 2 })
  assert.equal(view.state, 'error')
  assert.match(view.message, /as_of/)
})

test('viewState rejects a cachedAt in the future with the exact message', () => {
  const view = viewState(payload(), { cachedAt: 2_000, now: 1_000 })
  assert.equal(view.state, 'error')
  assert.equal(view.message, 'cachedAt is in the future')
})

test('viewState rejects a non-positive ttl with a TypeError', () => {
  for (const ttlSeconds of [0, -1]) {
    assert.throws(
      () => viewState(payload(), { cachedAt: 1, now: 2, ttlSeconds }),
      (error) => error instanceof TypeError && error.message.includes('ttl'),
    )
  }
})

test('viewState requires an injected now instead of reading a clock', () => {
  assert.throws(
    () => viewState(payload(), {}),
    (error) => error instanceof TypeError && error.message.includes('now'),
  )
})

test('all three functions are pure: same input, same output', () => {
  const snapshot = JSON.stringify(payload())
  const options = { cachedAt: 1_799_999_940_000, now: 1_800_000_000_000, ttlSeconds: TTL }
  assert.deepEqual(buildManifest(), buildManifest())
  assert.deepEqual(cachePlan(payload()), cachePlan(payload()))
  assert.deepEqual(viewState(payload(), options), viewState(payload(), options))
  assert.equal(JSON.stringify(payload()), snapshot, 'payload must not be mutated')
})

test('pwa source has no clock, DOM, or storage access', () => {
  const source = readFileSync(SOURCE, 'utf8')
  assert.doesNotMatch(source, /\bDate\.now\b/)
  assert.doesNotMatch(source, /\bnew Date\b/)
  assert.doesNotMatch(source, /\bdocument\./)
  assert.doesNotMatch(source, /\bwindow\./)
  assert.doesNotMatch(source, /\blocalStorage\b/)
  assert.doesNotMatch(source, /\bcaches\./)
})

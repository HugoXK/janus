import assert from "node:assert/strict"
import test from "node:test"

import {
  LOCALE_KEY,
  detectLocale,
  formatDate,
  formatRange,
  formatStamp,
  isLocale,
  translator,
} from "../../core/janus/web/i18n.js"
import { panelChart, setChartLocale } from "../../core/janus/web/chart.js"

const AS_OF = "2026-12-07T12:00:00Z"

function marketPayload() {
  return {
    as_of: AS_OF,
    indices: { SPX: 6025.1 },
    features_hash: "sha256:fixture-market",
  }
}

test("only the two shipped locales are accepted", () => {
  assert.equal(isLocale("en"), true)
  assert.equal(isLocale("zh"), true)
  assert.equal(isLocale("fr"), false)
  assert.equal(isLocale(null), false)
})

test("a stored choice beats the browser's languages", () => {
  assert.equal(detectLocale("zh", ["en-US"]), "zh")
  assert.equal(detectLocale("en", ["zh-CN", "en"]), "en")
})

test("a first visit follows the browser, then falls back to English", () => {
  assert.equal(detectLocale(null, ["zh-Hans-CN", "en-US"]), "zh")
  assert.equal(detectLocale(null, ["en-GB"]), "en")
  assert.equal(detectLocale(null, []), "en")
  assert.equal(detectLocale("nonsense", ["de"]), "en")
})

test("the storage key is namespaced, never generic locale", () => {
  assert.equal(LOCALE_KEY, "janus.locale")
})

test("a translator carries both readings at the call site", () => {
  const en = translator("en")
  const zh = translator("zh")
  assert.equal(en("Ledger", "账本"), "Ledger")
  assert.equal(zh("Ledger", "账本"), "账本")
})

function localClock(value) {
  const date = new Date(value)
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`
}

test("English dates are deterministic, not browser-localised", () => {
  assert.equal(formatDate(AS_OF, "en"), "7 Dec 2026")
  assert.equal(formatStamp(AS_OF, "en"), `7 Dec 2026 · ${localClock(AS_OF)}`)
  assert.equal(formatRange("2026-12-01T12:00:00Z", "2026-12-04T12:00:00Z", "en"), "1–4 Dec 2026")
})

test("Chinese dates use the same instant, spelled in Chinese", () => {
  assert.equal(formatDate(AS_OF, "zh"), "2026年12月7日")
  assert.equal(formatStamp(AS_OF, "zh"), `2026年12月7日 · ${localClock(AS_OF)}`)
  assert.equal(
    formatRange("2026-12-01T12:00:00Z", "2026-12-04T12:00:00Z", "zh"),
    "2026年12月1日–4日",
  )
})

test("a missing or unparseable date stays a dash in both locales", () => {
  for (const locale of ["en", "zh"]) {
    assert.equal(formatDate(null, locale), "—")
    assert.equal(formatStamp("not-a-date", locale), "—")
    assert.equal(formatRange(null, AS_OF, locale), "—")
  }
})

test("chart chrome follows the selected locale but data does not", () => {
  setChartLocale("zh")
  const view = panelChart("market", marketPayload(), AS_OF)
  assert.equal(view.state, "ok")
  assert.match(view.svg, /指数/)
  assert.match(view.svg, /时点/)
  assert.match(view.svg, /SPX/)
  assert.doesNotMatch(view.svg, /indices at/)

  setChartLocale("en")
  const back = panelChart("market", marketPayload(), AS_OF)
  assert.match(back.svg, /indices/)
  assert.doesNotMatch(back.svg, /指数/)

  setChartLocale("fr")
  const fallback = panelChart("market", marketPayload(), AS_OF)
  assert.match(fallback.svg, /indices/)
})

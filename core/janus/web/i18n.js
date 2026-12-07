/**
 * Locale and theme metadata for the no-build console.
 *
 * The console is served as static files with a strict CSP, so there is no
 * bundler and no runtime catalogue. Two small primitives are enough:
 *
 * - `translator(locale)` returns `(en, zh) => string`; a call site carries both
 *   readings and the reader's locale selects one. Keeping the English next to
 *   the Chinese makes a missing translation visible in review.
 * - the date formatters are deterministic for a given locale. A browser's
 *   `toLocaleString` output changes with its ICU version and default calendar;
 *   a report must not change because a reader opened it on a different machine.
 *
 * Nothing here touches the DOM, so `chart.js` can import the translator under
 * `node --test` without a browser.
 */

export const LOCALE_KEY = "janus.locale";
export const THEME_KEY = "janus.theme";

export function isLocale(value) {
  return value === "en" || value === "zh";
}

export function detectLocale(stored, languages) {
  if (isLocale(stored)) return stored;
  const list = Array.isArray(languages) ? languages : [languages];
  for (const value of list) {
    if (typeof value === "string" && /^zh(?:-|$)/i.test(value)) return "zh";
  }
  return "en";
}

export function translator(locale) {
  return (en, zh) => (locale === "zh" ? zh : en);
}

const pad = (value) => String(value).padStart(2, "0");

const EN_DATE = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
});
const EN_SHORT = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
});

export function parseDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatDate(value, locale = "en") {
  const date = parseDate(value);
  if (!date) return "—";
  if (locale === "zh") {
    return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日`;
  }
  return EN_DATE.format(date);
}

export function formatStamp(value, locale = "en") {
  const date = parseDate(value);
  if (!date) return "—";
  return `${formatDate(date, locale)} · ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function formatRange(from, to, locale = "en") {
  const start = parseDate(from);
  const end = parseDate(to);
  if (!start || !end) return "—";
  if (locale === "zh") {
    if (
      start.getFullYear() === end.getFullYear() &&
      start.getMonth() === end.getMonth()
    ) {
      return `${start.getFullYear()}年${start.getMonth() + 1}月${start.getDate()}日–${end.getDate()}日`;
    }
    return `${formatDate(start, locale)} – ${formatDate(end, locale)}`;
  }
  if (start.getFullYear() === end.getFullYear()) {
    if (start.getMonth() === end.getMonth()) {
      return `${start.getDate()}–${EN_DATE.format(end)}`;
    }
    return `${EN_SHORT.format(start)} – ${EN_DATE.format(end)}`;
  }
  return `${EN_DATE.format(start)} – ${EN_DATE.format(end)}`;
}

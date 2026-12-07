/**
 * Reliability diagram for the no-build console.
 *
 * Pure function only: no clock, no random id, no transport. Stated probability
 * on x, observed frequency on y, the diagonal for perfect calibration. A dot's
 * radius encodes the bucket's count; an empty bucket is absent, never a dot at
 * zero. The same as-of instant and buckets always produce the same SVG bytes.
 *
 * A chart never draws an instant nobody chose: the caller supplies `asOf`, an
 * ISO instant with an explicit timezone offset, and the caption carries it.
 * A missing or timezone-less `asOf` is refused. This module is self-contained:
 * it does not import the panel renderers in `chart.js` or the console wiring in
 * `app.js`, so it can be reviewed and merged on its own.
 *
 * The wording is not: a caller that renders another language passes the same
 * keys in `labels` (format strings with `{name}` placeholders) and the module
 * fills in the data, so the diagram follows the page's language without this
 * module importing a translator.
 */

const CAL_SIZE = 360;
const CAL_PAD = 44;
const CAL_PLOT = CAL_SIZE - CAL_PAD * 2;

const DEFAULT_LABELS = Object.freeze({
  title: "Reliability diagram at {asOf}",
  description:
    "Stated probability against observed frequency at {asOf}. " +
    "The diagonal is perfect calibration.",
  empty: "No reliability buckets: a reliability diagram needs settled forecasts.",
  notMaterialized: "Not materialized: no settled forecasts at {asOf}",
  point: "stated {predicted} · observed {observed} · n={count}",
  stated: "stated probability",
  observed: "observed frequency",
});

function format(template, values = {}) {
  return String(template).replace(/\{(\w+)\}/g, (match, key) =>
    Object.prototype.hasOwnProperty.call(values, key) ? String(values[key]) : match,
  );
}

function fail(message) {
  throw new Error(message);
}

function record(value, field) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    fail(`${field} must be an object`);
  }
  return value;
}

function nonEmpty(value, field) {
  if (typeof value !== "string" || value.trim() === "") {
    fail(`${field} must be a non-empty string`);
  }
  return value.trim();
}

function finite(value, field) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    fail(`${field} must be a finite number`);
  }
  return value;
}

/** ISO instants compare as instants; a string without an offset is not dated. */
function instant(value, field) {
  const text = nonEmpty(value, field);
  const parsed = Date.parse(text);
  if (Number.isNaN(parsed)) fail(`${field} must be an ISO instant`);
  if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)) {
    fail(`${field} must include a timezone offset`);
  }
  return parsed;
}

/** The instant is data: escape it before it reaches the SVG. */
function escapeXml(value) {
  return String(value)
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function errorMessage(error) {
  return error instanceof Error ? error.message : String(error);
}

/**
 * A reliability diagram at one chosen instant: stated probability on x,
 * observed frequency on y, the diagonal for perfect calibration. A dot's radius
 * encodes the bucket's count. Empty buckets are not drawn and are not counted
 * as measured.
 *
 * `asOf` is the selector the console asked for; it dates the drawing and is
 * carried by the caption. `buckets` is the reliability bucket list. Zero
 * buckets is `empty` (no chart, no instant claim); buckets that exist but hold
 * no settled forecast (all counts zero) is `not_materialized`. `labels`
 * overrides the English wording; a missing key keeps its default.
 */
export function reliabilityChart(asOf, buckets, labels = {}) {
  const words = { ...DEFAULT_LABELS, ...(labels || {}) };
  try {
    if (typeof asOf !== "string" || asOf.trim() === "") {
      fail(
        "an as-of selector is required; a chart cannot draw an instant nobody chose",
      );
    }
    const selector = asOf.trim();
    instant(selector, "asOf");

    if (!Array.isArray(buckets)) fail("reliability buckets must be an array");
    if (buckets.length === 0) {
      return {
        state: "empty",
        message: words.empty,
      };
    }

    const usable = [];
    buckets.forEach((bucket, index) => {
      const item = record(bucket, `reliability[${index}]`);
      const count = finite(item.count, `reliability[${index}].count`);
      if (!Number.isInteger(count) || count < 0) {
        fail(`reliability[${index}].count must be a non-negative integer`);
      }
      if (count === 0) return;
      const predicted = finite(
        item.mean_predicted,
        `reliability[${index}].mean_predicted`,
      );
      const observed = finite(
        item.observed_frequency,
        `reliability[${index}].observed_frequency`,
      );
      if (predicted < 0 || predicted > 1 || observed < 0 || observed > 1) {
        fail(`reliability[${index}] must stay inside [0, 1]`);
      }
      usable.push({ count, predicted, observed });
    });

    if (usable.length === 0) {
      return {
        state: "not_materialized",
        asOf: selector,
        message: format(words.notMaterialized, { asOf: selector }),
      };
    }

    usable.sort(
      (left, right) =>
        left.predicted - right.predicted ||
        left.observed - right.observed ||
        left.count - right.count,
    );
    const maxCount = usable.reduce((max, bucket) => Math.max(max, bucket.count), 0);
    const x = (value) => CAL_PAD + value * CAL_PLOT;
    const y = (value) => CAL_PAD + (1 - value) * CAL_PLOT;
    const caption = escapeXml(selector);

    const parts = [
      `<svg class="chart-svg reliability-svg" xmlns="http://www.w3.org/2000/svg" ` +
        `viewBox="0 0 ${CAL_SIZE} ${CAL_SIZE}" role="img" data-as-of="${caption}">`,
      `<title>${escapeXml(format(words.title, { asOf: selector }))}</title>`,
      `<desc>${escapeXml(format(words.description, { asOf: selector }))}</desc>`,
      `<text class="chart-meta" x="${CAL_PAD}" y="${CAL_PAD - 14}">` +
        `as-of=${caption}</text>`,
      `<rect class="cal-frame" x="${CAL_PAD}" y="${CAL_PAD}" ` +
        `width="${CAL_PLOT}" height="${CAL_PLOT}"/>`,
    ];

    for (const tick of [0, 0.25, 0.5, 0.75, 1]) {
      parts.push(
        `<line class="grid" x1="${x(tick).toFixed(2)}" y1="${CAL_PAD}" ` +
          `x2="${x(tick).toFixed(2)}" y2="${CAL_PAD + CAL_PLOT}"/>`,
      );
      parts.push(
        `<line class="grid" x1="${CAL_PAD}" y1="${y(tick).toFixed(2)}" ` +
          `x2="${CAL_PAD + CAL_PLOT}" y2="${y(tick).toFixed(2)}"/>`,
      );
      if (tick === 0 || tick === 0.5 || tick === 1) {
        parts.push(
          `<text class="tick" x="${x(tick).toFixed(2)}" ` +
            `y="${CAL_PAD + CAL_PLOT + 18}" text-anchor="middle">${tick.toFixed(1)}</text>`,
        );
        parts.push(
          `<text class="tick" x="${CAL_PAD - 10}" y="${(y(tick) + 3).toFixed(2)}" ` +
            `text-anchor="end">${tick.toFixed(1)}</text>`,
        );
      }
    }

    parts.push(
      `<line class="diagonal" x1="${CAL_PAD}" y1="${CAL_PAD + CAL_PLOT}" ` +
        `x2="${CAL_PAD + CAL_PLOT}" y2="${CAL_PAD}"/>`,
    );

    for (const bucket of usable) {
      const radius = 3 + 6 * Math.sqrt(bucket.count / maxCount);
      const gap =
        bucket.observed < bucket.predicted
          ? "over"
          : bucket.observed > bucket.predicted
            ? "under"
            : "even";
      parts.push(
        `<circle class="cal-point" data-gap="${gap}" ` +
          `cx="${x(bucket.predicted).toFixed(2)}" cy="${y(bucket.observed).toFixed(2)}" ` +
          `r="${radius.toFixed(2)}">` +
          `<title>${escapeXml(
            format(words.point, {
              predicted: bucket.predicted.toFixed(2),
              observed: bucket.observed.toFixed(2),
              count: bucket.count,
            }),
          )}</title>` +
          `</circle>`,
      );
    }

    parts.push(
      `<text class="axis-title" x="${CAL_PAD + CAL_PLOT / 2}" y="${CAL_SIZE - 8}" ` +
        `text-anchor="middle">${escapeXml(words.stated)}</text>`,
    );
    parts.push(
      `<text class="axis-title" x="14" y="${CAL_PAD + CAL_PLOT / 2}" ` +
        `text-anchor="middle" transform="rotate(-90 14 ${CAL_PAD + CAL_PLOT / 2})">` +
        `${escapeXml(words.observed)}</text>`,
    );
    parts.push("</svg>");

    return {
      state: "ok",
      svg: parts.join(""),
      points: usable.length,
      maxCount,
      asOf: selector,
    };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

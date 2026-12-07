/**
 * As-of-gated panel chart primitives for the no-build console.
 *
 * Pure functions only: no clock, no random id, no transport. The same panel
 * payload and selector always produce the same SVG bytes, so a drawing can be
 * asserted in a test and compared in a screenshot. Payload text is data, never
 * markup: every value that reaches the SVG is escaped.
 *
 * This module draws panels and their point evidence. The reliability diagram is
 * `chart-reliability.js`; it imports none of the panel code.
 *
 * The console and the DSH plugin speak the same four states: `ok`,
 * `not_materialized`, `stale`, `error`. A chart never draws an instant nobody
 * chose, and a payload dated after the selector is refused rather than drawn.
 * A payload dated before the selector is the latest materialization visible at
 * that instant; the caption names its own `as_of` so the difference is visible.
 */

const WIDTH = 720;
const PAD = 16;
const LANE = 128;
const LANE_TOP = PAD + 26;
const ZERO = 62;
const MAX_BAR = 34;
const PLOT_WIDTH = WIDTH - PAD * 2;
const LABEL_LIMIT = 18;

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
  return value;
}

function finite(value, field) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    fail(`${field} must be a finite number`);
  }
  return value;
}

function errorMessage(error) {
  return error instanceof Error ? error.message : String(error);
}

/** ISO instants compare as instants; a string prefix comparison would lie. */
function instant(value, field) {
  const text = nonEmpty(value, field);
  const parsed = Date.parse(text);
  if (Number.isNaN(parsed)) fail(`${field} must be an ISO instant`);
  if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)) {
    fail(`${field} must include a timezone offset`);
  }
  return parsed;
}

/** Strip control characters and XML metacharacters: payload text is data. */
function escapeXml(value) {
  return String(value)
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

/** Stable and locale-independent: code-unit order, never insertion order. */
function sortKeys(source) {
  return Object.keys(source).sort((left, right) => (left < right ? -1 : left > right ? 1 : 0));
}

function resourceOf(payload) {
  if (typeof payload.resource === "string" && payload.resource !== "") return payload.resource;
  if (typeof payload.panel === "string" && payload.panel !== "") return `janus://${payload.panel}`;
  if (Array.isArray(payload.sectors)) return "janus://sector";
  if (typeof payload.entity_id === "string") return "janus://stock";
  return "janus://market";
}

function sourceList(payload) {
  if (!Array.isArray(payload.sources)) return [];
  return payload.sources.filter(
    (item) =>
      item !== null &&
      typeof item === "object" &&
      typeof item.source_id === "string" &&
      item.source_id !== "",
  );
}

function provenanceOf(payload) {
  const asOf = nonEmpty(payload.as_of, "payload.as_of");
  const hash =
    typeof payload.features_hash === "string" && payload.features_hash !== ""
      ? payload.features_hash
      : "—";
  return { asOf, featuresHash: hash, sources: sourceList(payload) };
}

function formatValue(value) {
  const magnitude = Math.abs(value);
  if (magnitude >= 1000) return value.toFixed(0);
  if (magnitude >= 10) return value.toFixed(1);
  if (magnitude >= 1) return value.toFixed(2);
  return value.toFixed(3);
}

function shorten(value, limit) {
  return value.length <= limit ? value : `${value.slice(0, limit - 1)}…`;
}

function rowInstant(row, field) {
  if (!Object.prototype.hasOwnProperty.call(row, "as_of")) return null;
  if (row.as_of === null || row.as_of === undefined) return null;
  return instant(row.as_of, field);
}

/**
 * Map a panel payload onto chartable lanes, dropping rows the selector could
 * not have seen. Stock closes and features travel in separate lanes: a price
 * and a z-score do not share a scale.
 */
function buildSeries(panel, payload, selectorMs) {
  let dropped = 0;

  if (panel === "market") {
    const indices = record(payload.indices, "payload.indices");
    const points = sortKeys(indices).map((key) => ({
      key: `indices.${key}`,
      label: key,
      value: finite(indices[key], `indices.${key}`),
    }));
    return { series: [{ id: "indices", label: "indices", points }], dropped };
  }

  if (panel === "sector") {
    if (!Array.isArray(payload.sectors)) fail("payload.sectors must be an array");
    const rows = payload.sectors.map((row, index) => {
      const item = record(row, `sectors[${index}]`);
      return {
        sector: nonEmpty(item.sector, `sectors[${index}].sector`),
        value: finite(
          item.relative_return_63d,
          `sectors[${index}].relative_return_63d`,
        ),
        asOf: rowInstant(item, `sectors[${index}].as_of`),
      };
    });
    rows.sort((left, right) =>
      left.sector < right.sector ? -1 : left.sector > right.sector ? 1 : 0,
    );
    const points = [];
    for (const row of rows) {
      if (row.asOf !== null && row.asOf > selectorMs) {
        dropped += 1;
        continue;
      }
      points.push({
        key: `sectors.${row.sector}.relative_return_63d`,
        label: row.sector,
        value: row.value,
      });
    }
    return {
      series: [{ id: "relative_return_63d", label: "relative return 63d", points }],
      dropped,
    };
  }

  if (panel === "stock") {
    const features = record(payload.features, "payload.features");
    const series = [];
    if (typeof payload.close === "number" && Number.isFinite(payload.close)) {
      series.push({
        id: "close",
        label: "close",
        points: [{ key: "close", label: "close", value: payload.close }],
      });
    }
    const points = [];
    for (const key of sortKeys(features)) {
      const value = features[key];
      if (typeof value !== "number" || !Number.isFinite(value)) continue;
      points.push({ key: `features.${key}`, label: key, value });
    }
    if (points.length > 0) {
      series.push({ id: "features", label: "features", points });
    }
    return { series, dropped };
  }

  fail(`no chart series for panel ${panel}`);
}

function laneSvg(series, top) {
  const zero = top + ZERO;
  const parts = [];
  parts.push(
    `<text class="lane-label" x="${PAD}" y="${top + 14}">${escapeXml(series.label)}</text>`,
  );
  parts.push(
    `<line class="axis" x1="${PAD}" y1="${zero}" x2="${PAD + PLOT_WIDTH}" y2="${zero}"/>`,
  );

  if (series.points.length === 0) {
    parts.push(`<text class="chart-meta" x="${PAD}" y="${zero + 24}">no points at this instant</text>`);
    return parts;
  }

  const magnitude =
    series.points.reduce((max, point) => Math.max(max, Math.abs(point.value)), 0) || 1;
  const slot = PLOT_WIDTH / series.points.length;
  const barWidth = Math.max(4, Math.min(40, Math.round(slot * 0.58)));

  series.points.forEach((point, index) => {
    const center = PAD + index * slot + slot / 2;
    const height = Math.max(
      1,
      Math.round((Math.abs(point.value) / magnitude) * MAX_BAR),
    );
    const y = point.value >= 0 ? zero - height : zero;
    const sign = point.value < 0 ? "neg" : "pos";
    parts.push(
      `<rect class="bar" data-sign="${sign}" data-point="${escapeXml(point.key)}" ` +
        `x="${(center - barWidth / 2).toFixed(2)}" y="${y}" width="${barWidth}" ` +
        `height="${height}" rx="1"/>`,
    );
    parts.push(
      `<text class="point-label" x="${center.toFixed(2)}" y="${top + 108}" ` +
        `text-anchor="middle">${escapeXml(shorten(point.label, LABEL_LIMIT))}</text>`,
    );
    parts.push(
      `<text class="point-value" x="${center.toFixed(2)}" y="${top + 121}" ` +
        `text-anchor="middle">${escapeXml(formatValue(point.value))}</text>`,
    );
  });

  return parts;
}

function svgFor(series, provenance, selector, payloadAsOf, sameInstant) {
  const height = LANE_TOP + series.length * LANE + PAD;
  const title = `${series.map((lane) => lane.label).join(" and ")} at ${payloadAsOf}`;
  const readAt = sameInstant ? "" : ` · read at ${selector}`;
  const parts = [
    `<svg class="chart-svg" xmlns="http://www.w3.org/2000/svg" ` +
      `viewBox="0 0 ${WIDTH} ${height}" role="img">`,
    `<title>${escapeXml(title)}</title>`,
    `<desc>Bar chart. Exact values are listed below the figure.</desc>`,
    `<text class="chart-meta" x="${PAD}" y="${PAD + 12}">as-of=${escapeXml(
      payloadAsOf,
    )} · features_hash=${escapeXml(provenance.featuresHash.slice(0, 12))}${escapeXml(readAt)}</text>`,
  ];
  series.forEach((lane, index) => {
    parts.push(...laneSvg(lane, LANE_TOP + index * LANE));
  });
  parts.push("</svg>");
  return parts.join("");
}

/**
 * Draw one panel at one instant. Four states, no fifth.
 *
 * A selector is mandatory. A payload dated after it is `stale`; a payload dated
 * before it is what was visible at that instant and is drawn with its own
 * `as_of` in the caption.
 */
export function panelChart(panel, payload, asOf) {
  try {
    const body = record(payload, "payload");
    const resource = resourceOf(body);
    if (body.status === "not_materialized") {
      const hint = typeof body.hint === "string" && body.hint !== "" ? `: ${body.hint}` : "";
      return {
        state: "not_materialized",
        resource,
        message: `Not materialized: ${resource}${hint}`,
      };
    }

    const selector = typeof asOf === "string" ? asOf.trim() : "";
    if (selector === "") {
      fail("an as-of selector is required; a chart cannot draw an instant nobody chose");
    }
    const selectorMs = instant(selector, "asOf");
    if (typeof body.as_of !== "string" || body.as_of === "") {
      fail("payload is missing as_of; refusing to draw an undated chart");
    }
    const payloadAsOf = body.as_of;
    const payloadMs = instant(payloadAsOf, "payload.as_of");
    if (payloadMs > selectorMs) {
      return {
        state: "stale",
        selector,
        payloadAsOf,
        message: `stale as-of: payload ${payloadAsOf} is after the selector ${selector}`,
      };
    }

    const provenance = provenanceOf(body);
    const { series, dropped } = buildSeries(panel, body, selectorMs);
    if (series.every((lane) => lane.points.length === 0)) {
      fail(`no chartable values for ${resource} at ${payloadAsOf}`);
    }

    const sameInstant = selectorMs === payloadMs;
    return {
      state: "ok",
      svg: svgFor(series, provenance, selector, payloadAsOf, sameInstant),
      series,
      dropped,
      provenance,
      selector,
      payloadAsOf,
      sameInstant,
    };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

/**
 * The evidence behind one point. A point without evidence answers
 * `no_evidence` with the point key in the message: never an empty success.
 */
export function pointEvidence(payload, pointKey) {
  const key = typeof pointKey === "string" ? pointKey.trim() : "";
  try {
    const body = record(payload, "payload");
    const resource = resourceOf(body);
    if (key === "") {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no evidence for an empty point key on ${resource}`,
      };
    }
    if (!Array.isArray(body.sources) || body.sources.length === 0) {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no per-point evidence is attached to ${resource}`,
      };
    }
    if (typeof body.as_of !== "string" || body.as_of === "") {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no evidence for ${key} on ${resource}: the payload has no as_of to bound it`,
      };
    }
    const asOfMs = instant(body.as_of, "payload.as_of");
    const named = sourceList(body).filter(
      (source) => Array.isArray(source.points) && source.points.includes(key),
    );
    if (named.length === 0) {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no source names ${key} on ${resource}`,
      };
    }

    const evidence = [];
    for (const source of named) {
      if (
        typeof source.published_at !== "string" ||
        typeof source.as_of !== "string" ||
        typeof source.kind !== "string"
      ) {
        continue;
      }
      let publishedMs;
      try {
        publishedMs = instant(source.published_at, "source.published_at");
      } catch {
        continue;
      }
      if (publishedMs > asOfMs) continue;
      evidence.push({
        source_id: source.source_id,
        published_at: source.published_at,
        as_of: source.as_of,
        kind: source.kind,
      });
    }

    if (evidence.length === 0) {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no source for ${key} on ${resource} is published at or before the payload's as_of`,
      };
    }

    evidence.sort((left, right) => {
      const delta = Date.parse(left.published_at) - Date.parse(right.published_at);
      if (delta !== 0) return delta;
      return left.source_id < right.source_id ? -1 : left.source_id > right.source_id ? 1 : 0;
    });
    return { state: "ok", evidence };
  } catch (error) {
    return {
      state: "no_evidence",
      pointKey: key,
      message: `no evidence for ${key}: ${errorMessage(error)}`,
    };
  }
}

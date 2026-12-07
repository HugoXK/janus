/**
 * As-of-gated chart primitives for the no-build console.
 *
 * Pure functions only: no clock, no random id, no transport. The same panel
 * payload and selector always produce the same SVG bytes, so a drawing can be
 * asserted in a test and compared in a screenshot. Payload text is data, never
 * markup: every value that reaches the SVG is escaped.
 *
 * The console and the DSH plugin speak the same four states: `ok`,
 * `not_materialized`, `stale`, `error`. A chart never draws an instant nobody
 * chose, and a payload dated after the selector is refused rather than drawn.
 * A payload dated before the selector is the latest materialization visible at
 * that instant; the caption names its own `as_of` so the difference is visible.
 */

import { translator } from "./i18n.js";

let chartLocale = "en";
let ct = translator(chartLocale);

/**
 * Select the language used for chart chrome (lane labels, axis titles,
 * captions). Data values and identifiers are never translated. The default is
 * English so a node test does not depend on the console's boot path.
 */
export function setChartLocale(locale) {
  chartLocale = locale === "zh" ? "zh" : "en";
  ct = translator(chartLocale);
}

const WIDTH = 720;
const PAD = 16;
const LANE = 128;
const LANE_TOP = PAD + 26;
const ZERO = 62;
const MAX_BAR = 34;
const PLOT_WIDTH = WIDTH - PAD * 2;
const LABEL_LIMIT = 18;

const CAL_SIZE = 360;
const CAL_PAD = 44;
const CAL_PLOT = CAL_SIZE - CAL_PAD * 2;

const ROT_SIZE = 560;
const ROT_PAD = 54;
const ROT_PLOT = ROT_SIZE - ROT_PAD * 2;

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
    return { series: [{ id: "indices", label: ct("indices", "指数"), points }], dropped };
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
      series: [{ id: "relative_return_63d", label: ct("relative return 63d", "63日相对收益"), points }],
      dropped,
    };
  }

  if (panel === "stock") {
    const features = record(payload.features, "payload.features");
    const series = [];
    if (typeof payload.close === "number" && Number.isFinite(payload.close)) {
      series.push({
        id: "close",
        label: ct("close", "收盘"),
        points: [{ key: "close", label: ct("close", "收盘"), value: payload.close }],
      });
    }
    const points = [];
    for (const key of sortKeys(features)) {
      const value = features[key];
      if (typeof value !== "number" || !Number.isFinite(value)) continue;
      points.push({ key: `features.${key}`, label: key, value });
    }
    if (points.length > 0) {
      series.push({ id: "features", label: ct("features", "特征"), points });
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
    parts.push(`<text class="chart-meta" x="${PAD}" y="${zero + 24}">${escapeXml(ct("no points at this instant", "此时点无数据"))}</text>`);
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
  const title = `${series.map((lane) => lane.label).join(ct(" and ", " 与 "))} ${ct("at", "时点")} ${payloadAsOf}`;
  const readAt = sameInstant ? "" : ` · ${ct("read at", "读取于")} ${selector}`;
  const parts = [
    `<svg class="chart-svg" xmlns="http://www.w3.org/2000/svg" ` +
      `viewBox="0 0 ${WIDTH} ${height}" role="img">`,
    `<title>${escapeXml(title)}</title>`,
    `<desc>${escapeXml(ct("Bar chart. Exact values are listed below the figure.", "柱状图。精确数值列在图下方。"))}</desc>`,
    `<text class="chart-meta" x="${PAD}" y="${PAD + 12}">${escapeXml(ct("as-of", "时点"))}=${escapeXml(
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
        message: ct(`Not materialized: ${resource}${hint}`, `未物化：${resource}${hint}`),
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
        message: ct(`stale as-of: payload ${payloadAsOf} is after the selector ${selector}`, `时点过期：载荷 ${payloadAsOf} 晚于所选时点 ${selector}`),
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
        message: ct(`no evidence for an empty point key on ${resource}`, `${resource} 上的数据点键为空，无法定位证据`),
      };
    }
    if (!Array.isArray(body.sources) || body.sources.length === 0) {
      return {
        state: "no_evidence",
        pointKey: key,
        message: ct(`no per-point evidence is attached to ${resource}`, `${resource} 没有附带逐点证据`),
      };
    }
    if (typeof body.as_of !== "string" || body.as_of === "") {
      return {
        state: "no_evidence",
        pointKey: key,
        message: ct(`no evidence for ${key} on ${resource}: the payload has no as_of to bound it`, `${resource} 上的 ${key} 没有证据：载荷没有 as_of 可作边界`),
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
        message: ct(`no source names ${key} on ${resource}`, `没有来源为 ${resource} 上的 ${key} 提供证据`),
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
        message: ct(`no source for ${key} on ${resource} is published at or before the payload's as_of`, `${resource} 上的 ${key} 没有在载荷 as_of 或之前发布的来源`),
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
      message: ct(`no evidence for ${key}: ${errorMessage(error)}`, `${key} 没有证据：${errorMessage(error)}`),
    };
  }
}

/**
 * Relative rotation: RS ratio on x, RS momentum on y, both centred on 100.
 * Top-right is leading, top-left improving, bottom-right weakening,
 * bottom-left lagging. Bubble area grows with breadth.
 */
export function rotationChart(sectors) {
  try {
    if (!Array.isArray(sectors)) fail("sectors must be an array");
    const rows = [];
    sectors.forEach((row, index) => {
      const item = record(row, `sectors[${index}]`);
      const sector = nonEmpty(item.sector, `sectors[${index}].sector`);
      const ratio = finite(item.rs_ratio, `sectors[${index}].rs_ratio`);
      const momentum = finite(item.rs_momentum, `sectors[${index}].rs_momentum`);
      const breadth = finite(item.breadth, `sectors[${index}].breadth`);
      const relative = finite(
        item.relative_return_63d,
        `sectors[${index}].relative_return_63d`,
      );
      if (breadth < 0 || breadth > 1) {
        fail(`sectors[${index}].breadth must stay inside [0, 1]`);
      }
      const quadrant =
        ratio >= 100 && momentum >= 100
          ? "leading"
          : ratio < 100 && momentum >= 100
            ? "improving"
            : ratio >= 100 && momentum < 100
              ? "weakening"
              : "lagging";
      rows.push({ sector, ratio, momentum, breadth, relative, quadrant });
    });

    if (rows.length === 0) {
      return {
        state: "empty",
        message: ct("No sector rows: a rotation map needs at least one sector.", "没有行业数据：轮动图至少需要一个行业。"),
      };
    }

    rows.sort(
      (left, right) =>
        left.ratio - right.ratio ||
        left.momentum - right.momentum ||
        (left.sector < right.sector ? -1 : left.sector > right.sector ? 1 : 0),
    );
    const deviation = rows.reduce(
      (max, row) =>
        Math.max(max, Math.abs(row.ratio - 100), Math.abs(row.momentum - 100)),
      0,
    );
    const span = Math.max(2, Math.ceil(deviation * 1.25));
    const x = (value) => ROT_PAD + ((value - (100 - span)) / (span * 2)) * ROT_PLOT;
    const y = (value) =>
      ROT_PAD + ((100 + span - value) / (span * 2)) * ROT_PLOT;

    const quadrants = { leading: 0, improving: 0, weakening: 0, lagging: 0 };
    for (const row of rows) quadrants[row.quadrant] += 1;

    const half = ROT_PLOT / 2;
    const parts = [
      `<svg class="chart-svg rotation-svg" xmlns="http://www.w3.org/2000/svg" ` +
        `viewBox="0 0 ${ROT_SIZE} ${ROT_SIZE}" role="img">`,
      `<title>${escapeXml(ct(`Relative rotation of ${rows.length} sectors`, `${rows.length} 个行业的相对轮动`))}</title>`,
      `<desc>${escapeXml(ct("RS ratio against RS momentum, both centred on 100. Bubbles grow with breadth.", "相对强弱比与相对动量，均以 100 为中心。气泡面积随广度增长。"))}</desc>`,
      `<rect class="rot-quad" data-quad="improving" x="${ROT_PAD}" y="${ROT_PAD}" width="${half}" height="${half}"/>`,
      `<rect class="rot-quad" data-quad="leading" x="${ROT_PAD + half}" y="${ROT_PAD}" width="${half}" height="${half}"/>`,
      `<rect class="rot-quad" data-quad="lagging" x="${ROT_PAD}" y="${ROT_PAD + half}" width="${half}" height="${half}"/>`,
      `<rect class="rot-quad" data-quad="weakening" x="${ROT_PAD + half}" y="${ROT_PAD + half}" width="${half}" height="${half}"/>`,
    ];

    for (const tick of [100 - span, 100, 100 + span]) {
      parts.push(
        `<line class="grid" x1="${x(tick).toFixed(2)}" y1="${ROT_PAD}" ` +
          `x2="${x(tick).toFixed(2)}" y2="${ROT_PAD + ROT_PLOT}"/>`,
        `<line class="grid" x1="${ROT_PAD}" y1="${y(tick).toFixed(2)}" ` +
          `x2="${ROT_PAD + ROT_PLOT}" y2="${y(tick).toFixed(2)}"/>`,
        `<text class="tick" x="${x(tick).toFixed(2)}" y="${ROT_PAD + ROT_PLOT + 16}" ` +
          `text-anchor="middle">${tick}</text>`,
        `<text class="tick" x="${ROT_PAD - 10}" y="${(y(tick) + 3).toFixed(2)}" ` +
          `text-anchor="end">${tick}</text>`,
      );
    }

    const labels = [
      ["improving", ROT_PAD + 10, ROT_PAD + 18, "start"],
      ["leading", ROT_PAD + ROT_PLOT - 10, ROT_PAD + 18, "end"],
      ["lagging", ROT_PAD + 10, ROT_PAD + ROT_PLOT - 10, "start"],
      ["weakening", ROT_PAD + ROT_PLOT - 10, ROT_PAD + ROT_PLOT - 10, "end"],
    ];
    for (const [name, lx, ly, anchor] of labels) {
      parts.push(
        `<text class="rot-label" x="${lx}" y="${ly}" text-anchor="${anchor}">${escapeXml(
          ct(
            name,
            name === "leading" ? "领先" : name === "improving" ? "改善" : name === "weakening" ? "走弱" : "落后",
          ),
        )}</text>`,
      );
    }

    // Names live in the legend below the drawing, not on the bubbles: a real
    // cross-section clusters near the centre, and eleven labels there collide
    // into unreadable strings. The `<title>` keeps each bubble identifiable on
    // hover and to a screen reader.
    rows.forEach((row) => {
      const radius = 7 + 9 * Math.sqrt(row.breadth);
      const cx = x(row.ratio);
      const cy = y(row.momentum);
      parts.push(
        `<circle class="rot-point" data-quad="${row.quadrant}" ` +
          `data-sector="${escapeXml(row.sector)}" ` +
          `cx="${cx.toFixed(2)}" cy="${cy.toFixed(2)}" r="${radius.toFixed(2)}">` +
          `<title>${escapeXml(row.sector)} · ${escapeXml(ct("RS ratio", "相对强弱比"))} ${row.ratio.toFixed(1)} · ` +
          `${escapeXml(ct("momentum", "动量"))} ${row.momentum.toFixed(1)} · ${escapeXml(ct("breadth", "广度"))} ${(row.breadth * 100).toFixed(0)}% · ` +
          `63d ${(row.relative * 100).toFixed(1)}%</title>` +
          `</circle>`,
      );
    });

    parts.push(
      `<text class="axis-title" x="${ROT_PAD + ROT_PLOT / 2}" y="${ROT_SIZE - 12}" ` +
        `text-anchor="middle">${escapeXml(ct("RS ratio", "相对强弱比"))}</text>`,
      `<text class="axis-title" x="16" y="${ROT_PAD + ROT_PLOT / 2}" ` +
        `text-anchor="middle" transform="rotate(-90 16 ${ROT_PAD + ROT_PLOT / 2})">` +
        `${escapeXml(ct("RS momentum", "相对动量"))}</text>`,
      "</svg>",
    );

    return {
      state: "ok",
      svg: parts.join(""),
      points: rows.length,
      span,
      quadrants,
      rows: rows.map((row) => ({ ...row })),
    };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

/**
 * A reliability diagram: stated probability on x, observed frequency on y, the
 * diagonal for perfect calibration. A dot's radius encodes the bucket's count.
 * Empty buckets are not drawn and are not counted as measured.
 */
export function reliabilityChart(buckets) {
  try {
    if (!Array.isArray(buckets)) fail("reliability buckets must be an array");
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
        state: "empty",
        message: ct("No populated bucket: a reliability diagram needs settled forecasts.", "没有已结算样本：可靠性图需要已结算的预测。"),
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

    const parts = [
      `<svg class="chart-svg reliability-svg" xmlns="http://www.w3.org/2000/svg" ` +
        `viewBox="0 0 ${CAL_SIZE} ${CAL_SIZE}" role="img">`,
      `<title>${escapeXml(ct("Reliability diagram", "可靠性图"))}</title>`,
      `<desc>${escapeXml(ct("Stated probability against observed frequency. The diagonal is perfect calibration.", "陈述概率对实际频率。对角线表示完美校准。"))}</desc>`,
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
          `<title>${escapeXml(ct("stated", "陈述"))} ${bucket.predicted.toFixed(2)} · ${escapeXml(ct("observed", "实际"))} ${bucket.observed.toFixed(2)} · n=${bucket.count}</title>` +
          `</circle>`,
      );
    }

    parts.push(
      `<text class="axis-title" x="${CAL_PAD + CAL_PLOT / 2}" y="${CAL_SIZE - 8}" ` +
        `text-anchor="middle">${escapeXml(ct("stated probability", "陈述概率"))}</text>`,
    );
    parts.push(
      `<text class="axis-title" x="14" y="${CAL_PAD + CAL_PLOT / 2}" ` +
        `text-anchor="middle" transform="rotate(-90 14 ${CAL_PAD + CAL_PLOT / 2})">` +
        `${escapeXml(ct("observed frequency", "实际频率"))}</text>`,
    );
    parts.push("</svg>");

    return { state: "ok", svg: parts.join(""), points: usable.length, maxCount };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

/**
 * A sparkline over stored observations, not a market series.
 *
 * The caller passes rows it already read at one cut. The drawing is scaled to
 * the rows given, so a reader cannot mistake the first point for "the start of
 * history": the caption states the window and the count. Two points are the
 * minimum; one point is not a line and is refused rather than drawn flat.
 */
export function priceSparkline(points) {
  try {
    if (!Array.isArray(points)) fail("sparkline points must be an array");
    const usable = points.map((point, index) => {
      const item = record(point, `points[${index}]`);
      return {
        at: instant(item.at, `points[${index}].at`),
        value: finite(item.value, `points[${index}].value`),
      };
    });
    usable.sort((left, right) => left.at - right.at || left.value - right.value);
    if (usable.length < 2) {
      return {
        state: "empty",
        message: ct("A line needs at least two stored observations.", "折线至少需要两条已存储的观察。"),
      };
    }

    const width = 720;
    const height = 150;
    const padX = 14;
    const padTop = 18;
    const padBottom = 20;
    const low = Math.min(...usable.map((point) => point.value));
    const high = Math.max(...usable.map((point) => point.value));
    const spread = high - low;
    const pad = spread === 0 ? Math.max(Math.abs(high) * 0.01, 0.01) : spread * 0.08;
    const floor = low - pad;
    const ceiling = high + pad;
    const x = (at) =>
      usable[0].at === usable.at(-1).at
        ? padX + (width - padX * 2) / 2
        : padX +
          ((at - usable[0].at) / (usable.at(-1).at - usable[0].at)) *
            (width - padX * 2);
    const y = (value) =>
      padTop +
      (1 - (value - floor) / (ceiling - floor)) * (height - padTop - padBottom);

    const line = usable
      .map((point, index) => `${index === 0 ? "M" : "L"}${x(point.at).toFixed(2)},${y(point.value).toFixed(2)}`)
      .join(" ");
    const area =
      `${line} L${x(usable.at(-1).at).toFixed(2)},${(height - padBottom).toFixed(2)} ` +
      `L${x(usable[0].at).toFixed(2)},${(height - padBottom).toFixed(2)} Z`;
    const first = usable[0].value;
    const last = usable.at(-1).value;
    const change = first === 0 ? null : (last - first) / Math.abs(first);
    const changeText =
      change === null ? "" : ct(`, change ${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)} percent`, `，变化 ${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)}%`);

    const parts = [
      `<svg class="chart-svg spark-svg" xmlns="http://www.w3.org/2000/svg" ` +
        `viewBox="0 0 ${width} ${height}" role="img">`,
      `<title>${escapeXml(ct("Stored observations", "已存储观察"))}</title>`,
      `<desc>${escapeXml(ct(`${usable.length} stored observations, first ${first}, last ${last}${changeText}.`, `${usable.length} 条已存储观察，首值 ${first}，末值 ${last}${changeText}。`))}</desc>`,
      `<line class="spark-base" x1="${padX}" y1="${(height - padBottom).toFixed(2)}" ` +
        `x2="${width - padX}" y2="${(height - padBottom).toFixed(2)}"/>`,
      `<path class="spark-area" d="${area}"/>`,
      `<path class="spark-line" d="${line}"/>`,
    ];
    for (const [index, point] of usable.entries()) {
      if (index !== 0 && index !== usable.length - 1) continue;
      parts.push(
        `<circle class="spark-dot" data-edge="${index === 0 ? "first" : "last"}" ` +
          `cx="${x(point.at).toFixed(2)}" cy="${y(point.value).toFixed(2)}" r="${index === 0 ? 2.5 : 3.5}"/>`,
      );
    }
    parts.push("</svg>");

    return {
      state: "ok",
      svg: parts.join(""),
      points: usable.length,
      first,
      last,
      change,
      from: usable[0].at,
      to: usable.at(-1).at,
    };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

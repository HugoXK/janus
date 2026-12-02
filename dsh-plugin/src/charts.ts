import type { Panel } from "./panels.js";

/**
 * The chart layer above the panels: a chart may not exist without the instant
 * it was drawn for. `renderChart` therefore gates every payload on `asOf`,
 * drops observations the selector could not have seen, and refuses to draw
 * anything when the gate cannot be evaluated.
 *
 * Everything here is pure: no clock, no random id, no transport. Two calls
 * with the same descriptor, payload and options return the same bytes.
 */

export interface SourceRef {
  source_id: string;
  published_at?: string;
  as_of?: string;
  kind?: string;
  /** Point keys this source supports, e.g. `indices.SPX`. */
  points?: string[];
}

export interface ChartPoint {
  key: string;
  label: string;
  value: number;
}

export interface ChartSeries {
  id: string;
  label: string;
  points: ChartPoint[];
}

export interface ChartProvenance {
  as_of: string;
  features_hash: string;
  sources: SourceRef[];
}

export interface ChartOptions {
  /** The instant the reader selected. Required: a chart never guesses it. */
  asOf?: string;
}

export interface ChartOk {
  state: "ok";
  svg: string;
  series: ChartSeries[];
  /** Points whose own `as_of` is later than the selector; never drawn. */
  dropped: number;
  provenance: ChartProvenance;
}

export interface ChartStale {
  state: "stale";
  selector: string;
  payloadAsOf: string;
  message: string;
}

export interface ChartNotMaterialized {
  state: "not_materialized";
  resource: string;
  message: string;
}

export interface ChartError {
  state: "error";
  message: string;
}

export type ChartView = ChartOk | ChartStale | ChartNotMaterialized | ChartError;

export interface DrillEvidence {
  source_id: string;
  published_at: string;
  as_of: string;
  kind: string;
}

export interface DrillOk {
  state: "ok";
  evidence: DrillEvidence[];
}

export interface DrillNoEvidence {
  state: "no_evidence";
  pointKey: string;
  message: string;
}

export type DrillView = DrillOk | DrillNoEvidence;

export interface ProvenanceOk {
  state: "ok";
  lines: string[];
}

export interface ProvenanceError {
  state: "error";
  message: string;
}

export type ProvenanceView = ProvenanceOk | ProvenanceError;

const SVG_WIDTH = 720;
const SVG_LANE = 96;
const SVG_PAD = 16;
const SVG_BASELINE = 44;
const SVG_PLOT_WIDTH = 640;

function fail(message: string): never {
  throw new Error(message);
}

function record(value: unknown, field: string): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    fail(`${field} must be an object`);
  }
  return value as Record<string, unknown>;
}

function finite(value: unknown, field: string): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    fail(`${field} must be a finite number`);
  }
  return value;
}

function nonEmpty(value: unknown, field: string): string {
  if (typeof value !== "string" || value.trim() === "") {
    fail(`${field} must be a non-empty string`);
  }
  return value;
}

/** ISO instants compare as instants; a prefix comparison would lie. */
function instant(value: unknown, field: string): number {
  const parsed = Date.parse(nonEmpty(value, field));
  if (Number.isNaN(parsed)) fail(`${field} must be an ISO instant`);
  return parsed;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Strip control characters and XML metacharacters: payload text is data. */
function escapeXml(value: string): string {
  return value
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function formatNumber(value: number): string {
  return value.toFixed(3);
}

function sortKeys(source: Record<string, unknown>): string[] {
  // Stable and locale-independent: code-unit order, never insertion order.
  return Object.keys(source).sort((left, right) => (left < right ? -1 : left > right ? 1 : 0));
}

/** The resource a payload belongs to, for messages that must name it. */
function resourceOf(payload: Record<string, unknown>): string {
  if (typeof payload.resource === "string" && payload.resource !== "") {
    return payload.resource;
  }
  if (typeof payload.panel === "string" && payload.panel !== "") {
    return `janus://${payload.panel}`;
  }
  if (Array.isArray(payload.sectors)) return "janus://sector";
  if (typeof payload.entity_id === "string") return "janus://stock";
  return "janus://market";
}

function sourceList(payload: Record<string, unknown>): SourceRef[] {
  if (!Array.isArray(payload.sources)) return [];
  return payload.sources.filter(
    (item): item is SourceRef =>
      item !== null && typeof item === "object" && typeof (item as SourceRef).source_id === "string",
  );
}

function provenanceOf(payload: Record<string, unknown>): ChartProvenance {
  const asOf = nonEmpty(payload.as_of, "payload.as_of");
  const hash = nonEmpty(payload.features_hash, "payload.features_hash");
  const sources = [...sourceList(payload)].sort((left, right) =>
    left.source_id < right.source_id ? -1 : left.source_id > right.source_id ? 1 : 0,
  );
  return { as_of: asOf, features_hash: hash, sources };
}

function rowInstant(row: Record<string, unknown>, field: string): number | undefined {
  if (!Object.prototype.hasOwnProperty.call(row, "as_of")) return undefined;
  if (row.as_of === null || row.as_of === undefined) return undefined;
  return instant(row.as_of, field);
}

/** Map one payload onto lanes of chartable points, dropping the future. */
function buildSeries(
  panel: string,
  payload: Record<string, unknown>,
  selector: number,
): { series: ChartSeries[]; dropped: number } {
  let dropped = 0;

  if (panel === "market") {
    const indices = record(payload.indices, "payload.indices");
    const points: ChartPoint[] = sortKeys(indices).map((key) => ({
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
      const sector = nonEmpty(item.sector, `sectors[${index}].sector`);
      const value = finite(
        item.relative_return_63d,
        `sectors[${index}].relative_return_63d`,
      );
      const asOf = rowInstant(item, `sectors[${index}].as_of`);
      return { sector, value, asOf };
    });
    rows.sort((left, right) =>
      left.sector < right.sector ? -1 : left.sector > right.sector ? 1 : 0,
    );
    const points: ChartPoint[] = [];
    for (const row of rows) {
      if (row.asOf !== undefined && row.asOf > selector) {
        dropped += 1;
        continue;
      }
      points.push({
        key: `sectors.${row.sector}.relative_return_63d`,
        label: row.sector,
        value: row.value,
      });
    }
    return { series: [{ id: "relative_return_63d", label: "relative return 63d", points }], dropped };
  }

  if (panel === "stock") {
    const features = record(payload.features, "payload.features");
    const points: ChartPoint[] = [];
    for (const key of sortKeys(features)) {
      if (typeof features[key] !== "number" || !Number.isFinite(features[key])) continue;
      points.push({ key: `features.${key}`, label: key, value: features[key] as number });
    }
    if (typeof payload.close === "number" && Number.isFinite(payload.close)) {
      points.push({ key: "close", label: "close", value: payload.close });
    }
    return { series: [{ id: "features", label: "features", points }], dropped };
  }

  fail(`no chart series for panel ${panel}`);
}

function laneSvg(series: ChartSeries, lane: number): string[] {
  const top = SVG_PAD + 20 + lane * SVG_LANE;
  const baseline = top + SVG_BASELINE;
  const parts: string[] = [];
  parts.push(
    `<text x="${SVG_PAD}" y="${top + 16}" font-family="monospace" font-size="12">${escapeXml(
      series.label,
    )}</text>`,
  );
  parts.push(
    `<path d="M${SVG_PAD} ${baseline} H${SVG_PAD + SVG_PLOT_WIDTH}" stroke="#888" stroke-width="1" fill="none"/>`,
  );

  const points = series.points;
  if (points.length === 0) {
    parts.push(
      `<text x="${SVG_PAD}" y="${baseline + 16}" font-family="monospace" font-size="11">no points</text>`,
    );
    return parts;
  }

  const magnitude = points.reduce((max, point) => Math.max(max, Math.abs(point.value)), 0) || 1;
  const slot = Math.floor(SVG_PLOT_WIDTH / points.length);
  const barWidth = Math.max(4, Math.min(48, slot - 8));
  points.forEach((point, index) => {
    const x = SVG_PAD + index * slot + 4;
    const height = Math.round((Math.abs(point.value) / magnitude) * (SVG_LANE - SVG_BASELINE - 12));
    const y = point.value >= 0 ? baseline - height : baseline;
    parts.push(
      `<rect x="${x}" y="${y}" width="${barWidth}" height="${Math.max(1, height)}" fill="#4a7ab5"/>`,
    );
    parts.push(
      `<text x="${x}" y="${baseline + 14}" font-family="monospace" font-size="10">${escapeXml(
        `${point.label}=${formatNumber(point.value)}`,
      )}</text>`,
    );
  });
  return parts;
}

function svgFor(series: ChartSeries[], provenance: ChartProvenance): string {
  const height = SVG_PAD * 2 + 20 + series.length * SVG_LANE;
  const parts: string[] = [];
  parts.push(
    `<svg xmlns="http://www.w3.org/2000/svg" width="${SVG_WIDTH}" height="${height}" viewBox="0 0 ${SVG_WIDTH} ${height}" role="img">`,
  );
  parts.push(
    `<text x="${SVG_PAD}" y="${SVG_PAD + 12}" font-family="monospace" font-size="12">as-of=${escapeXml(
      provenance.as_of,
    )} features_hash=${escapeXml(provenance.features_hash.slice(0, 12))}</text>`,
  );
  series.forEach((lane, index) => {
    parts.push(...laneSvg(lane, index));
  });
  parts.push("</svg>");
  return parts.join("");
}

/**
 * Draw a panel payload at one instant. Four states, no fifth:
 * `not_materialized`, `error`, `stale`, `ok`.
 */
export function renderChart(
  descriptor: Panel,
  payload: unknown,
  options: ChartOptions,
): ChartView {
  try {
    const body = record(payload, "payload");
    if (body.status === "not_materialized") {
      const hint = typeof body.hint === "string" ? `: ${body.hint}` : "";
      return {
        state: "not_materialized",
        resource: descriptor.resource,
        message: `Not materialized: ${descriptor.resource}${hint}`,
      };
    }

    const selector = options && typeof options.asOf === "string" ? options.asOf : "";
    if (selector.trim() === "") {
      fail("an as-of selector is required; a chart cannot draw an instant nobody chose");
    }
    const selectorMs = instant(selector, "options.asOf");

    if (typeof body.as_of !== "string" || body.as_of === "") {
      fail("payload is missing as_of; refusing to draw an undated chart");
    }
    const payloadAsOf = body.as_of;
    const payloadMs = instant(payloadAsOf, "payload.as_of");

    if (selectorMs !== payloadMs) {
      return {
        state: "stale",
        selector,
        payloadAsOf,
        message: `stale as-of: selector ${selector} does not match payload ${payloadAsOf}`,
      };
    }

    const provenance = provenanceOf(body);
    const { series, dropped } = buildSeries(descriptor.id, body, selectorMs);
    if (series.every((lane) => lane.points.length === 0)) {
      fail(`no chartable values for ${descriptor.resource} at ${payloadAsOf}`);
    }

    return {
      state: "ok",
      svg: svgFor(series, provenance),
      series,
      dropped,
      provenance,
    };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

/**
 * The evidence behind one point. A point without evidence answers
 * `no_evidence` with the point key in the message: never an empty success.
 */
export function drillDown(payload: unknown, pointKey: string): DrillView {
  const key = typeof pointKey === "string" ? pointKey : "";
  let resource = "janus://market";
  try {
    const body = record(payload, "payload");
    resource = resourceOf(body);
    if (key === "") {
      return { state: "no_evidence", pointKey: key, message: `no evidence for an empty point key on ${resource}` };
    }
    if (typeof body.as_of !== "string" || body.as_of === "") {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no evidence for ${key} on ${resource}: payload has no as_of to bound it`,
      };
    }
    const asOfMs = instant(body.as_of, "payload.as_of");

    const usable: DrillEvidence[] = [];
    for (const source of sourceList(body)) {
      const points = Array.isArray(source.points) ? source.points : [];
      if (!points.includes(key)) continue;
      if (
        typeof source.source_id !== "string" ||
        source.source_id === "" ||
        typeof source.published_at !== "string" ||
        typeof source.as_of !== "string" ||
        typeof source.kind !== "string"
      ) {
        continue;
      }
      const publishedMs = Date.parse(source.published_at);
      if (Number.isNaN(publishedMs) || publishedMs > asOfMs) continue;
      usable.push({
        source_id: source.source_id,
        published_at: source.published_at,
        as_of: source.as_of,
        kind: source.kind,
      });
    }

    if (usable.length === 0) {
      return {
        state: "no_evidence",
        pointKey: key,
        message: `no evidence for ${key} on ${resource}`,
      };
    }

    usable.sort((left, right) => {
      const delta = Date.parse(left.published_at) - Date.parse(right.published_at);
      if (delta !== 0) return delta;
      return left.source_id < right.source_id ? -1 : left.source_id > right.source_id ? 1 : 0;
    });
    return { state: "ok", evidence: usable };
  } catch (error) {
    return {
      state: "no_evidence",
      pointKey: key,
      message: `no evidence for ${key} on ${resource}: ${errorMessage(error)}`,
    };
  }
}

/** The provenance panel: `as_of` is line one, never an afterthought. */
export function renderProvenance(payload: unknown): ProvenanceView {
  try {
    const body = record(payload, "payload");
    if (typeof body.as_of !== "string" || body.as_of === "") {
      return { state: "error", message: "as-of missing" };
    }
    const hash =
      typeof body.features_hash === "string" && body.features_hash !== ""
        ? body.features_hash
        : "—";
    const sources = [...sourceList(body)].sort((left, right) =>
      left.source_id < right.source_id ? -1 : left.source_id > right.source_id ? 1 : 0,
    );
    const lines = [`as_of=${body.as_of}`, `features_hash=${hash}`];
    for (const source of sources) {
      lines.push(
        `source ${source.source_id} published_at=${source.published_at ?? "—"} as_of=${
          source.as_of ?? "—"
        } kind=${source.kind ?? "—"}`,
      );
    }
    return { state: "ok", lines };
  } catch (error) {
    return { state: "error", message: errorMessage(error) };
  }
}

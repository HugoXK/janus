import type { MarketDashboard, SectorDashboard, StockDashboard } from "./contracts.js";
import type { Panel } from "./panels.js";

/**
 * Explicit panel states. `not_materialized` is a first-class answer, never a
 * blank panel: the renderer either has a payload it can read or it says why
 * not, in the same breath.
 */
export type PanelState = "loading" | "ok" | "not_materialized" | "error";

export interface PanelField {
  label: string;
  value: string;
}

export interface PanelSection {
  label: string;
  fields: PanelField[];
}

export interface PanelView {
  /** Descriptor id, e.g. `market`. */
  panel: string;
  /** Canonical resource, e.g. `janus://market`. */
  resource: string;
  title: string;
  state: PanelState;
  /** Always set for the three non-`ok` states; empty for `ok`. */
  message: string;
  sections: PanelSection[];
  /** Provenance line (`as_of`, `features_hash`) when the payload carries one. */
  footer: string;
  /** `ok` with no renderable values: visible as "No data", not as blankness. */
  empty: boolean;
}

export interface NotMaterializedPayload {
  status: "not_materialized";
  panel?: string;
  hint?: string;
}

const PANEL_IDS = ["market", "sector", "stock"] as const;

export type PanelId = (typeof PANEL_IDS)[number];

export function isPanelId(value: string): value is PanelId {
  return (PANEL_IDS as readonly string[]).includes(value);
}

/** Strip control characters so no payload value can forge a report line. */
function text(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    return Math.abs(value) >= 1000 ? value.toFixed(1) : value.toFixed(3);
  }
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "string") {
    return value.replace(/[\u0000-\u001f\u007f]+/g, " ").trim() || "—";
  }
  const encoded = JSON.stringify(value) ?? "";
  return encoded.replace(/[\u0000-\u001f\u007f]+/g, " ").trim() || "—";
}

function record(value: unknown, field: string): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`${field} must be an object`);
  }
  return value as Record<string, unknown>;
}

function number(value: unknown, field: string): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new Error(`${field} must be a finite number`);
  }
  return value;
}

function string(value: unknown, field: string): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new Error(`${field} must be a non-empty string`);
  }
  return value;
}

function grid(source: Record<string, unknown>, field: string): PanelField[] {
  return Object.keys(source)
    .sort()
    .map((key) => ({ label: text(key), value: text(record(source, field)[key]) }));
}

function footerOf(payload: Record<string, unknown>): string {
  const asOf = typeof payload.as_of === "string" ? text(payload.as_of) : "—";
  const hash = typeof payload.features_hash === "string" ? text(payload.features_hash) : "—";
  return `as_of ${asOf} · ${hash}`;
}

function marketSections(payload: Record<string, unknown>): PanelSection[] {
  return [
    { label: "regime", fields: [{ label: "regime", value: text(string(payload.regime, "regime")) }] },
    { label: "indices", fields: grid(record(payload.indices, "indices"), "indices") },
    { label: "breadth", fields: grid(record(payload.breadth, "breadth"), "breadth") },
    { label: "volatility", fields: grid(record(payload.volatility, "volatility"), "volatility") },
  ];
}

function sectorSections(payload: Record<string, unknown>): PanelSection[] {
  const rows = payload.sectors;
  if (!Array.isArray(rows)) throw new Error("sectors must be an array");
  return rows.map((raw, index) => {
    const row = record(raw, `sectors[${index}]`);
    return {
      label: text(string(row.sector, `sectors[${index}].sector`)),
      fields: [
        { label: "quadrant", value: text(string(row.quadrant, `sectors[${index}].quadrant`)) },
        {
          label: "relative_return_63d",
          value: text(number(row.relative_return_63d, `sectors[${index}].relative_return_63d`)),
        },
        { label: "rs_ratio", value: text(number(row.rs_ratio, `sectors[${index}].rs_ratio`)) },
        {
          label: "rs_momentum",
          value: text(number(row.rs_momentum, `sectors[${index}].rs_momentum`)),
        },
        { label: "breadth", value: text(number(row.breadth, `sectors[${index}].breadth`)) },
      ],
    };
  });
}

function stockSections(payload: Record<string, unknown>): PanelSection[] {
  const features = record(payload.features, "features");
  return [
    {
      label: "identity",
      fields: [
        { label: "entity_id", value: text(string(payload.entity_id, "entity_id")) },
        { label: "close", value: text(number(payload.close, "close")) },
      ],
    },
    { label: "features", fields: grid(features, "features") },
  ];
}

const SECTIONS: Record<PanelId, (payload: Record<string, unknown>) => PanelSection[]> = {
  market: marketSections,
  sector: sectorSections,
  stock: stockSections,
};

function sectionsOf(panel: string, payload: Record<string, unknown>): PanelSection[] {
  if (!isPanelId(panel)) throw new Error(`unknown panel ${panel}`);
  return SECTIONS[panel](payload);
}

/** A payload is `not_materialized` when its own status says so. */
export function isNotMaterialized(payload: unknown): payload is NotMaterializedPayload {
  return (
    payload !== null &&
    typeof payload === "object" &&
    (payload as { status?: unknown }).status === "not_materialized"
  );
}

function decode(payload: unknown, resource: string): unknown {
  if (typeof payload !== "string") return payload;
  try {
    return JSON.parse(payload) as unknown;
  } catch {
    throw new Error(`${resource} payload is not valid JSON`);
  }
}

function view(panel: Panel, patch: Partial<PanelView>): PanelView {
  return {
    panel: panel.id,
    resource: panel.resource,
    title: panel.title,
    state: "ok",
    message: "",
    sections: [],
    footer: "",
    empty: true,
    ...patch,
  };
}

/** Pre-fetch state: visible as `Loading`, never as a blank panel. */
export function loadingPanel(panel: Panel): PanelView {
  return view(panel, {
    state: "loading",
    message: `Loading ${panel.resource}`,
    empty: false,
  });
}

/** Pure: descriptor plus payload in, explicit state out. No I/O, no clock. */
export function renderPanel(panel: Panel, payload: unknown): PanelView {
  let decoded: unknown;
  try {
    decoded = decode(payload, panel.resource);
  } catch (error) {
    return view(panel, {
      state: "error",
      message: error instanceof Error ? error.message : String(error),
      empty: false,
    });
  }

  if (decoded === null || decoded === undefined) {
    return view(panel, {
      state: "error",
      message: `no payload for ${panel.resource}`,
      empty: false,
    });
  }

  if (isNotMaterialized(decoded)) {
    const hint =
      typeof decoded.hint === "string" && decoded.hint.trim().length > 0
        ? ` — ${text(decoded.hint)}`
        : "";
    return view(panel, {
      state: "not_materialized",
      message: `Not materialized: ${panel.resource}${hint}`,
      empty: false,
    });
  }

  try {
    const body = record(decoded, `${panel.resource} payload`);
    const sections = sectionsOf(panel.id, body);
    const empty = sections.every((section) => section.fields.length === 0);
    return view(panel, {
      sections,
      footer: footerOf(body),
      empty,
      message: empty ? `No data for ${panel.resource}` : "",
    });
  } catch (error) {
    return view(panel, {
      state: "error",
      message: error instanceof Error ? error.message : String(error),
      empty: false,
    });
  }
}

/** Read one resource and render it; a rejected read becomes `error`. */
export async function renderFrom(
  panel: Panel,
  read: (uri: string) => Promise<unknown>,
): Promise<PanelView> {
  let payload: unknown;
  try {
    payload = await read(panel.resource);
  } catch (error) {
    return view(panel, {
      state: "error",
      message: `Failed to read ${panel.resource}: ${
        error instanceof Error ? error.message : String(error)
      }`,
      empty: false,
    });
  }
  return renderPanel(panel, payload);
}

export type PanelComponent = (state: PanelView) => string[];

/** One line per section field set; `table` keeps each section on one line. */
export function viewToLines(state: PanelView, options: { table?: boolean } = {}): string[] {
  const head = `${state.title} (${state.resource}) — ${state.state}`;
  if (state.state !== "ok") return [head, state.message];
  if (state.empty) return [head, state.message];
  const lines = [head];
  for (const section of state.sections) {
    if (section.fields.length === 0) {
      lines.push(`${section.label}: —`);
      continue;
    }
    if (options.table) {
      const cells = section.fields.map((field) => `${field.label} ${field.value}`);
      lines.push(`${section.label}: ${cells.join(" · ")}`);
      continue;
    }
    lines.push(`${section.label}:`);
    for (const field of section.fields) lines.push(`  ${field.label} ${field.value}`);
  }
  if (state.footer.length > 0) lines.push(state.footer);
  return lines;
}

/**
 * The three components consume a `PanelView`; they differ only in how dense a
 * section is drawn (sector rows read as lines, market and stock as grids).
 */
export const panelComponents: Record<PanelId, PanelComponent> = {
  market: (state) => viewToLines(state),
  sector: (state) => viewToLines(state, { table: true }),
  stock: (state) => viewToLines(state),
};

export type { MarketDashboard, SectorDashboard, StockDashboard };

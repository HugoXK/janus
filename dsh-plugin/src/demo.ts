import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { panels } from "./panels.js";
import type { Panel } from "./panels.js";
import { panelComponents, renderFrom } from "./panel-render.js";
import type { PanelId, PanelView } from "./panel-render.js";

const HERE = dirname(fileURLToPath(import.meta.url));
/** Compiled to `dist/`, so the committed fixtures are one directory up. */
const DEFAULT_FIXTURES = resolve(HERE, "..", "fixtures", "panels.json");

export interface FixtureFile {
  panels: Record<string, unknown>;
  not_materialized: Record<string, unknown>;
}

export const RENDERED_PANELS: PanelId[] = ["market", "sector", "stock"];

export function readFixtures(path: string): FixtureFile {
  const parsed = JSON.parse(readFileSync(path, "utf8")) as Partial<FixtureFile>;
  for (const key of ["panels", "not_materialized"] as const) {
    if (parsed[key] === null || typeof parsed[key] !== "object") {
      throw new Error(`fixtures file is missing "${key}": ${path}`);
    }
  }
  return parsed as FixtureFile;
}

/**
 * Fixture mode: the reader is a plain map lookup, so the render path has no
 * transport at all. An unknown URI throws instead of falling back to a request.
 */
export function fixtureReader(payloads: Record<string, unknown>) {
  return async (uri: string): Promise<unknown> => {
    if (!Object.prototype.hasOwnProperty.call(payloads, uri)) {
      throw new Error(`no fixture for ${uri}`);
    }
    return payloads[uri];
  };
}

export function descriptorFor(id: PanelId): Panel {
  const descriptor = panels.find((panel) => panel.id === id);
  if (!descriptor) throw new Error(`unknown panel ${id}`);
  return descriptor;
}

/** Render the three panels from a fixture map, without a network call. */
export async function renderFixtures(
  payloads: Record<string, unknown>,
): Promise<PanelView[]> {
  const read = fixtureReader(payloads);
  const views: PanelView[] = [];
  for (const id of RENDERED_PANELS) {
    views.push(await renderFrom(descriptorFor(id), read));
  }
  return views;
}

export async function renderFixtureFile(
  path: string = DEFAULT_FIXTURES,
  source: "panels" | "not_materialized" = "panels",
): Promise<PanelView[]> {
  const fixtures = readFixtures(path);
  return renderFixtures(fixtures[source]);
}

export function viewLines(views: PanelView[]): string[] {
  return views.flatMap((state) => {
    const component = panelComponents[state.panel as PanelId] ?? panelComponents.market;
    return [...component(state), ""];
  });
}

export async function main(argv: string[]): Promise<number> {
  const source = argv.includes("--not-materialized") ? "not_materialized" : "panels";
  const fileFlag = argv.indexOf("--file");
  const path = fileFlag >= 0 && argv[fileFlag + 1] ? argv[fileFlag + 1] : DEFAULT_FIXTURES;
  const views = await renderFixtureFile(path, source);
  for (const line of viewLines(views)) process.stdout.write(`${line}\n`);
  const failed = views.filter((state) => state.state === "error");
  return failed.length === 0 ? 0 : 1;
}

const invoked = process.argv[1] ? pathToFileURL(resolve(process.argv[1])).href : "";
if (import.meta.url === invoked) {
  main(process.argv.slice(2)).then(
    (code) => {
      process.exitCode = code;
    },
    (error: unknown) => {
      process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`);
      process.exitCode = 1;
    },
  );
}

/**
 * The mobile/PWA surface of the brief: an installable manifest, a cache plan
 * pinned to the payload's instant, and the four states a reader on a phone can
 * be in.
 *
 * The contract is deliberately small and pure. There is no service worker and
 * no push notification here, and no clock, browser object, or storage is
 * touched: callers inject the time, so the same payload and the same options
 * always answer the same way. A missing instant is an explicit error, never a
 * silent default.
 */

export interface ManifestIcon {
  src: string;
  sizes: string;
  type: string;
  purpose?: string;
}

export interface WebManifest {
  name: string;
  short_name: string;
  start_url: string;
  display: "standalone";
  icons: ManifestIcon[];
  background_color: string;
  theme_color: string;
  description?: string;
  scope?: string;
  orientation?: string;
}

const REQUIRED_MANIFEST_FIELDS = [
  "name",
  "short_name",
  "start_url",
  "display",
  "icons",
  "background_color",
  "theme_color",
] as const;

const TEXT_MANIFEST_FIELDS = [
  "name",
  "short_name",
  "start_url",
  "background_color",
  "theme_color",
] as const;

const BASE_MANIFEST: WebManifest = {
  name: "Janus",
  short_name: "Janus",
  description: "Point-in-time market beliefs, provenance, and the alert inbox.",
  start_url: "/",
  scope: "/",
  display: "standalone",
  orientation: "portrait",
  background_color: "#0b0f14",
  theme_color: "#0b0f14",
  icons: [
    {
      src: "/icons/janus-192.png",
      sizes: "192x192",
      type: "image/png",
      purpose: "any",
    },
    {
      src: "/icons/janus-512.png",
      sizes: "512x512",
      type: "image/png",
      purpose: "maskable",
    },
  ],
};

function validateManifest(manifest: Record<string, unknown>): void {
  for (const field of REQUIRED_MANIFEST_FIELDS) {
    const value = manifest[field];
    if (value === undefined || value === null) {
      throw new TypeError(`manifest is missing required field "${field}"`);
    }
  }
  for (const field of TEXT_MANIFEST_FIELDS) {
    const value = manifest[field];
    if (typeof value !== "string" || value.trim() === "") {
      throw new TypeError(`manifest is missing required field "${field}"`);
    }
  }
  if (manifest.display !== "standalone") {
    throw new TypeError('manifest field "display" must be "standalone"');
  }
  const icons = manifest.icons;
  if (!Array.isArray(icons) || icons.length === 0) {
    throw new TypeError('manifest field "icons" must be a non-empty array');
  }
  for (let index = 0; index < icons.length; index += 1) {
    const icon = icons[index];
    if (icon === null || typeof icon !== "object" || Array.isArray(icon)) {
      throw new TypeError(`manifest field "icons[${index}]" must be an object`);
    }
    for (const field of ["src", "sizes", "type"] as const) {
      const value = (icon as Record<string, unknown>)[field];
      if (typeof value !== "string" || value.trim() === "") {
        throw new TypeError(
          `manifest field "icons[${index}].${field}" must be a non-empty string`,
        );
      }
    }
  }
}

/**
 * Build the installable manifest. `overrides` exists for branding and colours;
 * every required field is still validated afterwards, so an override that
 * blanks one names that field instead of shipping a broken manifest.
 */
export function buildManifest(overrides: Partial<WebManifest> = {}): WebManifest {
  if (overrides === null || typeof overrides !== "object" || Array.isArray(overrides)) {
    throw new TypeError("manifest overrides must be an object");
  }
  const merged: Record<string, unknown> = { ...BASE_MANIFEST, ...overrides };
  validateManifest(merged);
  const manifest = merged as unknown as WebManifest;
  return { ...manifest, icons: manifest.icons.map((icon) => ({ ...icon })) };
}

export interface CachePayload {
  as_of?: string;
  features_hash?: string;
  [key: string]: unknown;
}

export interface CachePlan {
  key: string;
  version: string;
  ttlSeconds: number;
  allow: boolean;
}

export interface CachePlanOptions {
  /** HTTP method of the request the plan is for; anything but GET is denied. */
  method?: string;
  /** How long a snapshot stays fresh; injected so no clock is read here. */
  ttlSeconds?: number;
}

export const CACHE_VERSION = "janus.brief.v1";
export const DEFAULT_TTL_SECONDS = 300;

function positiveTtl(value: number | undefined, who: string): number {
  const ttl = value ?? DEFAULT_TTL_SECONDS;
  if (typeof ttl !== "number" || !Number.isFinite(ttl) || ttl <= 0) {
    throw new TypeError(`${who} ttlSeconds must be a positive finite number`);
  }
  return ttl;
}

function cacheSegment(value: string): string {
  const cleaned = value.trim().replace(/[^A-Za-z0-9._:+@-]+/g, "-");
  return cleaned.slice(0, 200) || "unknown";
}

function requirePayload(payload: CachePayload): { asOf: string; hash: string } {
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
    throw new TypeError("cachePlan payload must be an object");
  }
  const asOf = payload.as_of;
  if (typeof asOf !== "string" || asOf.trim() === "") {
    throw new TypeError('cachePlan payload is missing required field "as_of"');
  }
  const hash = payload.features_hash;
  if (typeof hash !== "string" || hash.trim() === "") {
    throw new TypeError('cachePlan payload is missing required field "features_hash"');
  }
  return { asOf: asOf.trim(), hash: hash.trim() };
}

/**
 * Plan what may be cached for one payload. The key is pinned to both the
 * payload's instant and its feature hash, so a restated or recomputed payload
 * can never read another one's bytes. Only GET may be stored, and the key is
 * derived from provenance alone: tokens and authorization headers are not part
 * of it.
 */
export function cachePlan(
  payload: CachePayload,
  options: CachePlanOptions = {},
): CachePlan {
  if (options === null || typeof options !== "object" || Array.isArray(options)) {
    throw new TypeError("cachePlan options must be an object");
  }
  const { asOf, hash } = requirePayload(payload);
  const ttlSeconds = positiveTtl(options.ttlSeconds, "cachePlan");
  const method = options.method ?? "GET";
  if (typeof method !== "string") {
    throw new TypeError("cachePlan method must be a string");
  }
  return {
    key: `${CACHE_VERSION}.${cacheSegment(hash)}.${cacheSegment(asOf)}`,
    version: CACHE_VERSION,
    ttlSeconds,
    allow: method.toUpperCase() === "GET",
  };
}

export interface ViewStateOptions {
  /** When the snapshot was stored, in epoch milliseconds; omitted means none. */
  cachedAt?: number | null;
  /** The reader's instant, in epoch milliseconds. Required: no clock is read. */
  now: number;
  ttlSeconds?: number;
}

export type ViewState =
  | { state: "fresh"; asOf: string; ageSeconds: number; ttlSeconds: number }
  | { state: "stale"; asOf: string; ageSeconds: number; ttlSeconds: number }
  | { state: "offline"; asOf: string; ageSeconds: null; ttlSeconds: number }
  | { state: "error"; asOf: string | null; message: string };

/**
 * The view state of a snapshot. `fresh` at the boundary, `stale` with the real
 * age after it, `offline` when nothing was cached, and `error` when the payload
 * has no instant or the cached instant claims to be in the future. Missing
 * input is an explicit state, never a blank panel.
 */
export function viewState(
  payload: CachePayload,
  options: ViewStateOptions,
): ViewState {
  const rawAsOf =
    payload !== null && typeof payload === "object" && !Array.isArray(payload)
      ? payload.as_of
      : undefined;
  if (typeof rawAsOf !== "string" || rawAsOf.trim() === "") {
    return {
      state: "error",
      asOf: null,
      message: 'payload is missing the required field "as_of"',
    };
  }
  const asOf = rawAsOf.trim();
  if (options === null || typeof options !== "object" || Array.isArray(options)) {
    throw new TypeError("viewState options must be an object");
  }
  const now = options.now;
  if (typeof now !== "number" || !Number.isFinite(now)) {
    throw new TypeError('viewState requires a numeric "now"');
  }
  const ttlSeconds = positiveTtl(options.ttlSeconds, "viewState");
  const cachedAt = options.cachedAt;
  if (cachedAt === undefined || cachedAt === null) {
    return { state: "offline", asOf, ageSeconds: null, ttlSeconds };
  }
  if (typeof cachedAt !== "number" || !Number.isFinite(cachedAt)) {
    throw new TypeError(
      "viewState cachedAt must be a finite number of epoch milliseconds",
    );
  }
  if (cachedAt > now) {
    return { state: "error", asOf, message: "cachedAt is in the future" };
  }
  const ageSeconds = (now - cachedAt) / 1000;
  const state: "fresh" | "stale" = ageSeconds <= ttlSeconds ? "fresh" : "stale";
  return { state, asOf, ageSeconds, ttlSeconds };
}

import {
  panelChart,
  pointEvidence,
  priceSparkline,
  reliabilityChart,
  rotationChart,
} from "./chart.js";

const $ = (selector, root = document) => root.querySelector(selector);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2), value);
    } else if (key === "value") node.value = value;
    else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

function clear(node) {
  node.replaceChildren();
  return node;
}

/* ------------------------------------------------------------------ state */

const STORE = {
  watchlist: "janus.watchlist",
  token: "janus.token",
  remember: "janus.remember",
};

function readJSON(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function writeJSON(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage may be disabled; the session still works */
  }
}

function getToken() {
  return sessionStorage.getItem(STORE.token) || localStorage.getItem(STORE.token) || "";
}

function putToken(token, remember) {
  sessionStorage.setItem(STORE.token, token);
  if (remember) localStorage.setItem(STORE.token, token);
  else localStorage.removeItem(STORE.token);
}

function dropToken() {
  sessionStorage.removeItem(STORE.token);
  localStorage.removeItem(STORE.token);
}

const state = {
  watchlist: readJSON(STORE.watchlist, []),
  entity: null,
  asOf: null,
  view: "overview",
  overview: null,
  overviewAbort: null,
  entityData: null,
  entityKey: null,
  entityFilter: "all",
  entityAbort: null,
  entities: null,
  entitiesKey: null,
  entitiesQuery: "",
  entitiesPinnedOnly: false,
  thesisId: null,
  thesisAbort: null,
  ledger: null,
  ledgerEntity: "all",
  ledgerQuery: "",
  panels: null,
  calibration: null,
  panelId: null,
  panelAbort: null,
  panelFixture: false,
  searchIndex: null,
  searchKey: null,
};

/* ------------------------------------------------------------------ format */

const dateFmt = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
});
const stampFmt = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const shortFmt = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
});

function parseDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function displayDate(value) {
  const date = parseDate(value);
  return date ? dateFmt.format(date) : "—";
}

function displayStamp(value) {
  const date = parseDate(value);
  return date ? stampFmt.format(date) : "—";
}

function displayRange(from, to) {
  const start = parseDate(from);
  const end = parseDate(to);
  if (!start || !end) return "—";
  if (start.getFullYear() === end.getFullYear()) {
    if (start.getMonth() === end.getMonth()) {
      return `${start.getDate()}–${dateFmt.format(end)}`;
    }
    return `${shortFmt.format(start)} – ${dateFmt.format(end)}`;
  }
  return `${dateFmt.format(start)} – ${dateFmt.format(end)}`;
}

function toLocalInputValue(value) {
  const date = parseDate(value) || new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

const toInputValue = toLocalInputValue;

function toApiValue(value) {
  const date = parseDate(value);
  return date ? date.toISOString() : null;
}

/* The one instant a panel read and its chart share. The masthead input always
 * has a value (it is initialised to the load time), so a panel is never drawn
 * without a selector and the request and the gate cannot drift apart. */
function selectedAsOf() {
  return toApiValue(state.asOf || $("#asof").value) || new Date().toISOString();
}

function utcStamp(value) {
  const date = parseDate(value);
  if (!date) return "";
  return `${date.toISOString().slice(0, 10)} · ${date.toISOString().slice(11, 16)} UTC`;
}

const num = (value, digits = 3) =>
  typeof value === "number" && Number.isFinite(value) ? value.toFixed(digits) : "—";

const valueText = (value) => {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const magnitude = Math.abs(value);
  if (magnitude >= 1000) return value.toFixed(0);
  if (magnitude >= 10) return value.toFixed(1);
  if (magnitude >= 1) return value.toFixed(2);
  return value.toFixed(3);
};

const pct = (value) =>
  typeof value === "number" && Number.isFinite(value) ? `${(value * 100).toFixed(0)}%` : "—";

function summarize(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value !== "object") return String(value);
  const entries = Object.entries(value).slice(0, 3);
  if (entries.length === 0) return "empty";
  return entries
    .map(([key, item]) => `${key} ${typeof item === "object" ? "…" : String(item)}`)
    .join(" · ");
}

/* ------------------------------------------------------------------ network */

class ApiError extends Error {
  constructor(message, status, payload) {
    super(message);
    this.status = status;
    this.payload = payload;
  }
}

async function api(path, options = {}) {
  const headers = { accept: "application/json" };
  const token = getToken();
  if (token) headers.authorization = `Bearer ${token}`;
  if (options.body !== undefined) headers["content-type"] = "application/json";
  const response = await fetch(path, {
    method: options.method || "GET",
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    signal: options.signal,
    cache: "no-store",
  });
  if (response.status === 401) {
    setAccessOpen(true);
    throw new ApiError("The ledger needs a bearer token.", 401);
  }
  const text = await response.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = text;
  }
  if (!response.ok) {
    const message =
      payload && typeof payload === "object" && payload.message
        ? payload.message
        : payload && typeof payload === "object" && payload.error
          ? String(payload.error)
          : `Request failed (${response.status})`;
    throw new ApiError(message, response.status, payload);
  }
  return payload;
}

/* ------------------------------------------------------------------ status */

const statusNode = $("#status");

function setStatus(text, options = {}) {
  clear(statusNode);
  statusNode.dataset.error = options.error ? "true" : "false";
  if (!text) return;
  statusNode.append(document.createTextNode(text));
  if (options.retry) {
    statusNode.append(
      document.createTextNode(" · "),
      el("button", { type: "button", text: "Retry", onclick: options.retry }),
    );
  }
}

/* ------------------------------------------------------------------ access */

const access = $("#access");
const accessToggle = $("#access-toggle");

function setAccessOpen(open) {
  access.hidden = !open;
  accessToggle.setAttribute("aria-expanded", String(open));
  if (open) setTimeout(() => $("#token").focus(), 30);
}

accessToggle.addEventListener("click", () => setAccessOpen(access.hidden));

$("#token-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const token = $("#token").value.trim();
  if (!token) return;
  putToken(token, $("#token-remember").checked);
  $("#token").value = "";
  setAccessOpen(false);
  setStatus("Token stored for this tab.");
  if (state.view === "overview") loadOverview({ force: true });
  else if (state.view === "entity") loadEntity({ force: true });
  else if (state.view === "entities") loadEntities({ force: true });
  else if (state.view === "thesis") loadThesis({ force: true });
  else if (state.view === "ledger") loadLedger({ force: true });
  else if (state.view === "panels") loadPanels({ force: true });
  else loadCalibration({ force: true });
});

$("#token-clear").addEventListener("click", () => {
  dropToken();
  setStatus("Token cleared from this browser.");
});

/* ------------------------------------------------------------------ watchlist */

const chips = $("#chips");

function saveWatchlist() {
  writeJSON(STORE.watchlist, state.watchlist);
}

function renderWatchlist() {
  clear(chips);
  for (const entity of state.watchlist) {
    const active = entity === state.entity;
    const item = el("li", { class: "chip", dataset: { active: String(active) } });
    item.append(
      el("button", {
        type: "button",
        class: "pick",
        text: entity,
        "aria-pressed": active ? "true" : "false",
        onclick: () => openEntity(entity),
      }),
      el("button", {
        type: "button",
        class: "drop",
        text: "×",
        "aria-label": `Remove ${entity}`,
        onclick: () => removeEntity(entity),
      }),
    );
    chips.append(item);
  }
}

function addEntity(raw) {
  const entity = String(raw || "").trim().toUpperCase();
  if (!entity) return;
  if (!state.watchlist.includes(entity)) {
    state.watchlist.push(entity);
    saveWatchlist();
    state.overview = null;
    state.entities = null;
    state.searchIndex = null;
  }
  renderWatchlist();
  // Pinning a ticker on the desk keeps the desk: the card is the thing that
  // just changed. Everywhere else, adding one opens its record.
  if (state.view === "overview") loadOverview({ force: true });
  else if (state.view === "entities") loadEntities({ force: true });
  else openEntity(entity);
}

function removeEntity(entity) {
  state.watchlist = state.watchlist.filter((item) => item !== entity);
  saveWatchlist();
  state.overview = null;
  state.entities = null;
  state.searchIndex = null;
  if (state.entity === entity) {
    state.entity = null;
    state.entityData = null;
    state.entityKey = null;
    syncURL();
    if (state.view === "entity") showView("entities");
  }
  renderWatchlist();
  if (state.view === "overview") loadOverview({ force: true });
  else if (state.view === "entities") loadEntities({ force: true });
}

$("#add-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = $("#entity-input");
  addEntity(input.value);
  input.value = "";
});

/* ------------------------------------------------------------------ URL */

let syncing = false;

function routeHash() {
  const raw = location.hash.startsWith("#") ? location.hash.slice(1) : "";
  const [pathPart, queryPart] = raw.split("?");
  const params = new URLSearchParams(queryPart || location.search);
  const segments = pathPart.replace(/^\/+/, "").split("/").filter(Boolean);
  const route = { view: "overview", entity: null, thesisId: null, panelId: null };
  if (segments[0] === "entity" && segments[1]) {
    route.view = "entity";
    route.entity = decodeURIComponent(segments[1]).toUpperCase();
  } else if (segments[0] === "thesis" && segments[1]) {
    route.view = "thesis";
    route.thesisId = decodeURIComponent(segments[1]);
  } else if (segments[0] === "entities") {
    route.view = "entities";
  } else if (segments[0] === "ledger") {
    route.view = "ledger";
  } else if (segments[0] === "panels") {
    route.view = "panels";
    route.panelId = segments[1] ? decodeURIComponent(segments[1]) : null;
  } else if (segments[0] === "calibration") {
    route.view = "calibration";
  } else if (segments[0] === "desk" || segments[0] === "overview") {
    route.view = "overview";
  } else {
    // Legacy query links (`?view=today&entity=ACME`) keep working.
    const legacy = params.get("view") || "";
    if (legacy === "today") route.view = "entity";
    else if (["overview", "ledger", "panels", "calibration"].includes(legacy)) {
      route.view = legacy;
    }
    if (params.get("entity")) route.entity = params.get("entity").toUpperCase();
    if (route.view === "entity" && !route.entity) route.view = "entities";
  }
  if (route.view === "entity" && !route.entity) route.view = "entities";
  route.asOf = params.get("as_of") || "";
  return route;
}

function syncURL() {
  if (syncing) return;
  const asOf = state.asOf ? `?as_of=${encodeURIComponent(state.asOf)}` : "";
  let hash = "#/desk";
  if (state.view === "entities") hash = "#/entities";
  else if (state.view === "entity" && state.entity) {
    hash = `#/entity/${encodeURIComponent(state.entity)}`;
  } else if (state.view === "thesis" && state.thesisId) {
    hash = `#/thesis/${encodeURIComponent(state.thesisId)}`;
  } else if (state.view === "ledger") hash = "#/ledger";
  else if (state.view === "panels") {
    hash = state.panelId ? `#/panels/${encodeURIComponent(state.panelId)}` : "#/panels";
  } else if (state.view === "calibration") hash = "#/calibration";
  history.replaceState(null, "", `${location.pathname}${hash}${asOf}`);
}

function readURL() {
  const route = routeHash();
  state.view = route.view;
  state.entity = route.view === "entity" ? route.entity : null;
  state.thesisId = route.view === "thesis" ? route.thesisId : null;
  state.panelId = route.panelId || state.panelId;
  state.asOf = route.asOf || null;
  $("#asof").value = toInputValue(state.asOf);
  setTabsNote();
}

function setTabsNote(text = null) {
  const note = $("#tabs-note");
  if (!note) return;
  const cut = displayStamp(selectedAsOf());
  note.textContent = text || `Read-only · cut ${cut}`;
}

window.addEventListener("hashchange", () => {
  if (syncing) return;
  readURL();
  renderWatchlist();
  showView(state.view, { fromHash: true });
});

/* ------------------------------------------------------------------ shared */

function breadcrumb(items) {
  const nav = el("nav", { class: "crumbs", "aria-label": "Breadcrumb" });
  items.forEach((item, index) => {
    if (index > 0) nav.append(el("span", { class: "crumb-sep", "aria-hidden": "true", text: "/" }));
    if (item.href) nav.append(el("a", { href: item.href, text: item.label }));
    else nav.append(el("span", { "aria-current": "page", text: item.label }));
  });
  return nav;
}

function pageHeading({ kicker, title, sub = null, actions = null, crumbs = null }) {
  const head = el("header", { class: "page-heading" });
  const copy = el("div", { class: "page-heading-copy" });
  if (crumbs) copy.append(crumbs);
  copy.append(el("p", { class: "kicker", text: kicker }), el("h1", { text: title }));
  if (sub) copy.append(el("p", { class: "page-sub", text: sub }));
  head.append(copy);
  if (actions) head.append(actions);
  return head;
}

function metric(label, value, note = null, tone = null) {
  const box = el("div", { class: "metric", dataset: tone ? { tone } : {} });
  box.append(
    el("p", { class: "kicker", text: label }),
    el("strong", { text: value }),
  );
  if (note) box.append(el("span", { text: note }));
  return box;
}

function skeleton(text, lines = 3) {
  const box = el("div", { class: "loading-block" });
  box.append(el("p", { class: "kicker", text }));
  const bars = el("div", { class: "skeleton", "aria-hidden": "true" });
  for (let index = 0; index < lines; index += 1) bars.append(el("span", {}));
  box.append(bars);
  return box;
}

function emptyCard(title, body, action = null) {
  const box = el("div", { class: "empty-card" });
  box.append(el("h3", { text: title }), el("p", { text: body }));
  if (action) box.append(action);
  return box;
}

function card(title, kicker, ...children) {
  const box = el("section", { class: "panel-card" });
  const head = el("header", { class: "panel-card-head" });
  if (kicker) head.append(el("p", { class: "kicker", text: kicker }));
  head.append(el("h2", { text: title }));
  box.append(head);
  for (const child of children.flat()) {
    if (child !== null && child !== undefined && child !== false) box.append(child);
  }
  return box;
}

/* ------------------------------------------------------------------ entity */

function openEntity(entity) {
  state.entity = String(entity || "").toUpperCase();
  state.entityData = null;
  state.entityKey = null;
  state.entityFilter = "all";
  state.view = "entity";
  renderWatchlist();
  syncURL();
  showView("entity");
}

function observationTitle(observation, entity) {
  const value = observation.value || {};
  if (value.title) return value.title;
  if (typeof value.close === "number") return `Close ${valueText(value.close)}`;
  return `${observation.kind} · ${entity}`;
}

function observationSummary(observation) {
  const value = observation.value || {};
  const entries = Object.entries(value).filter(([key]) => key !== "title");
  if (entries.length === 0) return "No fields recorded.";
  if (entries.length === 1 && entries[0][0] === "close" && typeof entries[0][1] === "number") {
    // The title already states the close; repeating it under the heading reads
    // like a second, independent value.
    return "";
  }
  return entries
    .slice(0, 4)
    .map(([key, item]) => `${key} ${typeof item === "object" ? "…" : String(item)}`)
    .join(" · ");
}

async function loadEntity({ force = false } = {}) {
  if (!state.entity) {
    showView("entities");
    return;
  }
  const key = `${state.entity}|${state.asOf || ""}`;
  if (!force && state.entityData && state.entityKey === key) {
    renderEntity();
    return;
  }
  if (state.entityAbort) state.entityAbort.abort();
  const controller = new AbortController();
  state.entityAbort = controller;

  const body = clear($("#entity-body"));
  body.append(skeleton(`Reading ${state.entity} at ${displayStamp(selectedAsOf())}…`, 4));
  setStatus(`Reading ${state.entity}…`);

  const cut = state.asOf ? `&as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
  try {
    const [snapshot, brief] = await Promise.all([
      api(`/api/snapshot?entity_id=${encodeURIComponent(state.entity)}${cut}`, { signal: controller.signal }),
      api(`/api/brief?entity_id=${encodeURIComponent(state.entity)}${cut}&limit=20`, { signal: controller.signal }),
    ]);
    state.entityData = { snapshot, brief };
    state.entityKey = key;
    renderEntity();
    setStatus(
      `${state.entity} · ${snapshot.count ?? snapshot.observations.length} observations · ` +
        `${(brief.theses || []).filter((item) => item.entity_id === state.entity).length} theses at ${displayStamp(snapshot.as_of)}`,
    );
  } catch (error) {
    if (error.name === "AbortError") return;
    clear(body).append(
      emptyCard(
        `Could not read ${state.entity}`,
        error.message,
        el("button", { type: "button", class: "button", text: "Retry", onclick: () => loadEntity({ force: true }) }),
      ),
    );
    setStatus(error.message, { error: true, retry: () => loadEntity({ force: true }) });
  }
}

function entityThesisItem(thesis, forecasts, entity) {
  const item = el("li", { class: "rail-item" });
  const related = forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
  item.append(
    el("a", { class: "rail-link", href: `#/thesis/${encodeURIComponent(thesis.id)}`, text: thesis.statement }),
    el("div", { class: "entry-meta" },
      el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
      el("span", { text: thesis.horizon }),
      el("span", { text: `${related.length} ${related.length === 1 ? "probability" : "probabilities"}` }),
    ),
  );
  if (thesis.falsifiers?.length) {
    item.append(el("p", { class: "rail-note", text: `Falsifier: ${thesis.falsifiers[0]}` }));
  }
  return item;
}

function forecastTable(forecasts) {
  if (forecasts.length === 0) {
    return el("p", { class: "page-note", text: "No probability is attached to this belief at the cut." });
  }
  const table = el("table", { class: "data-table" });
  table.append(
    el("thead", {}, el("tr", {},
      el("th", { text: "target" }),
      el("th", { text: "horizon" }),
      el("th", { class: "num", text: "prob" }),
      el("th", { text: "state" }),
      el("th", { text: "as of" }),
    )),
  );
  const tbody = el("tbody");
  for (const forecast of [...forecasts].sort((a, b) => String(b.as_of).localeCompare(String(a.as_of)))) {
    tbody.append(el("tr", {},
      el("td", { text: forecast.target }),
      el("td", { text: forecast.horizon }),
      el("td", { class: "num", text: forecast.probability === null ? "—" : forecast.probability.toFixed(2) }),
      el("td", {}, forecast.settled_at
        ? el("span", { class: "tag", dataset: { status: "closed" }, text: "settled" })
        : el("span", { class: "tag", dataset: { status: "active" }, text: "open" })),
      el("td", { text: displayDate(forecast.as_of) }),
    ));
  }
  table.append(tbody);
  return el("div", { class: "table-scroll" }, table);
}

function renderEntity() {
  const data = state.entityData;
  if (!data) return;
  const entity = state.entity;
  const snapshot = data.snapshot || {};
  const brief = data.brief || {};
  const observations = Array.isArray(snapshot.observations) ? snapshot.observations : [];
  const theses = (brief.theses || []).filter((item) => item.entity_id === entity);
  const thesisIds = new Set(theses.map((item) => item.id));
  const forecasts = (brief.forecasts || []).filter((item) => thesisIds.has(item.thesis_id));
  const body = clear($("#entity-body"));

  const pinned = state.watchlist.includes(entity);
  const actions = el("div", { class: "heading-actions" });
  actions.append(
    el("button", {
      type: "button",
      class: "button",
      text: pinned ? "Unpin" : "Pin to watchlist",
      "aria-pressed": pinned ? "true" : "false",
      onclick: () => (pinned ? removeEntity(entity) : addEntity(entity)),
    }),
    el("button", {
      type: "button",
      class: "button quiet",
      text: "Open in ledger",
      onclick: () => {
        state.ledgerEntity = entity;
        state.ledgerQuery = "";
        showView("ledger");
      },
    }),
  );

  body.append(
    pageHeading({
      kicker: "Entity record",
      title: entity,
      sub: "Observations, beliefs and probabilities that were visible at one instant. Counts are the rows stored at this cut, not a live feed.",
      actions,
      crumbs: breadcrumb([
        { label: "The desk", href: "#/desk" },
        { label: "Entities", href: "#/entities" },
        { label: entity },
      ]),
    }),
  );

  const priceRows = observations
    .filter((row) => row.value && typeof row.value.close === "number")
    .sort((a, b) => String(a.published_at).localeCompare(String(b.published_at)));
  const first = priceRows[0];
  const last = priceRows[priceRows.length - 1];
  const change = first && last && first.value.close !== 0
    ? (last.value.close - first.value.close) / Math.abs(first.value.close)
    : null;
  const settled = forecasts.filter((forecast) => forecast.settled_at).length;
  const sources = [...new Set(observations.map((row) => row.source).filter(Boolean))].sort();
  const kinds = [...new Set(observations.map((row) => row.kind).filter(Boolean))].sort();
  const openTheses = theses.filter((thesis) => ["active", "strengthened", "weakened"].includes(thesis.status));

  const metrics = el("div", { class: "metric-row" });
  metrics.append(
    metric(
      "last close",
      last ? valueText(last.value.close) : "—",
      change === null
        ? "no two price rows at this cut"
        : `${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)}% over ${priceRows.length} stored rows`,
      change === null ? null : change >= 0 ? "teal" : "amber",
    ),
    metric("observations", String(snapshot.total_at_as_of ?? observations.length), snapshot.truncated ? "truncated at the read ceiling" : "stored rows visible here"),
    metric("beliefs", String(theses.length), `${openTheses.length} still open`),
    metric("probabilities", String(forecasts.length), `${settled} settled`),
    metric("window", first && last ? displayRange(first.published_at, last.published_at) : "—", "publication window"),
  );
  body.append(metrics);

  const grid = el("div", { class: "entity-grid" });
  const main = el("div", { class: "entity-main" });

  if (priceRows.length >= 2) {
    const spark = priceSparkline(priceRows.map((row) => ({ at: row.published_at, value: row.value.close })));
    const priceCard = card("Observed price path", "Stored, not quoted");
    if (spark.state === "ok") {
      const canvas = el("div", { class: "chart-canvas spark-canvas" });
      canvas.innerHTML = spark.svg;
      priceCard.append(
        canvas,
        el("p", { class: "chart-caption" },
          el("span", { text: `${spark.points} stored observations` }),
          el("span", { text: `${displayDate(spark.from)} → ${displayDate(spark.to)}` }),
          el("span", { text: `sources ${sources.join(", ") || "—"}` }),
        ),
      );
    } else {
      priceCard.append(el("p", { class: "empty", text: spark.message }));
    }
    main.append(priceCard);
  }

  const filters = el("div", { class: "segmented", role: "group", "aria-label": "Timeline filter" });
  for (const [key, label, count] of [
    ["all", "All", observations.length + theses.length],
    ["observation", "Observations", observations.length],
    ["belief", "Beliefs", theses.length],
  ]) {
    filters.append(
      el("button", {
        type: "button",
        text: `${label} ${count}`,
        "aria-pressed": state.entityFilter === key ? "true" : "false",
        onclick: () => {
          state.entityFilter = key;
          renderEntity();
        },
      }),
    );
  }

  const timeline = card("Timeline", "One record, newest first", filters);
  const items = [];
  if (state.entityFilter !== "belief") {
    for (const observation of observations) {
      items.push({ at: observation.published_at, kind: "observation", observation });
    }
  }
  if (state.entityFilter !== "observation") {
    for (const thesis of theses) {
      items.push({ at: thesis.created_at, kind: "belief", thesis });
    }
  }
  items.sort((left, right) => String(right.at).localeCompare(String(left.at)));

  if (items.length === 0) {
    timeline.append(
      el("p", { class: "page-note", text: "Nothing in this slice at the cut. The page stays empty rather than inferring an event." }),
    );
  } else {
    const list = el("ol", { class: "timeline" });
    for (const item of items) {
      const node = el("li", { class: "timeline-item", dataset: { kind: item.kind } });
      node.append(el("span", { class: "timeline-mark", "aria-hidden": "true" }));
      const box = el("div", { class: "timeline-body" });
      if (item.kind === "observation") {
        const observation = item.observation;
        const summaryText = observationSummary(observation);
        box.append(
          el("div", { class: "timeline-meta" },
            el("time", { datetime: observation.published_at, text: displayStamp(observation.published_at) }),
            el("span", { class: "kind", text: observation.kind }),
            el("span", { text: `source ${observation.source || "—"}` }),
            el("span", { text: `confidence ${pct(observation.confidence)}` }),
          ),
          el("h3", { text: observationTitle(observation, entity) }),
        );
        if (summaryText) box.append(el("p", { text: summaryText }));
        if (observation.raw_uri) {
          box.append(el("p", { class: "source-line" }, el("code", { text: observation.raw_uri })));
        }
      } else {
        const thesis = item.thesis;
        const related = forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
        box.append(
          el("div", { class: "timeline-meta" },
            el("time", { datetime: thesis.created_at, text: displayStamp(thesis.created_at) }),
            el("span", { class: "kind", text: "belief" }),
            el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
            el("span", { text: `horizon ${thesis.horizon}` }),
          ),
          el("h3", {}, el("a", { href: `#/thesis/${encodeURIComponent(thesis.id)}`, text: thesis.statement })),
        );
        if (thesis.falsifiers?.length) {
          box.append(el("p", { class: "falsifier" },
            el("span", { text: "what would change my mind" }),
            thesis.falsifiers[0],
          ));
        }
        if (related.length) {
          const probs = el("div", { class: "prob-row" });
          for (const forecast of related) {
            probs.append(
              el("span", { class: "prob" },
                el("span", { text: forecast.probability === null ? "—" : forecast.probability.toFixed(2) }),
                el("small", { text: ` ${forecast.target} · ${forecast.horizon}` }),
              ),
            );
          }
          box.append(probs);
        }
      }
      node.append(box);
      list.append(node);
    }
    timeline.append(list);
  }
  main.append(timeline);
  grid.append(main);

  const rail = el("aside", { class: "entity-rail" });
  const beliefCard = card("Beliefs", "Recorded at this cut");
  if (theses.length === 0) {
    beliefCard.append(
      el("p", { class: "page-note", text: "No belief was recorded for this entity at the cut. Observations alone are not a thesis." }),
      el("a", { class: "text-link", href: "#/ledger", text: "Read the ledger →" }),
    );
  } else {
    const list = el("ol", { class: "rail-list" });
    for (const thesis of [...theses].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))) {
      list.append(entityThesisItem(thesis, forecasts, entity));
    }
    beliefCard.append(list);
  }
  rail.append(beliefCard);

  const forecastCard = card("Forecast book", "Recorded probabilities");
  forecastCard.append(forecastTable(forecasts));
  rail.append(forecastCard);

  const provenance = card("Coverage", "What this page read");
  provenance.append(
    el("dl", { class: "provenance" },
      el("div", {}, el("dt", { text: "cut" }), el("dd", { text: displayStamp(snapshot.as_of) })),
      el("div", {}, el("dt", { text: "kinds" }), el("dd", { text: kinds.join(", ") || "—" })),
      el("div", {}, el("dt", { text: "sources" }), el("dd", { text: sources.join(", ") || "—" })),
      el("div", {}, el("dt", { text: "snapshot" }),
        el("dd", {}, el("code", { title: snapshot.snapshot_hash || "", text: (snapshot.snapshot_hash || "—").slice(0, 16) }))),
      el("div", {}, el("dt", { text: "rows" }),
        el("dd", { text: `${snapshot.count ?? observations.length} of ${snapshot.total_at_as_of ?? observations.length}${snapshot.truncated ? " · truncated" : ""}` })),
    ),
    el("p", { class: "page-note", text: "No quote provider is queried on this page. Every value above is a stored row read at the masthead instant." }),
  );
  rail.append(provenance);
  grid.append(rail);
  body.append(grid);
}

/* ------------------------------------------------------------------ entities */

async function loadEntities({ force = false } = {}) {
  const key = state.asOf || "";
  if (!force && state.entities && state.entitiesKey === key) {
    renderEntities();
    return;
  }
  const body = clear($("#entities-body"));
  body.append(skeleton(`Reading coverage at ${displayStamp(selectedAsOf())}…`, 4));
  setStatus("Reading entity coverage…");
  try {
    const payload = await api(`/api/entities?${asOfParam(state.asOf ? toApiValue(state.asOf) : null)}`);
    state.entities = payload;
    state.entitiesKey = key;
    renderEntities();
    const rows = payload.entities || [];
    setStatus(`${rows.length} entities with a record at ${displayStamp(payload.as_of)}`);
  } catch (error) {
    clear(body).append(
      emptyCard(
        "Could not read coverage",
        error.message,
        el("button", { type: "button", class: "button", text: "Retry", onclick: () => loadEntities({ force: true }) }),
      ),
    );
    setStatus(error.message, { error: true, retry: () => loadEntities({ force: true }) });
  }
}

function renderEntities() {
  const payload = state.entities;
  if (!payload) return;
  const rows = payload.entities || [];
  const body = clear($("#entities-body"));

  const totalObservations = rows.reduce((sum, row) => sum + (row.observations || 0), 0);
  const totalTheses = rows.reduce((sum, row) => sum + (row.theses || 0), 0);
  const totalForecasts = rows.reduce((sum, row) => sum + (row.forecasts || 0), 0);
  const pinnedOnly = state.entitiesPinnedOnly;
  const query = state.entitiesQuery.trim().toLowerCase();
  const filtered = rows.filter((row) => {
    if (pinnedOnly && !state.watchlist.includes(row.entity_id)) return false;
    if (query && !row.entity_id.toLowerCase().includes(query)) return false;
    return true;
  });

  const aside = el("dl", { class: "heading-stats" },
    el("div", {}, el("dt", { text: "entities" }), el("dd", { text: String(rows.length) })),
    el("div", {}, el("dt", { text: "observations" }), el("dd", { text: String(totalObservations) })),
    el("div", {}, el("dt", { text: "beliefs" }), el("dd", { text: String(totalTheses) })),
    el("div", {}, el("dt", { text: "probabilities" }), el("dd", { text: String(totalForecasts) })),
  );
  body.append(
    pageHeading({
      kicker: "Coverage at this cut",
      title: "Entities",
      sub: "Every entity with a stored observation, a recorded belief, or both. Pin the ones you return to; the watchlist stays in this browser.",
      actions: aside,
    }),
  );

  const bar = el("div", { class: "filter-bar" });
  const search = el("input", {
    type: "search",
    placeholder: "entity id",
    "aria-label": "Filter entity id",
    autocomplete: "off",
    spellcheck: "false",
    value: state.entitiesQuery,
    oninput: (event) => {
      state.entitiesQuery = event.target.value;
      renderEntities();
      const next = $("#entities-body input[type=search]");
      if (next) {
        next.focus();
        next.setSelectionRange(next.value.length, next.value.length);
      }
    },
  });
  bar.append(
    el("label", { class: "filter grow" }, "Filter", search),
    el("button", {
      type: "button",
      class: "filter-button",
      text: `Pinned ${state.watchlist.length}`,
      "aria-pressed": pinnedOnly ? "true" : "false",
      onclick: () => {
        state.entitiesPinnedOnly = !state.entitiesPinnedOnly;
        renderEntities();
      },
    }),
    el("span", { class: "filter-count", text: `${filtered.length} of ${rows.length}` }),
  );
  body.append(bar);

  if (rows.length === 0) {
    body.append(
      emptyCard(
        "No records at this cut",
        "No observation or thesis is visible at the masthead instant. Move the cut forward, or ingest a row.",
        el("button", { type: "button", class: "button", text: "Reset to now", onclick: () => setAsOfNow() }),
      ),
    );
    return;
  }
  if (filtered.length === 0) {
    body.append(el("p", { class: "empty", text: "No entity matches this filter. The list is not padded with placeholder rows." }));
    return;
  }

  const table = el("table", { class: "data-table entity-table" });
  table.append(
    el("thead", {}, el("tr", {},
      el("th", { text: "entity" }),
      el("th", { class: "num", text: "obs" }),
      el("th", { class: "num", text: "beliefs" }),
      el("th", { class: "num", text: "probs" }),
      el("th", { class: "num", text: "settled" }),
      el("th", { text: "last entry" }),
      el("th", { text: "" }),
    )),
  );
  const tbody = el("tbody");
  for (const row of filtered) {
    const pinned = state.watchlist.includes(row.entity_id);
    tbody.append(
      el("tr", {},
        el("td", {}, el("a", { class: "entity-link", href: `#/entity/${encodeURIComponent(row.entity_id)}`, text: row.entity_id })),
        el("td", { class: "num", text: String(row.observations) }),
        el("td", { class: "num", text: String(row.theses) }),
        el("td", { class: "num", text: String(row.forecasts) }),
        el("td", { class: "num", text: String(row.settled) }),
        el("td", {},
          row.last_published_at
            ? el("span", {},
                el("span", { class: "kind", text: row.last_kind || "row" }),
                document.createTextNode(` · ${displayDate(row.last_published_at)}`),
                row.last_source ? document.createTextNode(` · ${row.last_source}`) : null,
              )
            : el("span", { class: "muted", text: "beliefs only" }),
        ),
        el("td", { class: "row-actions" },
          el("button", {
            type: "button",
            class: "pin-button",
            text: pinned ? "Unpin" : "Pin",
            "aria-label": `${pinned ? "Unpin" : "Pin"} ${row.entity_id}`,
            onclick: () => (pinned ? removeEntity(row.entity_id) : addEntity(row.entity_id)),
          }),
        ),
      ),
    );
  }
  table.append(tbody);
  body.append(el("div", { class: "table-scroll" }, table));
}

/* ------------------------------------------------------------------ thesis */

async function loadThesis({ force = false } = {}) {
  if (!state.thesisId) {
    showView("ledger");
    return;
  }
  const body = clear($("#thesis-body"));
  body.append(skeleton("Reading the belief…", 4));
  if (state.thesisAbort) state.thesisAbort.abort();
  const controller = new AbortController();
  state.thesisAbort = controller;
  try {
    const cut = state.asOf ? `?as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
    const [theses, forecasts] = await Promise.all([
      api(`/api/theses${cut}`, { signal: controller.signal }),
      api(`/api/forecasts${cut}`, { signal: controller.signal }),
    ]);
    state.ledger = { theses, forecasts };
    renderThesis(theses, forecasts);
  } catch (error) {
    if (error.name === "AbortError") return;
    clear(body).append(
      emptyCard(
        "Could not read this belief",
        error.message,
        el("button", { type: "button", class: "button", text: "Retry", onclick: () => loadThesis({ force: true }) }),
      ),
    );
    setStatus(error.message, { error: true, retry: () => loadThesis({ force: true }) });
  }
}

function thesisSection(title, items, emptyText) {
  const section = el("section", { class: "thesis-section" });
  section.append(el("h2", { text: title }));
  if (!items || items.length === 0) {
    section.append(el("p", { class: "page-note", text: emptyText }));
  } else {
    section.append(el("ul", {}, ...items.map((item) => el("li", { text: item }))));
  }
  return section;
}

function renderThesis(theses, forecasts) {
  const body = clear($("#thesis-body"));
  const thesis = theses.find((item) => item.id === state.thesisId);
  if (!thesis) {
    setStatus("This belief is not visible at the masthead cut.");
    body.append(
      pageHeading({
        kicker: "Belief record",
        title: "Not visible at this cut",
        crumbs: breadcrumb([{ label: "The desk", href: "#/desk" }, { label: "Ledger", href: "#/ledger" }, { label: "Belief" }]),
      }),
      emptyCard(
        "This belief is outside the cut",
        "A thesis written after the masthead instant is not shown, even when it exists in the store today. Move the cut forward or read the ledger at now.",
        el("button", { type: "button", class: "button", text: "Reset to now", onclick: () => setAsOfNow() }),
      ),
    );
    return;
  }
  const related = forecasts.filter((item) => item.thesis_id === thesis.id);
  const settled = related.filter((item) => item.settled_at).length;
  setStatus(
    `${thesis.entity_id} · ${thesis.status} · ${related.length} recorded ${related.length === 1 ? "probability" : "probabilities"} at ${displayStamp(thesis.as_of)}`,
  );
  const sorted = [...theses].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
  const index = sorted.findIndex((item) => item.id === thesis.id);
  const newer = index > 0 ? sorted[index - 1] : null;
  const older = index >= 0 && index < sorted.length - 1 ? sorted[index + 1] : null;

  const actions = el("div", { class: "heading-actions" });
  actions.append(
    el("a", { class: "button quiet", href: `#/entity/${encodeURIComponent(thesis.entity_id)}`, text: `Open ${thesis.entity_id} →` }),
    el("button", {
      type: "button",
      class: "button quiet",
      text: "Back to ledger",
      onclick: () => {
        state.ledgerEntity = thesis.entity_id;
        showView("ledger");
      },
    }),
  );

  body.append(
    pageHeading({
      kicker: "Belief record",
      title: thesis.statement,
      sub: `Written ${displayDate(thesis.created_at)} · horizon ${thesis.horizon} · ${related.length} recorded ${related.length === 1 ? "probability" : "probabilities"}`,
      actions,
      crumbs: breadcrumb([
        { label: "The desk", href: "#/desk" },
        { label: "Ledger", href: "#/ledger" },
        { label: thesis.entity_id },
      ]),
    }),
  );

  const meta = el("div", { class: "thesis-meta" });
  meta.append(
    el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
    el("span", {}, el("span", { class: "kicker", text: "entity " }), el("a", { href: `#/entity/${encodeURIComponent(thesis.entity_id)}`, text: thesis.entity_id })),
    el("span", { class: "kicker", text: `id ${thesis.id.slice(0, 12)}` }),
    el("span", { class: "kicker", text: `as of ${displayStamp(thesis.as_of)}` }),
  );
  body.append(meta);

  const grid = el("div", { class: "thesis-grid" });
  const main = el("div", { class: "thesis-main" });
  main.append(
    thesisSection("Assumptions", thesis.assumptions, "None recorded. A belief without stated assumptions is weaker, not cleaner."),
    thesisSection("Catalysts", thesis.catalysts, "None recorded."),
    thesisSection("Risks", thesis.risks, "None recorded."),
    thesisSection("Falsifiers", thesis.falsifiers, "None recorded. Without a falsifier this cannot be marked wrong."),
  );
  grid.append(main);

  const rail = el("aside", { class: "thesis-rail" });
  const record = card("Recorded probabilities", `${settled} settled`);
  record.append(forecastTable(related));
  rail.append(record);

  const provenance = card("Provenance", "Immutable record");
  provenance.append(
    el("dl", { class: "provenance" },
      el("div", {}, el("dt", { text: "thesis" }), el("dd", {}, el("code", { text: thesis.id }))),
      el("div", {}, el("dt", { text: "created" }), el("dd", { text: displayStamp(thesis.created_at) })),
      el("div", {}, el("dt", { text: "as of" }), el("dd", { text: displayStamp(thesis.as_of) })),
      el("div", {}, el("dt", { text: "persona" }), el("dd", { text: thesis.persona_id || "—" })),
    ),
  );
  rail.append(provenance);

  const nav = el("nav", { class: "thesis-nav", "aria-label": "Belief navigation" });
  nav.append(
    older
      ? el("a", { class: "text-link", href: `#/thesis/${encodeURIComponent(older.id)}`, text: "← Older belief" })
      : el("span", { class: "muted", text: "No older belief" }),
    newer
      ? el("a", { class: "text-link", href: `#/thesis/${encodeURIComponent(newer.id)}`, text: "Newer belief →" })
      : el("span", { class: "muted", text: "No newer belief" }),
  );
  rail.append(nav);
  grid.append(rail);
  body.append(grid);
}

/* ------------------------------------------------------------------ ledger */

async function loadLedger({ force = false } = {}) {
  if (state.ledger && !force) {
    renderLedger();
    return;
  }
  const body = clear($("#ledger-body"));
  body.append(skeleton(`Reading the ledger at ${displayStamp(selectedAsOf())}…`, 4));
  setStatus("Reading the ledger…");
  try {
    const cut = state.asOf ? `?as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
    const [theses, forecasts] = await Promise.all([
      api(`/api/theses${cut}`),
      api(`/api/forecasts${cut}`),
    ]);
    state.ledger = { theses, forecasts };
    renderLedger();
    setStatus(`${theses.length} theses · ${forecasts.length} recorded probabilities`);
  } catch (error) {
    clear(body).append(
      emptyCard(
        "Could not read the ledger",
        error.message,
        el("button", { type: "button", class: "button", text: "Retry", onclick: () => loadLedger({ force: true }) }),
      ),
    );
    setStatus(error.message, { error: true, retry: () => loadLedger({ force: true }) });
  }
}

function ledgerEntities(theses) {
  return [...new Set(theses.map((thesis) => thesis.entity_id).filter(Boolean))].sort();
}

function renderLedger() {
  const body = clear($("#ledger-body"));
  if (!state.ledger) return;
  const status = $("#ledger-filter").value;
  const select = $("#ledger-entity");
  const entities = ledgerEntities(state.ledger.theses);
  const current = state.ledgerEntity && entities.includes(state.ledgerEntity)
    ? state.ledgerEntity
    : "all";
  const options = ["all", ...entities];
  if (select.dataset.options !== options.join("\u0000")) {
    select.replaceChildren(
      ...options.map((entity) =>
        el("option", { value: entity, text: entity === "all" ? "all entities" : entity }),
      ),
    );
    select.dataset.options = options.join("\u0000");
  }
  select.value = current;
  state.ledgerEntity = current;
  const query = state.ledgerQuery.trim().toLowerCase();
  const filtered = [...state.ledger.theses]
    .filter((thesis) => status === "all" || thesis.status === status)
    .filter((thesis) => current === "all" || thesis.entity_id === current)
    .filter((thesis) => {
      if (!query) return true;
      const haystack = [
        thesis.statement,
        thesis.entity_id,
        thesis.id,
        ...(thesis.assumptions || []),
        ...(thesis.catalysts || []),
        ...(thesis.risks || []),
        ...(thesis.falsifiers || []),
      ].join(" ").toLowerCase();
      return haystack.includes(query);
    })
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));

  const count = $("#ledger-count");
  if (count) count.textContent = `${filtered.length} of ${state.ledger.theses.length}`;

  if (state.ledger.theses.length === 0) {
    body.append(
      emptyCard(
        "No belief is visible at this cut",
        "The ledger records beliefs; it does not invent one to fill the page. Move the cut forward, or record a belief and return.",
        el("button", { type: "button", class: "button", text: "Reset to now", onclick: () => setAsOfNow() }),
      ),
    );
    return;
  }
  if (filtered.length === 0) {
    body.append(
      emptyCard(
        "No belief matches",
        "The ledger does not summarize positions it was never given. Clear a filter or record a belief at this cut.",
        el("button", {
          type: "button",
          class: "button",
          text: "Clear filters",
          onclick: () => {
            state.ledgerQuery = "";
            state.ledgerEntity = "all";
            $("#ledger-search").value = "";
            $("#ledger-filter").value = "all";
            renderLedger();
          },
        }),
      ),
    );
    return;
  }

  const list = el("div", { class: "ledger-list" });
  for (const thesis of filtered) {
    const forecasts = state.ledger.forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
    const settled = forecasts.filter((forecast) => forecast.settled_at).length;
    const row = el("details", { class: "row" });
    const summary = el("summary", {});
    summary.append(
      el("span", { class: "row-time", text: displayDate(thesis.created_at) }),
      el("span", { class: "row-title", text: thesis.statement }),
      el("span", { class: "row-entity", text: thesis.entity_id || "—" }),
      el("span", { class: "row-counts", text: `${forecasts.length}p · ${settled}s` }),
      el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
    );
    row.append(summary);
    const detail = el("div", { class: "row-detail" });
    const group = (title, items, wide = false) => {
      if (!items || items.length === 0) return;
      const box = el("div", { class: wide ? "wide" : "" });
      box.append(el("h4", { text: title }), el("ul", {}, ...items.map((item) => el("li", { text: item }))));
      detail.append(box);
    };
    group("assumptions", thesis.assumptions);
    group("catalysts", thesis.catalysts);
    group("risks", thesis.risks);
    group("falsifiers", thesis.falsifiers, true);
    if (!thesis.assumptions?.length && !thesis.catalysts?.length && !thesis.risks?.length && !thesis.falsifiers?.length) {
      detail.append(el("p", { class: "page-note wide", text: "No assumptions, catalysts, risks, or falsifiers were recorded with this thesis." }));
    }
    const forecastBox = el("div", { class: "wide" });
    forecastBox.append(el("h4", { text: "recorded probabilities" }));
    forecastBox.append(forecastTable(forecasts));
    const open = el("a", {
      class: "text-link",
      href: `#/thesis/${encodeURIComponent(thesis.id)}`,
      text: "Open as a page →",
    });
    forecastBox.append(open);
    detail.append(forecastBox);
    row.append(detail);
    list.append(row);
  }
  body.append(list);
}

/* ------------------------------------------------------------------ panels */

async function loadPanels({ force = false } = {}) {
  if (state.panels && !force) {
    renderPanelIndex();
    if (state.panelId) openPanel(state.panelId, { cache: true });
    return;
  }
  setStatus("Reading the panel index…");
  try {
    state.panels = await api("/api/panels");
    renderPanelIndex();
    if (state.panelId) openPanel(state.panelId);
    else if (state.panels[0]?.id) openPanel(state.panels[0].id);
    setStatus(`${state.panels.length} panels`);
  } catch (error) {
    setStatus(error.message, { error: true, retry: () => loadPanels({ force: true }) });
  }
}

function renderPanelIndex() {
  const box = $("#panel-index");
  clear(box);
  for (const panel of state.panels || []) {
    box.append(
      el("button", {
        type: "button",
        text: panel.id,
        "aria-pressed": state.panelId === panel.id ? "true" : "false",
        onclick: () => openPanel(panel.id),
      }),
    );
  }
}

async function openPanel(id, { cache = false } = {}) {
  if (state.panelAbort) state.panelAbort.abort();
  const controller = new AbortController();
  state.panelAbort = controller;
  state.panelId = id;
  state.panelFixture = cache ? state.panelFixture : false;
  renderPanelIndex();
  syncURL();
  const entry = (state.panels || []).find((panel) => panel.id === id);
  const asOf = selectedAsOf();
  const body = clear($("#panel-body"));
  body.append(el("p", { class: "page-note", text: entry ? entry.hint : "" }));
  body.append(
    el("p", { class: "chart-loading", text: `Reading ${id} at ${displayStamp(asOf)}…` }),
  );

  const params = new URLSearchParams();
  if (id === "stock" && state.entity) params.set("entity_id", state.entity);
  if (state.panelFixture) params.set("fixture", "1");
  params.set("as_of", asOf);
  setStatus(`Reading the ${id} panel at ${displayStamp(asOf)}…`);
  try {
    const payload = await api(`/api/panels/${id}?${params.toString()}`, {
      signal: controller.signal,
    });
    renderPanel(id, payload, asOf);
    setStatus(
      payload.status === "not_materialized"
        ? `The ${id} panel is not materialized at ${displayStamp(asOf)}.`
        : `${id} panel at ${displayStamp(payload.as_of)}`,
    );
  } catch (error) {
    if (error.name === "AbortError") return;
    setStatus(error.message, { error: true, retry: () => openPanel(id) });
    const note = el("p", { class: "empty" });
    if (id === "stock" && error.status === 400) {
      note.append(
        document.createTextNode(`The stock panel needs an entity. ${state.entity ? `Using ${state.entity} produced no materialized features.` : "Add one to the watchlist first."}`),
      );
    } else {
      note.textContent = error.message;
    }
    body.append(note);
  }
}

function renderPanel(id, payload, asOf) {
  const body = clear($("#panel-body"));
  const sheet = el("section", { class: "panel-sheet" });
  sheet.append(el("h3", { text: id }));
  if (payload.status === "not_materialized") {
    sheet.append(
      el("p", { class: "kicker", text: "not materialized" }),
      el("p", { class: "hint", text: payload.hint || "No stored features at this point in time." }),
    );
    if (payload.entity_id) {
      sheet.append(el("p", { class: "page-note", text: `entity ${payload.entity_id}` }));
    }
  } else {
    const meta = el("div", { class: "entry-meta" },
      el("span", { text: "as of " }, el("strong", { text: displayStamp(payload.as_of) })),
      el("span", { text: "features " }, el("strong", { text: String(payload.features_hash || "—") })),
    );
    sheet.append(meta);
    // A sector panel is a cross-section, not a time series: eleven names in
    // one bar lane collide into an unreadable label row. The rotation map and
    // its table carry the same values, so the lane is skipped when the map
    // drew successfully.
    let rotationDrawn = false;
    if (id === "sector" && Array.isArray(payload.sectors)) {
      const rotation = rotationChart(payload.sectors);
      if (rotation.state === "ok") {
        rotationDrawn = true;
        const figure = el("figure", { class: "chart-card" });
        const canvas = el("div", { class: "chart-canvas" });
        canvas.innerHTML = rotation.svg;
        const legend = el("div", { class: "quad-legend" });
        for (const [name, count] of Object.entries(rotation.quadrants)) {
          legend.append(
            el("span", { class: "quad-chip", dataset: { quad: name } },
              el("b", { text: String(count) }),
              document.createTextNode(` ${name}`),
            ),
          );
        }
        figure.append(
          canvas,
          el("figcaption", { class: "chart-caption" },
            el("span", { text: `rotation · ${rotation.points} sectors` }),
            el("span", { text: "ratio ≥ 100 and momentum ≥ 100 leads" }),
          ),
          legend,
          rotationLegend(rotation),
        );
        sheet.append(figure);
      } else {
        sheet.append(el("p", { class: "empty", text: rotation.message }));
      }
    }
    if (!rotationDrawn) {
      const view = panelChart(id, payload, asOf || selectedAsOf());
      if (view.state === "ok") {
        sheet.append(renderChartCard(id, view, payload));
      } else {
        sheet.append(el("p", { class: "empty", text: view.message }));
      }
    }
    const kv = el("dl", { class: "kv" });
    for (const [key, value] of Object.entries(payload)) {
      if (["as_of", "features_hash", "status", "panel", "hint"].includes(key)) continue;
      if (value !== null && typeof value === "object" && !Array.isArray(value)) continue;
      if (Array.isArray(value) && value.length > 4) continue;
      kv.append(
        el("div", {},
          el("dt", { text: key.replaceAll("_", " ") }),
          el("dd", { text: Array.isArray(value) ? value.map(summarize).join(" · ") : summarize(value) }),
        ),
      );
    }
    sheet.append(kv);
    sheet.append(
      el("details", {},
        el("summary", { class: "quiet", text: "Raw payload" }),
        el("pre", { class: "raw", text: JSON.stringify(payload, null, 2) }),
      ),
    );
  }

  const actions = el("div", { class: "panel-actions" });
  if (payload.status === "not_materialized") {
    actions.append(
      el("button", {
        type: "button",
        text: state.panelFixture ? "Hide sample payload" : "Show sample payload",
        onclick: () => {
          state.panelFixture = !state.panelFixture;
          openPanel(id, { cache: true });
        },
      }),
    );
  }
  if (id === "stock") {
    const input = el("input", { type: "text", value: state.entity || "", "aria-label": "Entity for the stock panel", placeholder: "entity id" });
    actions.append(
      el("label", {}, document.createTextNode("entity"), input),
      el("button", {
        type: "button",
        text: "Read panel",
        onclick: () => {
          const entity = input.value.trim().toUpperCase();
          if (!entity) return;
          if (!state.watchlist.includes(entity)) {
            state.watchlist.push(entity);
            saveWatchlist();
            renderWatchlist();
          }
          state.entity = entity;
          syncURL();
          openPanel("stock");
        },
      }),
    );
  }
  if (state.panelFixture && payload.status !== "not_materialized") {
    sheet.append(el("p", { class: "page-note", text: "Sample contract payload. It is not stored data and is never presented as such." }));
  }
  sheet.append(actions);
  body.append(sheet);
}

/* A chart is a figure with three parts: the drawing, the instant it belongs
 * to, and the exact values as buttons. The buttons are the keyboard path to
 * the same evidence a click on a bar reaches. */
function renderChartCard(id, view, payload) {
  const figure = el("figure", { class: "chart-card" });
  const canvas = el("div", { class: "chart-canvas" });
  canvas.innerHTML = view.svg;
  figure.append(canvas);

  const caption = el("figcaption", { class: "chart-caption" });
  caption.append(
    el("span", {}, "as of ", el("b", { text: displayStamp(view.payloadAsOf) })),
    el("span", {}, "features ", el("code", { text: String(payload.features_hash || "—") })),
  );
  if (!view.provenance.sources.length) {
    caption.append(el("span", { text: "no per-point evidence attached" }));
  }
  if (view.dropped > 0) {
    caption.append(
      el("span", {
        class: "flag",
        text: `${view.dropped} future ${view.dropped === 1 ? "row" : "rows"} hidden`,
      }),
    );
  }
  if (!view.sameInstant) {
    caption.append(
      el("span", {
        text: `read at ${displayStamp(view.selector)} · latest visible materialization`,
      }),
    );
  }
  figure.append(caption);

  const points = view.series.flatMap((series) => series.points);
  if (points.length === 0) return figure;

  const list = el("ul", { class: "chart-points", "aria-label": `${id} chart values` });
  const evidence = el("div", { class: "point-evidence", "aria-live": "polite" });
  const buttons = new Map();

  const select = (key) => {
    figure.dataset.selected = key;
    for (const [buttonKey, button] of buttons) {
      button.setAttribute("aria-pressed", buttonKey === key ? "true" : "false");
    }
    for (const bar of canvas.querySelectorAll(".bar")) {
      bar.classList.toggle("is-selected", bar.dataset.point === key);
    }
    renderPointEvidence(evidence, payload, key);
  };

  for (const point of points) {
    const button = el(
      "button",
      { type: "button", "aria-pressed": "false", onclick: () => select(point.key) },
      el("span", { text: point.label }),
      el("span", { class: "v", text: valueText(point.value) }),
    );
    buttons.set(point.key, button);
    list.append(el("li", {}, button));
  }
  figure.append(list, evidence);

  canvas.addEventListener("click", (event) => {
    const target = event.target.closest?.("[data-point]");
    if (target) select(target.dataset.point);
  });

  return figure;
}

function renderPointEvidence(node, payload, pointKey) {
  clear(node);
  const view = pointEvidence(payload, pointKey);
  node.append(el("p", { class: "kicker", text: `evidence · ${pointKey}` }));
  if (view.state === "ok") {
    const list = el("ul");
    for (const item of view.evidence) {
      list.append(
        el(
          "li",
          {},
          el("code", { text: item.source_id }),
          document.createTextNode(
            ` · ${item.kind} · published ${displayStamp(item.published_at)}`,
          ),
        ),
      );
    }
    node.append(list);
  } else {
    node.append(el("p", { class: "page-note", text: view.message }));
  }
}

/* ------------------------------------------------------------------ overview */

/* The desk is the landing read: one instant, the market state, the sector
 * rotation, the ledger that was visible then, and the track record. A panel
 * that is not materialized falls back to its contract fixture, but the
 * fallback is never silent: the banner below survives every render. */

const OVERVIEW_WATCH_LIMIT = 6;

function asOfParam(asOf) {
  return asOf ? `as_of=${encodeURIComponent(asOf)}` : "";
}

async function readPanelAt(id, asOf, signal) {
  const live = await api(`/api/panels/${id}?${asOfParam(asOf)}`, { signal });
  if (live && live.status !== "not_materialized") {
    return { payload: live, sample: false };
  }
  const sample = await api(`/api/panels/${id}?fixture=1&${asOfParam(asOf)}`, { signal });
  return { payload: sample, sample: true };
}

async function loadOverview({ force = false } = {}) {
  if (state.overview && !force) {
    renderOverview();
    return;
  }
  if (state.overviewAbort) state.overviewAbort.abort();
  const controller = new AbortController();
  state.overviewAbort = controller;
  const asOf = selectedAsOf();

  const body = clear($("#overview-body"));
  body.append(
    el("p", { class: "chart-loading", text: `Reading the desk at ${displayStamp(asOf)}…` }),
  );
  setStatus(`Reading the desk at ${displayStamp(asOf)}…`);

  try {
    const [market, sector, calibration, theses, forecasts, entities] = await Promise.all([
      readPanelAt("market", asOf, controller.signal),
      readPanelAt("sector", asOf, controller.signal),
      api(`/api/calibrate?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
      api(`/api/theses?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => []),
      api(`/api/forecasts?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => []),
      api(`/api/entities?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
    ]);

    const briefs = await Promise.all(
      state.watchlist.slice(0, OVERVIEW_WATCH_LIMIT).map((entity) =>
        api(
          `/api/brief?entity_id=${encodeURIComponent(entity)}&${asOfParam(asOf)}`,
          { signal: controller.signal },
        )
          .then((brief) => ({ entity, brief, error: null }))
          .catch((error) => ({ entity, brief: null, error })),
      ),
    );

    state.overview = {
      asOf,
      market: market.payload,
      marketSample: market.sample,
      sector: sector.payload,
      sectorSample: sector.sample,
      calibration,
      theses: Array.isArray(theses) ? theses : [],
      forecasts: Array.isArray(forecasts) ? forecasts : [],
      entities: entities && Array.isArray(entities.entities) ? entities.entities : null,
      briefs,
      readAt: new Date().toISOString(),
    };
    renderOverview();
    setStatus(
      `${market.payload.regime || "no regime"} · ${state.overview.theses.length} theses · ` +
        `${state.overview.forecasts.length} recorded probabilities at ${displayStamp(asOf)}`,
    );
  } catch (error) {
    if (error.name === "AbortError") return;
    body.append(el("p", { class: "empty", text: error.message }));
    setStatus(error.message, { error: true, retry: () => loadOverview({ force: true }) });
  }
}

function deskCard({ kicker, title, className = "", note = null }) {
  const section = el("section", { class: `desk-card ${className}`.trim() });
  const head = el("header", { class: "desk-card-head" });
  head.append(
    el("div", {},
      el("p", { class: "kicker", text: kicker }),
      el("h2", { text: title }),
    ),
  );
  section.append(head);
  if (note) section.append(el("p", { class: "desk-note", text: note }));
  return section;
}

/* The map carries bubbles; the table carries names and exact values. Two
 * sectors an eighth of a point apart would collide as SVG text, so the names
 * are not drawn on the bubbles at all. */
function rotationLegend(view) {
  const table = el("table", { class: "rot-table" });
  table.append(
    el("thead", {}, el("tr", {},
      el("th", { text: "sector" }),
      el("th", { class: "num", text: "RS ratio" }),
      el("th", { class: "num", text: "momentum" }),
      el("th", { class: "num", text: "breadth" }),
      el("th", { class: "num", text: "63d" }),
      el("th", { text: "quadrant" }),
    )),
  );
  const tbody = el("tbody");
  const rows = [...(view.rows || [])].sort(
    (left, right) =>
      right.ratio - left.ratio ||
      right.momentum - left.momentum ||
      (left.sector < right.sector ? -1 : left.sector > right.sector ? 1 : 0),
  );
  for (const row of rows) {
    tbody.append(
      el("tr", { dataset: { quad: row.quadrant } },
        el("td", {}, el("span", { class: "rot-dot", dataset: { quad: row.quadrant } }), row.sector),
        el("td", { class: "num", text: row.ratio.toFixed(1) }),
        el("td", { class: "num", text: row.momentum.toFixed(1) }),
        el("td", { class: "num", text: pct(row.breadth) }),
        el("td", { class: "num", text: `${row.relative >= 0 ? "+" : ""}${(row.relative * 100).toFixed(1)}%` }),
        el("td", { text: row.quadrant }),
      ),
    );
  }
  table.append(tbody);
  return el("div", { class: "table-scroll" }, table);
}

function deskKpi(label, value, note, tone = null, onclick = null) {
  const tag = onclick ? "button" : "div";
  const card = el(tag, {
    class: "desk-kpi",
    dataset: tone ? { tone } : {},
    type: onclick ? "button" : null,
    onclick,
  });
  card.append(
    el("p", { class: "kicker", text: label }),
    el("strong", { class: "desk-kpi-value", text: value }),
    el("span", { class: "desk-kpi-note", text: note }),
  );
  return card;
}

function meter(label, value, detail, tone = "teal") {
  const wrap = el("div", { class: "meter", dataset: { tone } });
  const head = el("div", { class: "meter-head" });
  head.append(
    el("span", { class: "kicker", text: label }),
    el("strong", { text: pct(value) }),
  );
  const width = typeof value === "number" && Number.isFinite(value)
    ? Math.min(100, Math.max(0, value * 100))
    : 0;
  // A <progress> carries the value as an attribute, so the strict
  // `style-src 'self'` policy stays intact: no inline style anywhere.
  const bar = el("progress", {
    max: "100",
    value: width.toFixed(1),
    "aria-label": `${label} ${pct(value)}`,
  });
  wrap.append(head, bar, el("p", { class: "desk-note", text: detail }));
  return wrap;
}

function renderOverview() {
  const data = state.overview;
  if (!data) return;
  const body = clear($("#overview-body"));
  const market = data.market || {};
  const sector = data.sector || {};
  const sample = data.marketSample || data.sectorSample;

  const head = el("header", { class: "desk-head" });
  head.append(
    el("div", {},
      el("p", { class: "kicker", text: "Point-in-time read" }),
      el("h1", { text: "The desk" }),
      el("p", {
        class: "desk-sub",
        text: "Market state, sector rotation, the ledger visible at this instant, and the record of how earlier probabilities scored. Every card shares the masthead as-of.",
      }),
    ),
    el("dl", { class: "desk-stamp" },
      el("div", {}, el("dt", { text: "as of · local" }), el("dd", { text: displayStamp(data.asOf) })),
      el("div", {}, el("dt", { text: "read" }), el("dd", { text: displayStamp(data.readAt) })),
    ),
  );
  body.append(head);

  if (sample) {
    const parts = [];
    const commands = [];
    if (data.marketSample) {
      parts.push("market panel");
      commands.push("panel:market");
    }
    if (data.sectorSample) {
      parts.push("sector map");
      commands.push("panel:sector");
    }
    const joined =
      parts.length === 2 ? "market panel and sector map" : parts[0] || "panel";
    const banner = el("p", { class: "sample-banner", role: "note" });
    banner.append(
      el("strong", { text: "Sample market data." }),
      document.createTextNode(
        ` The ${joined} shown here ${parts.length === 2 ? "are contract fixtures" : "is a contract fixture"}, not stored data. Run `,
      ),
      el("code", { text: "janus features materialize" }),
      document.createTextNode(" for "),
    );
    commands.forEach((command, index) => {
      if (index > 0) banner.append(document.createTextNode(" and "));
      banner.append(el("code", { text: command }));
    });
    banner.append(document.createTextNode(" to read live panels."));
    body.append(banner);
  }

  const calibration = data.calibration;
  const volatilityPercentile = market.volatility?.percentile;
  const volatilityTone =
    typeof volatilityPercentile === "number" && volatilityPercentile >= 0.8
      ? "alert"
      : "amber";
  const kpis = el("div", { class: "desk-kpis" });
  const openMarket = () => {
    state.panelId = "market";
    showView("panels");
  };
  const entityRows = data.entities || [];
  const entityCount = data.entities === null ? null : entityRows.length;
  kpis.append(
    deskKpi(
      "regime",
      String(market.regime || "—"),
      market.regime_stability === null || market.regime_stability === undefined
        ? "rule-based label"
        : `stability ${num(market.regime_stability, 2)}`,
      "amber",
      openMarket,
    ),
    deskKpi(
      "breadth",
      pct(market.breadth?.percent_above_ma),
      market.breadth?.mcclellan === undefined
        ? "share above long MA"
        : `McClellan ${num(market.breadth.mcclellan, 1)}`,
      null,
      openMarket,
    ),
    deskKpi(
      "volatility",
      valueText(market.volatility?.vix),
      volatilityPercentile === undefined
        ? "VIX"
        : `VIX · ${pct(volatilityPercentile)} percentile`,
      volatilityTone,
      openMarket,
    ),
    deskKpi(
      "calibration",
      calibration && calibration.n > 0 ? num(calibration.brier) : "—",
      calibration && calibration.n > 0
        ? `Brier over ${calibration.n} settled`
        : "no settled forecasts yet",
      "teal",
      () => showView("calibration"),
    ),
    deskKpi(
      "coverage",
      entityCount === null ? "—" : `${entityCount} ${entityCount === 1 ? "entity" : "entities"}`,
      entityCount === null
        ? "coverage index unavailable"
        : `${data.theses.length} theses · ${data.forecasts.length} probabilities`,
      null,
      () => showView("entities"),
    ),
  );
  body.append(kpis);

  const grid = el("div", { class: "desk-grid" });

  const situation = deskCard({
    kicker: "Market state",
    title: "Situation",
    className: "span-2",
    note: "Index levels are the materialization's own values, not a live quote.",
  });
  const indices = market.indices || {};
  const indexRow = el("div", { class: "index-row" });
  const names = Object.keys(indices).sort();
  if (names.length === 0) {
    indexRow.append(el("p", { class: "empty", text: "No index values in this payload." }));
  }
  for (const name of names) {
    indexRow.append(
      el("div", { class: "index-tile" },
        el("span", { class: "kicker", text: name }),
        el("strong", { text: valueText(indices[name]) }),
      ),
    );
  }
  situation.append(indexRow);

  const probabilities = market.regime_probabilities || {};
  const regimeOrder = ["risk-on", "neutral", "risk-off"];
  const probNames = Object.keys(probabilities).sort((left, right) => {
    const leftIndex = regimeOrder.indexOf(left);
    const rightIndex = regimeOrder.indexOf(right);
    if (leftIndex !== -1 || rightIndex !== -1) {
      return (leftIndex === -1 ? regimeOrder.length : leftIndex) -
        (rightIndex === -1 ? regimeOrder.length : rightIndex);
    }
    return left < right ? -1 : left > right ? 1 : 0;
  });
  if (probNames.length > 0) {
    const block = el("div", { class: "regime-block" });
    block.append(el("p", { class: "kicker", text: "regime probabilities" }));
    const list = el("div", { class: "regime-list" });
    for (const name of probNames) {
      const value = Math.max(0, probabilities[name] || 0);
      const row = el("div", { class: "regime-row", dataset: { regime: name } });
      row.append(
        el("span", { class: "regime-name", text: name }),
        el("progress", {
          max: "100",
          value: (value * 100).toFixed(1),
          "aria-label": `${name} ${pct(value)}`,
        }),
        el("span", { class: "regime-pct", text: pct(value) }),
      );
      list.append(row);
    }
    block.append(list);
    if (market.regime_model) {
      block.append(el("p", { class: "desk-note", text: `model ${market.regime_model}` }));
    }
    situation.append(block);
  }

  const meters = el("div", { class: "meter-row" });
  if (market.breadth?.percent_above_ma !== undefined) {
    meters.append(
      meter(
        "breadth",
        market.breadth.percent_above_ma,
        "Share of constituents above their long moving average.",
      ),
    );
  }
  if (market.volatility?.percentile !== undefined) {
    meters.append(
      meter(
        "volatility percentile",
        market.volatility.percentile,
        "Where current volatility sits in its own history.",
        volatilityTone,
      ),
    );
  }
  if (meters.childElementCount > 0) situation.append(meters);
  grid.append(situation);

  const calibrationCard = deskCard({
    kicker: "Track record",
    title: "Calibration",
  });
  if (calibration && calibration.n > 0) {
    calibrationCard.append(
      el("dl", { class: "cal-strip desk-cal-strip" },
        el("div", {}, el("dt", { text: "brier" }), el("dd", { text: num(calibration.brier) })),
        el("div", {}, el("dt", { text: "ece" }), el("dd", { text: num(calibration.ece) })),
        el("div", {}, el("dt", { text: "settled" }), el("dd", { text: String(calibration.n) })),
      ),
    );
    const curve = reliabilityChart(calibration.reliability || []);
    if (curve.state === "ok") {
      const canvas = el("div", { class: "chart-canvas narrow" });
      canvas.innerHTML = curve.svg;
      calibrationCard.append(canvas);
    } else {
      calibrationCard.append(el("p", { class: "empty", text: curve.message }));
    }
    calibrationCard.append(
      el("button", {
        type: "button",
        class: "text-link",
        text: "Open calibration →",
        onclick: () => showView("calibration"),
      }),
    );
  } else {
    calibrationCard.append(
      el("p", { class: "page-note", text: "No settled forecasts at this cut. The curve stays empty until an outcome is recorded; a drawing without outcomes would be decoration." }),
      el("button", {
        type: "button",
        class: "text-link",
        text: "Open calibration →",
        onclick: () => showView("calibration"),
      }),
    );
  }
  grid.append(calibrationCard);

  const rotation = deskCard({
    kicker: "Relative rotation",
    title: "Sector map",
    className: "span-2",
    note: "RS ratio against RS momentum, both centred on 100. Bubble area grows with breadth. Top-right leads; bottom-left lags.",
  });
  const rotationView = rotationChart(Array.isArray(sector.sectors) ? sector.sectors : []);
  if (rotationView.state === "ok") {
    const canvas = el("div", { class: "chart-canvas" });
    canvas.innerHTML = rotationView.svg;
    rotation.append(canvas);
    const legend = el("div", { class: "quad-legend" });
    for (const [name, count] of Object.entries(rotationView.quadrants)) {
      legend.append(
        el("span", { class: "quad-chip", dataset: { quad: name } },
          el("b", { text: String(count) }),
          document.createTextNode(` ${name}`),
        ),
      );
    }
    const byRelative = [...rotationView.rows].sort((a, b) => b.relative - a.relative);
    const leader = byRelative[0] || null;
    const laggard = byRelative[byRelative.length - 1] || null;
    const call = el("p", { class: "rotation-call" });
    if (leader) {
      call.append(el("span", {}, el("span", { class: "kicker", text: "leads " }), `${leader.sector} ${leader.relative >= 0 ? "+" : ""}${(leader.relative * 100).toFixed(1)}%`));
    }
    if (laggard) {
      call.append(el("span", {}, el("span", { class: "kicker", text: "lags " }), `${laggard.sector} ${laggard.relative >= 0 ? "+" : ""}${(laggard.relative * 100).toFixed(1)}%`));
    }
    rotation.append(
      legend,
      call,
      el("p", { class: "chart-caption" },
        el("span", { text: `as of ${displayStamp(sector.as_of || data.asOf)}` }),
        el("span", { text: `features ${String(sector.features_hash || "—")}` }),
        el("span", { text: `benchmark ${String(sector.benchmark || "—")}` }),
      ),
      rotationLegend(rotationView),
    );
  } else {
    rotation.append(el("p", { class: "empty", text: rotationView.message }));
  }
  grid.append(rotation);

  const watch = deskCard({
    kicker: "Watchlist",
    title: "Entities",
    note: state.watchlist.length > OVERVIEW_WATCH_LIMIT
      ? `Showing the first ${OVERVIEW_WATCH_LIMIT} of ${state.watchlist.length} entities. Counts are the rows visible at this instant, not the store's current totals.`
      : "Counts are the rows visible at this instant, not the store's current totals.",
  });
  if (data.briefs.length === 0) {
    watch.append(
      el("p", { class: "page-note", text: "No entity is pinned. Add a ticker above to keep its record on the desk; the full coverage list lives under Entities." }),
      el("div", { class: "examples" },
        ...["ACME", "SPY", "NVDA"].map((entity) =>
          el("button", {
            type: "button",
            text: entity,
            onclick: () => addEntity(entity),
          }),
        ),
        el("a", { class: "text-link", href: "#/entities", text: "Browse entities →" }),
      ),
    );
  } else {
    const list = el("ul", { class: "watch-table" });
    for (const entry of data.briefs) {
      const brief = entry.brief;
      const item = el("li", {});
      if (!brief) {
        item.append(
          el("span", { class: "watch-name", text: entry.entity }),
          el("span", { class: "watch-error", text: entry.error?.message || "unreadable" }),
        );
      } else {
        const indexRow = entityRows.find((row) => row.entity_id === entry.entity);
        const observations = Array.isArray(brief.observations) ? brief.observations : [];
        const theses = data.theses.filter((thesis) => thesis.entity_id === entry.entity);
        const thesisIds = new Set(theses.map((thesis) => thesis.id));
        const probabilities = data.forecasts.filter((forecast) =>
          thesisIds.has(forecast.thesis_id),
        );
        const latest = observations.reduce((newest, row) => {
          if (!newest) return row;
          return String(row.published_at) > String(newest.published_at) ? row : newest;
        }, null);
        item.append(
          el("button", {
            type: "button",
            class: "watch-open",
            onclick: () => openEntity(entry.entity),
            "aria-label": `Open ${entry.entity}`,
          },
            el("span", { class: "watch-name", text: entry.entity }),
            el("span", { class: "watch-meta", text: `${indexRow?.observations ?? observations.length} obs` }),
            el("span", { class: "watch-meta", text: `${indexRow?.theses ?? theses.length} theses` }),
            el("span", { class: "watch-meta", text: `${indexRow?.forecasts ?? probabilities.length} probs` }),
          ),
        );
        item.append(
          el("span", {
            class: "watch-latest",
            text: indexRow?.last_published_at
              ? `${indexRow.last_kind || "row"} · ${displayDate(indexRow.last_published_at)}`
              : latest
                ? `${latest.kind} · ${displayDate(latest.published_at)}`
                : "no observations at this cut",
          }),
        );
      }
      list.append(item);
    }
    watch.append(list);
    watch.append(el("a", { class: "text-link", href: "#/entities", text: "All entities →" }));
  }
  const coverage = deskCard({
    kicker: "Coverage",
    title: "Latest stored rows",
  });
  if (entityRows.length === 0) {
    coverage.append(
      el("p", {
        class: "page-note",
        text: entityCount === null
          ? "The coverage index is unavailable at this cut. The desk does not guess entity names."
          : "No entity has a stored row at this cut.",
      }),
    );
  } else {
    const latestRows = [...entityRows]
      .filter((row) => row.last_published_at)
      .sort((a, b) => String(b.last_published_at).localeCompare(String(a.last_published_at)))
      .slice(0, 5);
    const list = el("ul", { class: "coverage-list" });
    for (const row of latestRows) {
      list.append(
        el("li", { class: "coverage-item" },
          el("a", { class: "coverage-link", href: `#/entity/${encodeURIComponent(row.entity_id)}`, text: row.entity_id }),
          el("span", { class: "coverage-meta", text: `${row.last_kind || "row"} · ${displayDate(row.last_published_at)}` }),
          el("span", { class: "coverage-counts", text: `${row.observations} obs · ${row.theses} beliefs` }),
        ),
      );
    }
    coverage.append(list);
  }
  coverage.append(
    el("a", { class: "text-link", href: "#/entities", text: "Browse coverage →" }),
  );

  // The watchlist and the coverage snapshot share the third column, so the
  // rotation card keeps its two-column map and the column does not leave a
  // half-screen hole under the watch rows.
  const deskRail = el("div", { class: "desk-rail" });
  deskRail.append(watch, coverage);
  grid.append(deskRail);

  const recent = deskCard({
    kicker: "The ledger",
    title: "Latest beliefs",
    className: "full",
  });
  const sorted = [...data.theses]
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
    .slice(0, 5);
  if (sorted.length === 0) {
    recent.append(
      el("p", { class: "page-note", text: "No thesis is visible at this cut. The ledger records beliefs; it does not invent one to fill the page." }),
    );
  } else {
    const list = el("ol", { class: "belief-list" });
    for (const thesis of sorted) {
      const related = data.forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
      const item = el("li", {});
      item.append(
        el("time", { datetime: thesis.created_at, text: displayDate(thesis.created_at) }),
        el("div", { class: "belief-body" },
          el("p", { class: "belief-statement" },
            el("a", { href: `#/thesis/${encodeURIComponent(thesis.id)}`, text: thesis.statement }),
          ),
          el("div", { class: "entry-meta" },
            el("a", { href: `#/entity/${encodeURIComponent(thesis.entity_id)}`, text: thesis.entity_id || "—" }),
            el("span", { text: thesis.horizon || "no horizon" }),
            el("span", { text: `${related.length} probs` }),
            el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
          ),
        ),
      );
      list.append(item);
    }
    recent.append(list);
  }
  recent.append(
    el("button", {
      type: "button",
      class: "text-link",
      text: "Open the ledger →",
      onclick: () => showView("ledger"),
    }),
  );
  grid.append(recent);

  body.append(grid);
}

/* ------------------------------------------------------------------ calibration */

async function loadCalibration({ force = false } = {}) {
  if (state.calibration && !force) {
    renderCalibration();
    return;
  }
  setStatus("Reading calibration…");
  try {
    state.calibration = await api("/api/calibrate");
    renderCalibration();
    setStatus(
      state.calibration.n > 0
        ? `Calibration over ${state.calibration.n} settled forecasts`
        : "Calibration has no settled forecasts yet.",
    );
  } catch (error) {
    setStatus(error.message, { error: true, retry: () => loadCalibration({ force: true }) });
  }
}

function renderCalibration() {
  const body = clear($("#calibration-body"));
  const report = state.calibration;
  if (!report) return;

  if (!report.n) {
    body.append(
      el("p", { class: "lede", text: "No settled forecasts yet." }),
      el("p", { class: "empty", text: "Brier score is the mean squared error of a probability; ECE is the gap between stated confidence and observed frequency. Both need outcomes, so this page stays empty until a forecast is settled. An empty curve would be a drawing, not a measurement." }),
    );
    return;
  }

  const head = el("dl", { class: "cal-head" });
  for (const [label, value, suffix] of [
    ["settled", String(report.n), " forecasts"],
    ["brier", num(report.brier), ""],
    ["log loss", num(report.log_loss), ""],
    ["ece", num(report.ece), ""],
  ]) {
    head.append(
      el("div", {},
        el("dt", { text: label }),
        el("dd", { text: value }, suffix ? el("small", { text: suffix }) : null),
      ),
    );
  }
  body.append(head);

  const curve = reliabilityChart(report.reliability || []);
  const curveSection = el("section", { class: "cal-section" });
  curveSection.append(el("h3", { text: "Reliability diagram" }));
  if (curve.state === "ok") {
    const figure = el("figure", { class: "chart-card reliability" });
    const canvas = el("div", { class: "chart-canvas narrow" });
    canvas.innerHTML = curve.svg;
    figure.append(
      canvas,
      el("figcaption", { class: "chart-caption" },
        el("span", {
          text: `${curve.points} populated ${curve.points === 1 ? "bucket" : "buckets"}; dot size is settled forecasts.`,
        }),
        el("span", { text: "Above the diagonal: underconfident. Below: overconfident." }),
      ),
    );
    curveSection.append(figure);
  } else {
    curveSection.append(el("p", { class: "empty", text: curve.message }));
  }
  const guide = el("aside", { class: "cal-section cal-guide" });
  guide.append(
    el("h3", { text: "How to read it" }),
    el("p", { class: "page-note", text: "Each dot is one probability bucket. Its x is the probability the ledger stated; its y is the frequency that actually happened. A bucket with no settled forecast is absent, never drawn at zero." }),
    el("dl", { class: "provenance" },
      el("div", {}, el("dt", { text: "brier" }), el("dd", { text: "mean squared error of the stated probability; lower is better" })),
      el("div", {}, el("dt", { text: "ece" }), el("dd", { text: "expected calibration error; the average gap between stated and observed" })),
      el("div", {}, el("dt", { text: "gap" }), el("dd", { text: "observed minus stated; positive means underconfident" })),
    ),
  );
  const figureRow = el("div", { class: "cal-figure-row" });
  figureRow.append(curveSection, guide);
  body.append(figureRow);

  const buckets = (report.reliability || []).filter((bucket) => bucket.count > 0);
  const section = el("section", { class: "cal-section" });
  section.append(el("h3", { text: "Reliability buckets" }));
  if (buckets.length === 0) {
    section.append(el("p", { class: "empty", text: "No populated bucket." }));
  } else {
    const table = el("table");
    table.append(
      el("thead", {}, el("tr", {},
        el("th", { text: "bucket" }),
        el("th", { class: "num", text: "n" }),
        el("th", { class: "num", text: "mean probability" }),
        el("th", { class: "num", text: "observed frequency" }),
        el("th", { class: "num", text: "gap" }),
      )),
    );
    const tbody = el("tbody");
    for (const bucket of buckets) {
      const gap = bucket.observed_frequency - bucket.mean_predicted;
      tbody.append(el("tr", {},
        el("td", { text: `${bucket.bin_lower.toFixed(1)}–${bucket.bin_upper.toFixed(1)}` }),
        el("td", { class: "num", text: String(bucket.count) }),
        el("td", { class: "num", text: bucket.mean_predicted === null ? "—" : bucket.mean_predicted.toFixed(2) }),
        el("td", { class: "num", text: bucket.observed_frequency === null ? "—" : bucket.observed_frequency.toFixed(2) }),
        el("td", { class: "num", text: `${gap >= 0 ? "+" : ""}${gap.toFixed(2)}` }),
      ));
    }
    table.append(tbody);
    section.append(table);
  }
  body.append(section);

  for (const [key, title] of [
    ["by_horizon", "By horizon"],
    ["by_regime", "By regime"],
    ["by_persona", "By persona"],
  ]) {
    const groups = report[key] || {};
    const entries = Object.entries(groups);
    const part = el("section", { class: "cal-section" });
    part.append(el("h3", { text: title }));
    if (entries.length === 0) {
      part.append(el("p", { class: "empty", text: "No settled slice in this dimension." }));
    } else {
      const table = el("table");
      table.append(
        el("thead", {}, el("tr", {},
          el("th", { text: key.replace("by_", "") }),
          el("th", { class: "num", text: "n" }),
          el("th", { class: "num", text: "brier" }),
          el("th", { class: "num", text: "ece" }),
        )),
      );
      const tbody = el("tbody");
      for (const [name, values] of entries.sort((a, b) => String(a[0]).localeCompare(String(b[0])))) {
        tbody.append(el("tr", {},
          el("td", { text: name }),
          el("td", { class: "num", text: String(Math.round(values.n)) }),
          el("td", { class: "num", text: num(values.brier) }),
          el("td", { class: "num", text: num(values.ece) }),
        ));
      }
      table.append(tbody);
      part.append(table);
    }
    body.append(part);
  }
}

/* ------------------------------------------------------------------ search */

const palette = $("#palette");
const paletteInput = $("#palette-input");
const paletteResults = $("#palette-results");
let paletteRows = [];
let paletteIndex = 0;

function paletteReveal() {
  const row = paletteResults.querySelector(".palette-item[aria-selected='true']");
  if (row) row.scrollIntoView({ block: "nearest" });
}

function paletteClose() {
  if (palette?.open) palette.close();
  paletteRows = [];
  paletteIndex = 0;
}

async function loadSearchIndex() {
  const key = state.asOf || "";
  if (state.searchIndex && state.searchKey === key) return state.searchIndex;
  const cut = state.asOf ? `?as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
  const [entities, theses] = await Promise.all([
    api(`/api/entities${cut}`).catch(() => ({ entities: [] })),
    api(`/api/theses${cut}`).catch(() => []),
  ]);
  state.searchIndex = {
    entities: entities.entities || [],
    theses: Array.isArray(theses) ? theses : [],
  };
  state.searchKey = key;
  return state.searchIndex;
}

function paletteItems(index, query) {
  const q = query.trim().toLowerCase();
  const rows = [];
  const match = (text) => !q || String(text || "").toLowerCase().includes(q);
  for (const [view, label, hint] of [
    ["overview", "The desk", "market state, rotation, latest beliefs"],
    ["entities", "Entities", "coverage at this cut"],
    ["ledger", "Ledger", "every belief, one page"],
    ["calibration", "Calibration", "how earlier probabilities scored"],
  ]) {
    if (match(label) || match(hint)) rows.push({ kind: "view", id: view, label, hint });
  }
  for (const panel of ["market", "sector", "stock"]) {
    if (match(panel) || match("panel")) {
      rows.push({ kind: "panel", id: panel, label: `${panel} panel`, hint: "materialized features" });
    }
  }
  if (index) {
    for (const entity of index.entities) {
      if (!match(entity.entity_id)) continue;
      rows.push({
        kind: "entity",
        id: entity.entity_id,
        label: entity.entity_id,
        hint: `${entity.observations} obs · ${entity.theses} beliefs · ${entity.forecasts} probs`,
      });
    }
    for (const thesis of index.theses) {
      if (!match(thesis.statement) && !match(thesis.entity_id) && !match(thesis.id)) continue;
      rows.push({
        kind: "thesis",
        id: thesis.id,
        entity: thesis.entity_id,
        label: thesis.statement,
        hint: `${thesis.entity_id} · ${thesis.status} · ${thesis.horizon}`,
      });
    }
  }
  return rows.slice(0, 14);
}

function renderPalette(index, query) {
  paletteRows = paletteItems(index, query);
  paletteIndex = Math.min(paletteIndex, Math.max(0, paletteRows.length - 1));
  clear(paletteResults);
  if (!index) {
    paletteResults.append(el("p", { class: "palette-empty", text: "Reading the ledger…" }));
    return;
  }
  if (paletteRows.length === 0) {
    paletteResults.append(
      el("p", { class: "palette-empty", text: "No match at this cut. Search does not invent an entity or a belief." }),
    );
    return;
  }
  let lastKind = null;
  paletteRows.forEach((row, position) => {
    if (row.kind !== lastKind) {
      const title =
        row.kind === "view" ? "Sections"
        : row.kind === "panel" ? "Panels"
        : row.kind === "entity" ? "Entities"
        : "Beliefs";
      paletteResults.append(el("p", { class: "palette-group", text: title }));
      lastKind = row.kind;
    }
    const item = el("button", {
      type: "button",
      class: "palette-item",
      role: "option",
      "aria-selected": position === paletteIndex ? "true" : "false",
      onclick: () => paletteChoose(row),
      onmousemove: () => {
        if (paletteIndex === position) return;
        paletteIndex = position;
        for (const [index, node] of [...paletteResults.querySelectorAll(".palette-item")].entries()) {
          node.setAttribute("aria-selected", index === position ? "true" : "false");
        }
      },
    });
    item.append(
      el("span", { class: "palette-label", text: row.label }),
      el("span", { class: "palette-hint", text: row.hint || "" }),
    );
    paletteResults.append(item);
  });
  paletteReveal();
}

function paletteChoose(row) {
  paletteClose();
  if (row.kind === "view") {
    showView(row.id);
  } else if (row.kind === "panel") {
    state.panelId = row.id;
    showView("panels");
  } else if (row.kind === "entity") {
    openEntity(row.id);
  } else if (row.kind === "thesis") {
    openThesis(row.id);
  }
}

function openThesis(thesisId) {
  state.thesisId = thesisId;
  state.view = "thesis";
  syncURL();
  showView("thesis");
}

async function openPalette() {
  if (!palette) return;
  paletteIndex = 0;
  paletteInput.value = "";
  paletteInput.focus();
  paletteResults.replaceChildren(el("p", { class: "palette-empty", text: "Reading the ledger…" }));
  if (!palette.open) palette.showModal();
  try {
    const index = await loadSearchIndex();
    renderPalette(index, paletteInput.value);
  } catch (error) {
    paletteResults.replaceChildren(
      el("p", { class: "palette-empty", text: error.message }),
    );
  }
}

$("#search-open")?.addEventListener("click", () => openPalette());
$("#palette-close")?.addEventListener("click", () => paletteClose());
$("#palette-form")?.addEventListener("submit", (event) => {
  event.preventDefault();
  const row = paletteRows[paletteIndex];
  if (row) paletteChoose(row);
});
paletteInput?.addEventListener("input", async () => {
  const index = state.searchIndex;
  renderPalette(index, paletteInput.value);
});
paletteInput?.addEventListener("keydown", (event) => {
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    if (paletteRows.length === 0) return;
    paletteIndex =
      (paletteIndex + (event.key === "ArrowDown" ? 1 : -1) + paletteRows.length) %
      paletteRows.length;
    for (const [index, node] of [...paletteResults.querySelectorAll(".palette-item")].entries()) {
      node.setAttribute("aria-selected", index === paletteIndex ? "true" : "false");
    }
    paletteReveal();
  } else if (event.key === "Enter") {
    event.preventDefault();
    const row = paletteRows[paletteIndex];
    if (row) paletteChoose(row);
  } else if (event.key === "Escape") {
    event.preventDefault();
    paletteClose();
  }
});
palette?.addEventListener("click", (event) => {
  if (event.target === palette) paletteClose();
});
palette?.addEventListener("close", () => {
  paletteRows = [];
  paletteIndex = 0;
});

document.addEventListener("keydown", (event) => {
  const tag = (event.target?.tagName || "").toLowerCase();
  const typing = ["input", "textarea", "select"].includes(tag) || event.target?.isContentEditable;
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    if (palette?.open) paletteClose();
    else openPalette();
    return;
  }
  if (event.key === "/" && !typing && !palette?.open) {
    event.preventDefault();
    openPalette();
  }
  if (event.key === "Escape" && palette?.open) {
    event.preventDefault();
    paletteClose();
  }
});

/* ------------------------------------------------------------------ views */

const VIEW_TITLES = {
  overview: "The desk",
  entities: "Entities",
  entity: "Entity",
  thesis: "Belief",
  ledger: "Ledger",
  panels: "Panels",
  calibration: "Calibration",
};

function navViewFor(view) {
  if (view === "entity") return "entities";
  if (view === "thesis") return "ledger";
  return view;
}

function showView(view, { fromHash = false } = {}) {
  state.view = view;
  const activeView = navViewFor(view);
  for (const button of document.querySelectorAll(".tabs button[data-view]")) {
    const active = button.dataset.view === activeView;
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const section of document.querySelectorAll(".view")) {
    section.hidden = section.id !== `view-${view}`;
  }
  document.title =
    view === "entity" && state.entity ? `${state.entity} — Janus`
    : view === "thesis" ? "Belief — Janus"
    : `${VIEW_TITLES[view] || "Janus"} — Janus`;
  if (!fromHash) syncURL();
  setTabsNote();
  if (view === "overview") loadOverview();
  else if (view === "entities") loadEntities();
  else if (view === "entity") loadEntity();
  else if (view === "thesis") loadThesis();
  else if (view === "ledger") loadLedger();
  else if (view === "panels") loadPanels();
  else if (view === "calibration") loadCalibration();
  $("#main").focus({ preventScroll: true });
}

for (const button of document.querySelectorAll(".tabs button[data-view]")) {
  button.addEventListener("click", () => showView(button.dataset.view));
}

/* ------------------------------------------------------------------ boot */

function clearCuts() {
  state.overview = null;
  state.entityData = null;
  state.entityKey = null;
  state.entities = null;
  state.entitiesKey = null;
  state.calibration = null;
  state.ledger = null;
  state.searchIndex = null;
  state.searchKey = null;
}

function applyAsOf() {
  state.asOf = $("#asof").value || null;
  clearCuts();
  syncURL();
  setTabsNote();
  if (state.view === "overview") {
    loadOverview({ force: true });
  } else if (state.view === "entity") {
    loadEntity({ force: true });
  } else if (state.view === "entities") {
    loadEntities({ force: true });
  } else if (state.view === "thesis") {
    loadThesis({ force: true });
  } else if (state.view === "panels" && state.panelId) {
    openPanel(state.panelId, { cache: true });
  } else if (state.view === "panels") {
    loadPanels({ force: true });
  } else if (state.view === "ledger") {
    loadLedger({ force: true });
  } else if (state.view === "calibration") {
    loadCalibration({ force: true });
  }
}

function setAsOfNow() {
  $("#asof").value = toInputValue(new Date());
  applyAsOf();
}

function shiftAsOf(days) {
  const base = parseDate(state.asOf || $("#asof").value) || new Date();
  base.setDate(base.getDate() + days);
  $("#asof").value = toInputValue(base);
  applyAsOf();
}

$("#asof").addEventListener("change", applyAsOf);
$("#asof-prev")?.addEventListener("click", () => shiftAsOf(-1));
$("#asof-next")?.addEventListener("click", () => shiftAsOf(1));
$("#asof-now")?.addEventListener("click", () => setAsOfNow());

/* ledger filters */
$("#ledger-filter").addEventListener("change", renderLedger);
$("#ledger-entity").addEventListener("change", (event) => {
  state.ledgerEntity = event.target.value;
  renderLedger();
});
let ledgerTimer = null;
$("#ledger-search").addEventListener("input", (event) => {
  state.ledgerQuery = event.target.value;
  clearTimeout(ledgerTimer);
  ledgerTimer = setTimeout(renderLedger, 120);
});

readURL();
syncURL();
renderWatchlist();
if (!getToken()) {
  // The proxy may still inject a token; do not block the first read.
  setStatus("Same-origin deployments connect automatically. Local use reads a bearer token.");
}
showView(state.view, { fromHash: true });

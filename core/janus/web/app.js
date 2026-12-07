import { panelChart, pointEvidence } from "./chart.js";
import { reliabilityChart } from "./chart-reliability.js";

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
  view: "today",
  brief: null,
  briefKey: null,
  ledger: null,
  panels: null,
  calibration: null,
  panelId: null,
  panelAbort: null,
  panelFixture: false,
};

/* ------------------------------------------------------------------ format */

const dateFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const stampFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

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

function toInputValue(value) {
  const date = parseDate(value) || new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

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
  if (state.view === "today") loadBrief({ force: true });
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
        onclick: () => selectEntity(entity),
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
  }
  renderWatchlist();
  selectEntity(entity);
}

function removeEntity(entity) {
  state.watchlist = state.watchlist.filter((item) => item !== entity);
  saveWatchlist();
  if (state.entity === entity) {
    state.entity = null;
    state.brief = null;
    state.briefKey = null;
    syncURL();
    renderTodayEmpty();
  }
  renderWatchlist();
}

$("#add-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = $("#entity-input");
  addEntity(input.value);
  input.value = "";
});

/* ------------------------------------------------------------------ URL */

let syncing = false;

function syncURL() {
  if (syncing) return;
  const params = new URLSearchParams();
  if (state.entity) params.set("entity", state.entity);
  if (state.asOf) params.set("as_of", state.asOf);
  if (state.view !== "today") params.set("view", state.view);
  const query = params.toString();
  history.replaceState(null, "", query ? `?${query}` : location.pathname);
}

function readURL() {
  const params = new URLSearchParams(location.search);
  const entity = (params.get("entity") || "").toUpperCase();
  const asOf = params.get("as_of") || "";
  const view = params.get("view") || "today";
  if (entity) {
    if (!state.watchlist.includes(entity)) {
      state.watchlist.unshift(entity);
      saveWatchlist();
    }
    state.entity = entity;
  }
  state.asOf = asOf || null;
  state.view = ["today", "ledger", "panels", "calibration"].includes(view) ? view : "today";
  $("#asof").value = toInputValue(state.asOf);
}

/* ------------------------------------------------------------------ today */

const firstRun = $("#first-run");
const spread = $("#spread");
const memoryList = $("#memory-list");
const foresightBody = $("#foresight-body");
const memoryEmpty = $("#memory-empty");

function renderExamples() {
  const box = $("#first-run-examples");
  clear(box);
  for (const entity of ["ACME", "SPY", "NVDA"]) {
    box.append(
      el("button", {
        type: "button",
        text: entity,
        onclick: () => addEntity(entity),
      }),
    );
  }
}

function renderTodayEmpty() {
  firstRun.hidden = false;
  spread.hidden = true;
  clear(chips);
  renderWatchlist();
}

function selectEntity(entity) {
  state.entity = entity;
  state.brief = null;
  state.briefKey = null;
  renderWatchlist();
  syncURL();
  showView("today");
  loadBrief({ force: true });
}

async function loadBrief({ force = false } = {}) {
  if (!state.entity) {
    renderTodayEmpty();
    return;
  }
  firstRun.hidden = true;
  spread.hidden = false;
  const key = `${state.entity}|${state.asOf || ""}`;
  if (!force && state.brief && state.briefKey === key) return;

  setStatus(`Reading ${state.entity}…`);
  const params = new URLSearchParams({ entity_id: state.entity });
  if (state.asOf) params.set("as_of", toApiValue(state.asOf));
  try {
    const brief = await api(`/api/brief?${params.toString()}`);
    state.brief = brief;
    state.briefKey = key;
    renderToday(brief);
    const asOf = brief.as_of;
    setStatus(`${state.entity} at ${displayStamp(asOf)} · ${brief.observations.length} observations · ${brief.theses.length} theses`);
  } catch (error) {
    if (error.name === "AbortError") return;
    setStatus(error.message, { error: true, retry: () => loadBrief({ force: true }) });
    if (!state.brief) {
      clear(memoryList).append(
        el("li", { class: "empty", text: `Could not read ${state.entity}. ${error.message}` }),
      );
      clear(foresightBody);
      $("#lede").textContent = "";
    }
  }
}

function renderToday(brief) {
  const entity = state.entity;
  const asOf = brief.as_of;
  const observations = brief.observations || [];
  const theses = (brief.theses || []).filter((item) => item.entity_id === entity);
  const thesisIds = new Set(theses.map((item) => item.id));
  const forecasts = (brief.forecasts || []).filter((item) => thesisIds.has(item.thesis_id));

  $("#gutter-date").textContent = utcStamp(asOf);
  $("#memory-count").textContent = `${observations.length} ${observations.length === 1 ? "entry" : "entries"}`;
  $("#memory-note").textContent = `What was visible about ${entity} at this date, in publication order.`;
  $("#foresight-count").textContent = `${theses.length} ${theses.length === 1 ? "thesis" : "theses"}`;

  clear(memoryList);
  if (observations.length === 0) {
    memoryEmpty.hidden = false;
    memoryEmpty.replaceChildren(
      document.createTextNode(`No observation for ${entity} at or before ${displayDate(asOf)}. `),
      el("code", { text: "janus ingest" }),
      document.createTextNode(" writes one; until then this page stays empty rather than guessed."),
    );
  } else {
    memoryEmpty.hidden = true;
    for (const observation of observations) {
      const item = el("li", { class: "entry" });
      const time = el("time", {
        datetime: observation.published_at,
        text: displayDate(observation.published_at),
      });
      const body = el("div", { class: "entry-body" });
      body.append(
        el("span", { class: "kind", text: observation.kind }),
        el("h3", { text: observation.value?.title || `${observation.kind} · ${entity}` }),
        el("p", { text: summarize(observation.value) }),
        el("div", { class: "entry-meta" },
          el("span", { text: "source " }, el("strong", { text: observation.source })),
          observation.unit ? el("span", { text: "unit " }, el("strong", { text: observation.unit })) : null,
          el("span", { text: "confidence " }, el("strong", { text: pct(observation.confidence) })),
        ),
      );
      item.append(time, body);
      memoryList.append(item);
    }
  }

  const lede = $("#lede");
  clear(lede);
  if (observations.length === 0 && theses.length === 0) {
    lede.append(
      document.createTextNode("Nothing was written down for "),
      el("b", { text: entity }),
      document.createTextNode(" at this point in time."),
    );
  } else {
    lede.append(
      document.createTextNode("As of "),
      el("em", { text: displayDate(asOf) }),
      document.createTextNode(", "),
      el("b", { text: entity }),
      document.createTextNode(" rests on "),
      el("b", { text: String(observations.length) }),
      document.createTextNode(observations.length === 1 ? " observation" : " observations"),
      document.createTextNode(" and "),
      el("b", { text: String(theses.length) }),
      document.createTextNode(theses.length === 1 ? " open thesis" : " open theses"),
      document.createTextNode("."),
    );
  }

  clear(foresightBody);
  if (theses.length === 0) {
    foresightBody.append(
      el("p", { class: "empty", text: "No thesis for this entity at this as-of. The ledger only shows beliefs that were written down, never ones inferred after the fact." }),
    );
  } else {
    const entries = el("ol", { class: "entries" });
    for (const thesis of theses) {
      const related = forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
      const item = el("li", { class: "entry" });
      const body = el("div", { class: "entry-body" });
      body.append(
        el("span", { class: "kind", text: "thesis" }),
        el("h3", { text: thesis.statement }),
        el("div", { class: "entry-meta" },
          el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
          el("span", { text: "horizon " }, el("strong", { text: thesis.horizon })),
          el("span", { text: "as of " }, el("strong", { text: displayDate(thesis.as_of) })),
        ),
      );
      if (thesis.falsifiers?.length) {
        const falsifier = el("p", { class: "falsifier" });
        falsifier.append(el("span", { text: "what would change my mind" }), document.createTextNode(thesis.falsifiers[0]));
        body.append(falsifier);
      }
      if (related.length) {
        const list = el("div", { class: "entry-meta", style: "margin-top:8px" });
        for (const forecast of related) {
          list.append(
            el("span", {},
              el("span", { class: "prob", text: forecast.probability === null ? "—" : forecast.probability.toFixed(2) }),
              el("small", { text: ` ${forecast.target} · ${forecast.horizon}` }),
            ),
          );
        }
        body.append(list);
      }
      item.append(
        el("time", { datetime: thesis.created_at, text: displayDate(thesis.created_at) }),
        body,
      );
      entries.append(item);
    }
    foresightBody.append(entries);
  }

  const calibration = brief.calibration || {};
  const strip = el("dl", { class: "cal-strip" });
  strip.append(
    el("div", {}, el("dt", { text: "settled" }), el("dd", {}, String(calibration.n ?? 0), el("span", { text: " forecasts" }))),
    el("div", {}, el("dt", { text: "brier" }), el("dd", { text: num(calibration.brier) })),
    el("div", {}, el("dt", { text: "ece" }), el("dd", { text: num(calibration.ece) })),
  );
  foresightBody.append(strip);
}

/* ------------------------------------------------------------------ ledger */

async function loadLedger({ force = false } = {}) {
  if (state.ledger && !force) {
    renderLedger();
    return;
  }
  setStatus("Reading the ledger…");
  try {
    const [theses, forecasts] = await Promise.all([api("/api/theses"), api("/api/forecasts")]);
    state.ledger = { theses, forecasts };
    renderLedger();
    setStatus(`${theses.length} theses · ${forecasts.length} recorded probabilities`);
  } catch (error) {
    setStatus(error.message, { error: true, retry: () => loadLedger({ force: true }) });
  }
}

function renderLedger() {
  const body = $("#ledger-body");
  clear(body);
  if (!state.ledger) return;
  const filter = $("#ledger-filter").value;
  const theses = [...state.ledger.theses]
    .filter((thesis) => filter === "all" || thesis.status === filter)
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
  if (theses.length === 0) {
    body.append(
      el("p", { class: "empty", text: "No thesis matches this filter. A thesis is a belief with assumptions and falsifiers; the ledger does not summarize positions it was never given." }),
    );
    return;
  }
  const list = el("div");
  for (const thesis of theses) {
    const forecasts = state.ledger.forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
    const row = el("details", { class: "row" });
    row.append(
      el("summary", {},
        el("span", { class: "row-time", text: displayDate(thesis.created_at) }),
        el("span", { class: "row-title", text: thesis.statement }),
        el("span", { class: "tag", dataset: { status: thesis.status }, text: thesis.status }),
      ),
    );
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
    const forecastBox = el("div", { class: "wide" });
    forecastBox.append(el("h4", { text: "recorded probabilities" }));
    if (forecasts.length === 0) {
      forecastBox.append(el("p", { class: "page-note", text: "No forecast recorded for this thesis." }));
    } else {
      const table = el("table");
      table.append(
        el("thead", {}, el("tr", {},
          el("th", { text: "target" }),
          el("th", { text: "horizon" }),
          el("th", { class: "num", text: "probability" }),
          el("th", { text: "model" }),
          el("th", { text: "as of" }),
        )),
      );
      const tbody = el("tbody");
      for (const forecast of forecasts) {
        tbody.append(el("tr", {},
          el("td", { text: forecast.target }),
          el("td", { text: forecast.horizon }),
          el("td", { class: "num", text: forecast.probability === null ? "—" : forecast.probability.toFixed(2) }),
          el("td", { text: forecast.model_version }),
          el("td", { text: displayDate(forecast.as_of) }),
        ));
      }
      table.append(tbody);
      forecastBox.append(table);
    }
    detail.append(forecastBox);
    row.append(detail);
    list.append(row);
  }
  body.append(list);
}

$("#ledger-filter").addEventListener("change", renderLedger);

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
    const view = panelChart(id, payload, asOf || selectedAsOf());
    if (view.state === "ok") {
      sheet.append(renderChartCard(id, view, payload));
    } else {
      sheet.append(el("p", { class: "empty", text: view.message }));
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

/* ------------------------------------------------------------------ calibration */

async function loadCalibration({ force = false } = {}) {
  if (state.calibration && !force) {
    renderCalibration();
    return;
  }
  setStatus("Reading calibration…");
  /* Calibration is drawn from settled forecasts, so it is cut at the same
   * selector the reliability diagram will name. `selectedAsOf()` is a full ISO
   * instant; the chart refuses a missing or timezone-less value on its own. */
  const asOf = selectedAsOf();
  try {
    const report = await api(`/api/calibrate?as_of=${encodeURIComponent(asOf)}`);
    state.calibration = { ...report, as_of: asOf };
    renderCalibration();
    setStatus(
      state.calibration.n > 0
        ? `Calibration over ${state.calibration.n} settled forecasts at ${displayStamp(asOf)}`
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

  const curve = reliabilityChart(report.as_of, report.reliability || []);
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
  body.append(curveSection);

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

/* ------------------------------------------------------------------ views */

function showView(view) {
  state.view = view;
  for (const button of document.querySelectorAll(".tabs button[data-view]")) {
    const active = button.dataset.view === view;
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const section of document.querySelectorAll(".view")) {
    section.hidden = section.id !== `view-${view}`;
  }
  syncURL();
  if (view === "today") loadBrief();
  else if (view === "ledger") loadLedger();
  else if (view === "panels") loadPanels();
  else if (view === "calibration") loadCalibration();
  $("#main").focus({ preventScroll: true });
}

for (const button of document.querySelectorAll(".tabs button[data-view]")) {
  button.addEventListener("click", () => showView(button.dataset.view));
}

/* ------------------------------------------------------------------ boot */

function applyAsOf() {
  state.asOf = $("#asof").value || null;
  state.brief = null;
  state.calibration = null;
  syncURL();
  if (state.view === "panels" && state.panelId) {
    openPanel(state.panelId, { cache: true });
  } else if (state.view === "panels") {
    loadPanels({ force: true });
  } else if (state.view === "today") {
    loadBrief({ force: true });
  } else if (state.view === "calibration") {
    loadCalibration({ force: true });
  }
}

$("#asof-form").addEventListener("submit", (event) => {
  event.preventDefault();
  applyAsOf();
});

$("#asof").addEventListener("change", applyAsOf);

readURL();
$("#asof").value = toInputValue(state.asOf);
renderExamples();
renderWatchlist();
if (!getToken()) {
  // The proxy may still inject a token; do not block the first read.
  setStatus("Same-origin deployments connect automatically. Local use reads a bearer token.");
}
if (state.entity) {
  showView(state.view);
} else {
  renderTodayEmpty();
  showView(state.view);
}

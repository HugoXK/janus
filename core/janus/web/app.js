import {
  panelChart,
  pointEvidence,
  priceSparkline,
  rotationChart,
  setChartLocale,
} from "./chart.js";
import { reliabilityChart } from "./chart-reliability.js";
import {
  LOCALE_KEY,
  THEME_KEY,
  detectLocale,
  formatDate,
  formatRange,
  formatStamp,
  isLocale,
  parseDate,
  translator,
} from "./i18n.js";

const $ = (selector, root = document) => root.querySelector(selector);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "href" && value.startsWith("#/") && !value.includes("?") && state.asOf) {
      node.setAttribute("href", value + "?as_of=" + encodeURIComponent(state.asOf));
    } else if (key === "dataset") Object.assign(node.dataset, value);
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

function readValue(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeValue(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* storage may be disabled; the session still works */
  }
}

/* The reader's language and theme are independent of the cut. The locale is
 * chosen from the browser on a first visit and then remembered; the theme is
 * already resolved by `theme.js` before the first paint. */
let locale = detectLocale(readValue(LOCALE_KEY), navigator.languages || navigator.language);
let t = translator(locale);
let theme = document.documentElement.dataset.theme === "dark" ? "dark" : "light";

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

const TIMELINE_PAGE = 40;
const ENTITIES_PAGE_SIZE = 50;
const LEDGER_PAGE_SIZE = 25;
const PANEL_POINTS_PAGE = 60;

const state = {
  watchlist: readJSON(STORE.watchlist, []),
  entity: null,
  asOf: null,
  view: "overview",
  overview: null,
  overviewAbort: null,
  overviewSample: false,
  entityData: null,
  entityKey: null,
  entityFilter: "all",
  timelineLimit: TIMELINE_PAGE,
  entityAbort: null,
  entities: null,
  entitiesKey: null,
  entitiesQuery: "",
  entitiesPinnedOnly: false,
  entitiesPage: 0,
  thesisId: null,
  thesisAbort: null,
  ledger: null,
  ledgerEntity: "all",
  ledgerQuery: "",
  ledgerPage: 0,
  panels: null,
  calibration: null,
  panelId: null,
  panelAbort: null,
  panelFixture: false,
  panelView: null,
  panelEntity: null,
  stockOptions: null,
  stockOptionsKey: null,
  searchIndex: null,
  searchKey: null,
};

/* ------------------------------------------------------------------ format */

function displayDate(value) {
  return formatDate(value, locale);
}

function displayStamp(value) {
  return formatStamp(value, locale);
}

function displayRange(from, to) {
  return formatRange(from, to, locale);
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

/* ------------------------------------------------------------ preferences */

function syncThemeControl() {
  const dark = theme === "dark";
  document.documentElement.dataset.theme = theme;
  const button = $("#theme-toggle");
  if (!button) return;
  button.setAttribute("aria-checked", String(dark));
  const glyph = button.querySelector("[data-theme-glyph]");
  if (glyph) glyph.textContent = dark ? "☀" : "☾";
  /* The visible word names the action; the accessible name names the switch. */
  const label = button.querySelector("[data-theme-label]");
  if (label) label.textContent = dark
    ? t("Light", "亮色")
    : t("Dark", "暗色");
}

/* Every static label carries both readings as data attributes. Replacing
 * `textContent` on a leaf is safe; the two filter labels wrap an input, so
 * their text lives in an inner span rather than on the label itself. */
function syncStaticText() {
  const zh = locale === "zh";
  document.documentElement.lang = zh ? "zh-CN" : "en";
  for (const node of document.querySelectorAll("[data-en]")) {
    const next = zh ? node.dataset.zh : node.dataset.en;
    if (next !== undefined) node.textContent = next;
  }
  for (const node of document.querySelectorAll("[data-en-placeholder]")) {
    node.placeholder = zh ? node.dataset.zhPlaceholder : node.dataset.enPlaceholder;
  }
  for (const node of document.querySelectorAll("[data-en-aria]")) {
    node.setAttribute("aria-label", zh ? node.dataset.zhAria : node.dataset.enAria);
  }
  for (const button of document.querySelectorAll("[data-locale-btn]")) {
    button.setAttribute("aria-pressed", String(button.dataset.localeBtn === locale));
  }
  syncThemeControl();
}

function renderCurrent() {
  if (state.view === "overview" && state.overview) renderOverview();
  else if (state.view === "entities" && state.entities) renderEntities();
  else if (state.view === "entity" && state.entityData) renderEntity();
  else if (state.view === "thesis" && state.ledger) {
    renderThesis(state.ledger.theses, state.ledger.forecasts);
  } else if (state.view === "ledger") renderLedger();
  else if (state.view === "panels" && state.panelView) {
    renderPanelIndex();
    renderPanel(state.panelView.id, state.panelView.payload, state.panelView.asOf);
  } else if (state.view === "calibration" && state.calibration) renderCalibration();
  else showView(state.view, { fromHash: true });
  setTabsNote();
}

function setLocale(next) {
  if (!isLocale(next) || next === locale) return;
  locale = next;
  t = translator(locale);
  writeValue(LOCALE_KEY, locale);
  setChartLocale(locale);
  syncStaticText();
  syncTitle();
  renderWatchlist();
  renderCurrent();
  refreshStatus();
}

function setTheme(next) {
  theme = next === "dark" ? "dark" : "light";
  writeValue(THEME_KEY, theme);
  syncThemeControl();
}

/* The reliability module carries no translator: the console hands it the
 * wording, and the module fills in the instant and the bucket values. */
function reliabilityLabels() {
  return {
    title: t("Reliability diagram at {asOf}", "可靠性图 · 时点 {asOf}"),
    description: t(
      "Stated probability against observed frequency at {asOf}. The diagonal is perfect calibration.",
      "横轴为陈述概率，纵轴为观测频率，时点 {asOf}。对角线表示完美校准。",
    ),
    empty: t(
      "No reliability buckets: a reliability diagram needs settled forecasts.",
      "没有可靠性分桶：可靠性图需要已结算的预测。",
    ),
    notMaterialized: t(
      "Not materialized: no settled forecasts at {asOf}",
      "未物化：时点 {asOf} 没有已结算预测。",
    ),
    point: t(
      "stated {predicted} · observed {observed} · n={count}",
      "陈述 {predicted} · 观测 {observed} · n={count}",
    ),
    stated: t("stated probability", "陈述概率"),
    observed: t("observed frequency", "观测频率"),
  };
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
  if (entries.length === 0) return t("empty", "空");
  return entries
    .map(([key, item]) => `${key} ${typeof item === "object" ? "…" : String(item)}`)
    .join(" · ");
}

function panelLabel(id) {
  return {
    market: t("market", "大盘"),
    sector: t("sector", "行业"),
    stock: t("stock", "个股"),
  }[id] || id;
}

function statusLabel(status) {
  return {
    active: t("active", "有效"),
    strengthened: t("strengthened", "增强"),
    weakened: t("weakened", "减弱"),
    broken: t("broken", "破裂"),
    closed: t("closed", "关闭"),
  }[status] || status;
}

function quadrantLabel(name) {
  return {
    leading: t("leading", "领先"),
    improving: t("improving", "改善"),
    weakening: t("weakening", "走弱"),
    lagging: t("lagging", "落后"),
  }[name] || name;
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
    throw new ApiError(t("The ledger needs a bearer token.", "账本需要持有者令牌。"), 401);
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
          : t(`Request failed (${response.status})`, `请求失败（${response.status}）`);
    throw new ApiError(message, response.status, payload);
  }
  return payload;
}

/* ------------------------------------------------------------------ status */

const statusNode = $("#status");

function renderStatus(text, options) {
  clear(statusNode);
  statusNode.dataset.error = options.error ? "true" : "false";
  if (!text) return;
  statusNode.append(document.createTextNode(text));
  if (options.retry) {
    statusNode.append(
      document.createTextNode(" · "),
      el("button", { type: "button", text: t("Retry", "重试"), onclick: options.retry }),
    );
  }
}

/* A status is remembered as a builder, not as a finished sentence, so a
 * language change redraws the same reading instead of leaving English text on
 * a Chinese page. */
let lastStatus = null;

function setStatus(text, options = {}) {
  lastStatus = { build: typeof text === "function" ? text : () => text, options };
  renderStatus(lastStatus.build(), options);
}

function refreshStatus() {
  if (lastStatus) renderStatus(lastStatus.build(), lastStatus.options);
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
  document.body.classList.remove("locked");
  setAccessOpen(false);
  setStatus(() => t("Token stored for this tab.", "令牌已保存在当前标签页。"));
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
  setStatus(() => t("Token cleared from this browser.", "已从本浏览器清除令牌。"));
});

/* ------------------------------------------------------------------ watchlist */

const chips = $("#chips");
$("#watch-toggle").addEventListener("click", (event) => {
  const watch = $("#watch");
  watch.hidden = !watch.hidden;
  event.currentTarget.setAttribute("aria-expanded", String(!watch.hidden));
  if (!watch.hidden) $("#entity-input").focus();
});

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
        "aria-label": t(`Remove ${entity}`, `移除 ${entity}`),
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
  if (route.panelId && route.panelId !== state.panelId) state.panelFixture = false;
  state.panelId = route.panelId || state.panelId;
  state.asOf = route.asOf || null;
  state.overviewSample = false;
  $("#asof").value = toInputValue(state.asOf);
  setTabsNote();
}

function setTabsNote(text = null) {
  const note = $("#tabs-note");
  if (!note) return;
  const cut = displayStamp(selectedAsOf());
  note.textContent = text || t(`Read-only · cut ${cut}`, `只读 · 时点 ${cut}`);
}

window.addEventListener("hashchange", () => {
  if (syncing) return;
  const previous = state.asOf;
  readURL();
  resetEntityWindow();
  if (previous !== state.asOf) clearCuts();
  renderWatchlist();
  showView(state.view, { fromHash: true });
});

/* ------------------------------------------------------------------ shared */

function breadcrumb(items) {
  const nav = el("nav", { class: "crumbs", "aria-label": t("Breadcrumb", "路径") });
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

/* One page control for the read views that can outgrow a screen. It only
 * moves the rendered window: sorting, filtering and the counts stay the same. */
function pager({ page, size, total, onPage, label }) {
  const pages = Math.max(1, Math.ceil(total / size));
  const current = Math.min(Math.max(page, 0), pages - 1);
  const start = current * size;
  const end = Math.min(total, start + size);
  return el("nav", { class: "pager", "aria-label": label || t("Pagination", "分页") },
    el("button", {
      type: "button",
      class: "button quiet",
      text: t("← Previous", "← 上一页"),
      disabled: current <= 0,
      onclick: () => onPage(current - 1),
    }),
    el("span", {
      class: "pager-status",
      text: t(
        `${start + 1}–${end} of ${total} · page ${current + 1}/${pages}`,
        `${start + 1}–${end} 共 ${total} 条 · 第 ${current + 1}/${pages} 页`,
      ),
    }),
    el("button", {
      type: "button",
      class: "button quiet",
      text: t("Next →", "下一页 →"),
      disabled: current >= pages - 1,
      onclick: () => onPage(current + 1),
    }),
  );
}

/* ------------------------------------------------------------------ entity */

function resetEntityWindow() {
  state.entityFilter = "all";
  state.timelineLimit = TIMELINE_PAGE;
}

function openEntity(entity) {
  state.entity = String(entity || "").toUpperCase();
  state.entityData = null;
  state.entityKey = null;
  resetEntityWindow();
  state.view = "entity";
  renderWatchlist();
  syncURL();
  showView("entity");
}

function observationTitle(observation, entity) {
  const value = observation.value || {};
  if (value.title) return value.title;
  if (typeof value.close === "number") return t(`Close ${valueText(value.close)}`, `收盘 ${valueText(value.close)}`);
  return `${observation.kind} · ${entity}`;
}

function observationSummary(observation) {
  const value = observation.value || {};
  const entries = Object.entries(value).filter(([key]) => key !== "title");
  if (entries.length === 0) return t("No fields recorded.", "没有记录字段。");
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
  if (state.entityKey !== key) resetEntityWindow();
  if (state.entityAbort) state.entityAbort.abort();
  const controller = new AbortController();
  state.entityAbort = controller;

  const body = clear($("#entity-body"));
  body.append(skeleton(t(`Reading ${state.entity} at ${displayStamp(selectedAsOf())}…`, `正在读取 ${state.entity} · 时点 ${displayStamp(selectedAsOf())}…`), 4));
  setStatus(() => t(`Reading ${state.entity}…`, `正在读取 ${state.entity}…`));

  const cut = state.asOf ? `&as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
  try {
    const [snapshot, brief, narration] = await Promise.all([
      api(`/api/snapshot?entity_id=${encodeURIComponent(state.entity)}${cut}`, { signal: controller.signal }),
      api(`/api/brief?entity_id=${encodeURIComponent(state.entity)}${cut}&limit=20`, { signal: controller.signal }),
      api(
        `/api/narrate?entity_id=${encodeURIComponent(state.entity)}&benchmark=SPY${cut}`,
        { signal: controller.signal },
      ).catch(() => null),
    ]);
    state.entityData = { snapshot, brief, narration };
    state.entityKey = key;    renderEntity();
    const visibleTheses = (brief.theses || []).filter((item) => item.entity_id === state.entity).length;
    const visibleRows = snapshot.count ?? snapshot.observations.length;
    setStatus(
      () =>
        t(
          `${state.entity} · ${visibleRows} observations · ${visibleTheses} theses at ${displayStamp(snapshot.as_of)}`,
          `${state.entity} · ${visibleRows} 条观察 · ${visibleTheses} 条信念 · 时点 ${displayStamp(snapshot.as_of)}`,
        ),
    );
  } catch (error) {
    if (error.name === "AbortError") return;
    clear(body).append(
      emptyCard(
        t(`Could not read ${state.entity}`, `无法读取 ${state.entity}`),
        error.message,
        el("button", { type: "button", class: "button", text: t("Retry", "重试"), onclick: () => loadEntity({ force: true }) }),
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
      el("span", { class: "tag", dataset: { status: thesis.status }, text: statusLabel(thesis.status) }),
      el("span", { text: thesis.horizon }),
      el("span", { text: t(`${related.length} ${related.length === 1 ? "probability" : "probabilities"}`, `${related.length} 个概率`) }),
    ),
  );
  if (thesis.falsifiers?.length) {
    item.append(el("p", { class: "rail-note", text: t(`Falsifier: ${thesis.falsifiers[0]}`, `反证条件：${thesis.falsifiers[0]}`) }));
  }
  return item;
}

function forecastTable(forecasts) {
  if (forecasts.length === 0) {
    return el("p", { class: "page-note", text: t("No probability is attached to this belief at the cut.", "此时点这条信念没有附带概率。") });
  }
  const table = el("table", { class: "data-table" });
  table.append(
    el("thead", {}, el("tr", {},
      el("th", { text: t("target", "目标") }),
      el("th", { text: t("horizon", "期限") }),
      el("th", { class: "num", text: t("prob", "概率") }),
      el("th", { text: t("state", "状态") }),
      el("th", { text: t("as of", "时点") }),
    )),
  );
  const tbody = el("tbody");
  for (const forecast of [...forecasts].sort((a, b) => String(b.as_of).localeCompare(String(a.as_of)))) {
    tbody.append(el("tr", {},
      el("td", { text: forecast.target }),
      el("td", { text: forecast.horizon }),
      el("td", { class: "num", text: forecast.probability === null ? "—" : forecast.probability.toFixed(2) }),
      el("td", {}, forecast.settled_at
        ? el("span", { class: "tag", dataset: { status: "closed" }, text: t("settled", "已结算") })
        : el("span", { class: "tag", dataset: { status: "active" }, text: t("open", "未结算") })),
      el("td", { text: displayDate(forecast.as_of) }),
    ));
  }
  table.append(tbody);
  return el("div", { class: "table-scroll" }, table);
}

function readoutSectionLabel(section) {
  const key = String(section || "").toLowerCase();
  if (key === "regime") return t("Regime", "市场状态");
  if (key === "breadth") return t("Breadth", "广度");
  if (key === "watchlist changes") return t("Watchlist changes", "关注变化");
  if (key === "thesis alerts") return t("Thesis alerts", "信念提醒");
  return section;
}

function readoutMetric(label, value, note) {
  return el("div", {},
    el("dt", { text: label }),
    el("dd", { text: value }),
    note ? el("small", { text: note }) : null,
  );
}

/* The brief's text is the contract; these blocks are a reading of the same
 * values. Each renderer only uses fields the server already put on the fact,
 * and any unknown shape falls back to the cited sentence. */
function readoutRegime(values) {
  const block = el("div", { class: "readout-regime", dataset: { regime: String(values.regime || "") } });
  const trendWindow = values.trend_window ?? 200;
  const volatilityWindow = values.volatility_window ?? 20;
  block.append(
    el("div", { class: "readout-regime-head" },
      el("span", { class: "kicker", text: t("rule-based label", "规则标签") }),
      el("strong", { class: "regime-badge", text: String(values.regime || "—") }),
    ),
    el("dl", { class: "readout-metrics" },
      readoutMetric(
        t("volatility", "波动率"),
        num(values.volatility, 3),
        t(`${volatilityWindow}-day realized`, `${volatilityWindow} 日已实现`),
      ),
      readoutMetric(
        t("trend", "趋势"),
        num(values.trend, 3),
        t(`${trendWindow}-day`, `${trendWindow} 日`),
      ),
      readoutMetric(
        t("breadth", "广度"),
        pct(values.breadth),
        t("above long MA", "高于长期均线"),
      ),
      readoutMetric(
        t("benchmark", "基准"),
        String(values.benchmark || "—"),
        t("price history", "价格历史"),
      ),
    ),
  );
  return block;
}

function readoutBreadth(values) {
  const covered = Number(values.covered) || 0;
  const above = Number(values.above) || 0;
  const missing = Number(values.missing) || 0;
  const window = values.window ?? 200;
  const value = typeof values.value === "number"
    ? values.value
    : covered
      ? above / covered
      : null;
  const detail = t(
    `${above} of ${covered} watchlist entities above their ${window}-day MA${missing ? ` · ${missing} without enough closes` : ""}`,
    `${covered} 个关注实体中 ${above} 个高于 ${window} 日均线${missing ? ` · ${missing} 个收盘不足` : ""}`,
  );
  return el("div", { class: "readout-breadth" },
    el("div", { class: "readout-meter" },
      el("progress", {
        max: "100",
        value: (Math.max(0, value ?? 0) * 100).toFixed(1),
        "aria-label": detail,
      }),
      el("strong", { text: value === null ? "—" : pct(value) }),
    ),
    el("p", { class: "chart-caption", text: detail }),
  );
}

function readoutChange(values) {
  const entity = String(values.entity_id || "");
  const days = Number(values.days) || 7;
  const count = Number(values.count) || 0;
  const block = el("div", { class: "readout-change" },
    el("div", { class: "readout-change-head" },
      entity
        ? el("a", { class: "readout-entity", href: `#/entity/${encodeURIComponent(entity)}`, text: entity })
        : el("span", { class: "readout-entity", text: "—" }),
      el("span", {
        class: "readout-change-meta",
        text: t(`${count} observations in the last ${days} days`, `近 ${days} 天 ${count} 条观察`),
      }),
    ),
  );
  const facts = el("div", { class: "readout-change-facts" });
  const kinds = values.kinds && typeof values.kinds === "object" ? Object.entries(values.kinds) : [];
  for (const [kind, amount] of kinds) {
    facts.append(el("span", { class: "readout-chip", text: `${kind} ${amount}` }));
  }
  if (typeof values.close === "number") {
    facts.append(el("span", { class: "readout-chip", text: t(`close ${valueText(values.close)}`, `收盘 ${valueText(values.close)}`) }));
  }
  if (typeof values.change_pct === "number") {
    facts.append(
      el("span", {
        class: "readout-chip",
        dataset: { direction: values.change_pct >= 0 ? "up" : "down" },
        text: `${values.change_pct >= 0 ? "+" : ""}${values.change_pct.toFixed(2)}% ${days}d`,
      }),
    );
  }
  if (facts.childElementCount > 0) block.append(facts);
  return block;
}

/* An empty section is still a reading. Name what is missing, at which cut,
 * and where the record lives; an unknown reason returns null so the cited
 * sentence stays the fallback. */
function readoutInsufficient(values, item) {
  const subject = String(values.subject || "");
  const reason = String(values.reason || "");
  // A sentence carries its cut as an ``as_of:`` marker; the fact carries it as
  // ``as_of``. Read either, so the empty state never prints a bare em dash.
  const marker = (Array.isArray(item?.citations) ? item.citations : []).find((citation) =>
    String(citation).startsWith("as_of:"),
  );
  const cut = displayStamp(item?.as_of || (marker ? String(marker).slice("as_of:".length) : ""));
  let title = "";
  let body = "";
  let href = "";
  let cta = "";
  if (reason === "no_open_thesis") {
    const recorded = Number(values.recorded);
    if (Number.isFinite(recorded) && recorded > 0) {
      // There is a record, it is just closed. Saying "no belief" would erase
      // it; the empty state points at the beliefs that do exist.
      title = t("Beliefs recorded, none open at this cut", "已记录信念，但此时点没有有效的");
      body = t(
        `${recorded} ${recorded === 1 ? "belief is" : "beliefs are"} stored for the covered entities at ${cut}, but ${recorded === 1 ? "it is not" : "none are"} in an alerting state. The ledger still keeps ${recorded === 1 ? "it" : "them"}.`,
        `${cut} 为覆盖实体存有 ${recorded} 条信念，但${recorded === 1 ? "它不处于" : "它们都不处于"}提醒状态。账本仍保留${recorded === 1 ? "这条记录" : "这些记录"}。`,
      );
    } else {
      title = t("No belief to alert at this cut", "此时点没有可提醒的信念");
      body = t(
        `A belief is listed only when one is stored for the covered entities and visible at ${cut}. Observations alone are not beliefs.`,
        `只有当信念已存储、属于本次覆盖的实体、且在 ${cut} 可见时才会列出。观察本身不构成信念。`,
      );
    }
    href = "#/ledger";
    cta = t("Open the ledger →", "打开账本 →");
  } else if (reason === "no_watchlist") {
    title = t("No watchlist at this cut", "此时点没有关注列表");
    body = t(
      "Set [data] watchlist or pass --watchlist to read this section.",
      "在配置中写入 [data] watchlist，或传入 --watchlist 才能读取此节。",
    );
  } else if (reason === "history_short" && subject === "regime") {
    const window = values.window ?? 200;
    title = t("Not enough price history for the regime", "状态读数缺少足够的价格历史");
    body = t(
      `${values.benchmark || "the benchmark"} has ${values.observations ?? 0} stored closes at this cut; the trend needs ${window}.`,
      `${values.benchmark || "基准"} 在此刻存有 ${values.observations ?? 0} 条收盘，趋势计算需要 ${window} 条。`,
    );
  } else if (reason === "history_short" && subject === "breadth") {
    const window = values.window ?? 200;
    title = t("Not enough price history for breadth", "广度读数缺少足够的价格历史");
    body = t(
      `${values.checked ?? 0} watchlist entities checked at this cut; each needs ${window} daily closes.`,
      `此时点检查了 ${values.checked ?? 0} 个关注实体；每个都需要 ${window} 个日收盘。`,
    );
  } else if (reason === "no_recent") {
    const days = values.days ?? 7;
    title = t("No stored observations in the window", "窗口内没有已存储的观察");
    body = t(
      `The ${days} days ending at ${cut} have no rows for the watchlist.`,
      `截至 ${cut} 的前 ${days} 天里，关注列表没有已存储的记录。`,
    );
  } else {
    return null;
  }
  const block = el("div", { class: "readout-empty" },
    el("strong", { class: "readout-empty-title", text: title }),
    el("p", { class: "readout-empty-copy", text: body }),
  );
  if (href) block.append(el("a", { class: "text-link", href, text: cta }));
  return block;
}

function readoutThesis(values) {
  const statement = String(values.statement || "");
  const block = el("div", { class: "readout-thesis" },
    el("p", { class: "readout-thesis-statement" },
      values.thesis_id
        ? el("a", { href: `#/thesis/${encodeURIComponent(values.thesis_id)}`, text: statement })
        : statement,
    ),
    el("div", { class: "readout-change-facts" },
      values.entity_id ? el("span", { class: "readout-chip", text: values.entity_id }) : null,
      values.horizon ? el("span", { class: "readout-chip", text: values.horizon }) : null,
      values.status
        ? el("span", { class: "tag", dataset: { status: values.status }, text: statusLabel(values.status) })
        : null,
      values.created_at
        ? el("span", { class: "readout-chip", text: t(`written ${displayDate(values.created_at)}`, `写于 ${displayDate(values.created_at)}`) })
        : null,
    ),
  );
  if (Array.isArray(values.probabilities) && values.probabilities.length) {
    const total = Number(values.probabilities_total) || values.probabilities.length;
    const probs = el("div", { class: "readout-change-facts readout-probs" },
      el("span", { class: "kicker", text: t("recorded probabilities", "记录的概率") }),
      ...values.probabilities.map((prediction) => el("span", {
        class: "readout-chip",
        text: `${prediction.target} ${prediction.probability === null || prediction.probability === undefined ? "—" : Number(prediction.probability).toFixed(2)} · ${prediction.horizon}`,
      })),
      total > values.probabilities.length
        ? el("span", { class: "readout-chip", text: t(`+${total - values.probabilities.length} more`, `另 ${total - values.probabilities.length} 个`) })
        : null,
    );
    block.append(probs);
  }
  if (values.falsifier) {
    const count = Number(values.falsifier_count) || 1;
    block.append(
      el("p", { class: "readout-falsifier" },
        el("span", { class: "readout-falsifier-label", text: t("what would change my mind", "什么会改变判断") }),
        values.falsifier,
        count > 1
          ? el("span", { class: "readout-chip", text: t(`+${count - 1} more`, `另 ${count - 1} 条`) })
          : null,
      ),
    );
  }
  return block;
}

function readoutBlock(values, item = null) {
  if (!values || typeof values !== "object") return null;
  if (values.kind === "regime") return readoutRegime(values);
  if (values.kind === "breadth") return readoutBreadth(values);
  if (values.kind === "entity_change") return readoutChange(values);
  if (values.kind === "thesis") return readoutThesis(values);
  if (values.kind === "insufficient") return readoutInsufficient(values, item);
  return null;
}

function entityNarrationCard(narration) {
  const sentences = Array.isArray(narration?.sentences) ? narration.sentences : [];
  if (sentences.length === 0) return null;
  // The template copies the fact with its provenance bracket. The chips below
  // already name those citations, so the duplicate bracket is removed from the
  // prose; the sentence still carries every citation.
  const prose = (text) =>
    String(text || "").replace(/\s*\[source=[^\]]*\]\s*$/, "").trim();
  const sheet = card(
    t("Read-out", "叙述"),
    t("Offline template · every sentence cites a stored fact", "离线模板 · 每句都引用已存储事实"),
  );
  const groups = new Map();
  for (const sentence of sentences) {
    const key = sentence.section || "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(sentence);
  }
  for (const [section, items] of groups) {
    if (section) sheet.append(el("p", { class: "kicker", text: readoutSectionLabel(section) }));
    const list = el("ul", { class: "narration-list" });
    for (const item of items) {
      const citations = Array.isArray(item.citations) ? item.citations : [];
      const view = readoutBlock(item.values, item);
      list.append(
        el("li", {},
          view || el("p", { class: "narration-text", text: prose(item.text) }),
          el("p", { class: "narration-cites" },
            ...citations.map((citation) => el("code", { text: String(citation) })),
          ),
        ),
      );
    }
    sheet.append(list);
  }
  const coverage = Number(narration.coverage);
  sheet.append(
    el("p", { class: "chart-caption" },
      el("span", {
        text: t(
          `coverage ${Number.isFinite(coverage) ? coverage.toFixed(2) : "—"}`,
          `覆盖率 ${Number.isFinite(coverage) ? coverage.toFixed(2) : "—"}`,
        ),
      }),
      el("span", { text: t(`provider ${narration.provider || "template"}`, `provider ${narration.provider || "template"}`) }),
      el("span", { text: t("read-only", "只读") }),
    ),
  );
  return sheet;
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
      text: pinned ? t("Unpin", "取消关注") : t("Pin to watchlist", "加入关注列表"),
      "aria-pressed": pinned ? "true" : "false",
      onclick: () => (pinned ? removeEntity(entity) : addEntity(entity)),
    }),
    el("button", {
      type: "button",
      class: "button quiet",
      text: t("Open in ledger", "在账本中打开"),
      onclick: () => {
        state.ledgerEntity = entity;
        state.ledgerQuery = "";
        state.ledgerPage = 0;
        showView("ledger");
      },
    }),
  );

  body.append(
    pageHeading({
      kicker: t("Entity record", "实体档案"),
      title: entity,
      sub: t("Observations, beliefs and probabilities that were visible at one instant. Counts are the rows stored at this cut, not a live feed.", "某个时点上可见的观察、信念与概率。计数是此刻存储的行，而不是实时行情。"),
      actions,
      crumbs: breadcrumb([
        { label: t("The desk", "研究台"), href: "#/desk" },
        { label: t("Entities", "实体"), href: "#/entities" },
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
  const readCount = typeof snapshot.count === "number" ? snapshot.count : observations.length;
  const totalCount = typeof snapshot.total_at_as_of === "number" ? snapshot.total_at_as_of : observations.length;
  const truncated = Boolean(snapshot.truncated) && totalCount > readCount;
  const settled = forecasts.filter((forecast) => forecast.settled_at).length;
  const sources = [...new Set(observations.map((row) => row.source).filter(Boolean))].sort();
  const kinds = [...new Set(observations.map((row) => row.kind).filter(Boolean))].sort();
  const openTheses = theses.filter((thesis) => ["active", "strengthened", "weakened"].includes(thesis.status));

  const metrics = el("div", { class: "metric-row" });
  metrics.append(
    metric(
      t("last close", "最近收盘"),
      last ? valueText(last.value.close) : "—",
      change === null
        ? t("no two price rows at this cut", "此时点没有两条价格记录")
        : truncated
          ? t(`${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)}% over ${priceRows.length} price rows in the newest ${readCount} of ${totalCount} observations`, `${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)}% · 最近读取的 ${readCount} 条观察中有 ${priceRows.length} 条价格记录（共 ${totalCount} 条）`)
          : t(`${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)}% over ${priceRows.length} stored rows`, `${change >= 0 ? "+" : ""}${(change * 100).toFixed(1)}% · 基于 ${priceRows.length} 条存储记录`),
      change === null ? null : change >= 0 ? "teal" : "amber",
    ),
    metric(t("observations", "观察"), String(totalCount), truncated ? t(`truncated at the read ceiling · ${readCount} read`, `在读取上限处截断 · 已读取 ${readCount} 条`) : t("stored rows visible here", "此处可见的存储行")),
    metric(t("beliefs", "信念"), String(theses.length), t(`${openTheses.length} still open`, `${openTheses.length} 条仍有效`)),
    metric(t("probabilities", "概率"), String(forecasts.length), t(`${settled} settled`, `${settled} 条已结算`)),
    metric(t("window", "时间窗"), first && last ? displayRange(first.published_at, last.published_at) : "—", truncated ? t(`newest ${readCount} of ${totalCount}`, `最近 ${readCount} 条，共 ${totalCount} 条`) : t("publication window", "发布窗口")),
  );
  body.append(metrics);

  const grid = el("div", { class: "entity-grid" });
  const main = el("div", { class: "entity-main" });

  const readout = entityNarrationCard(data.narration);
  if (readout) main.append(readout);

  if (priceRows.length >= 2) {
    const spark = priceSparkline(priceRows.map((row) => ({ at: row.published_at, value: row.value.close })));
    const priceCard = card(t("Observed price path", "观察到的价格路径"), t("Stored, not quoted", "存储值，非报价"));
    if (spark.state === "ok") {
      const canvas = el("div", { class: "chart-canvas spark-canvas" });
      canvas.innerHTML = spark.svg;
      priceCard.append(
        canvas,
        el("p", { class: "chart-caption" },
          el("span", { text: t(`${spark.points} stored observations`, `${spark.points} 条存储观察`) }),
          el("span", { text: `${displayDate(spark.from)} → ${displayDate(spark.to)}` }),
          el("span", { text: t(`sources ${sources.join(", ") || "—"}`, `来源 ${sources.join(", ") || "—"}`) }),
        ),
      );
      if (truncated) {
        priceCard.append(
          el("p", { class: "page-note", text: t(`The read ceiling returned the newest ${readCount} of ${totalCount} observations. The earlier ${totalCount - readCount} are not in this chart, so the change and the window describe only this slice.`, `读取上限只返回了最近 ${readCount} 条观察（共 ${totalCount} 条）。更早的 ${totalCount - readCount} 条不在本图中，涨跌幅与时间窗只描述这段切片。`) }),
        );
      }
    } else {
      priceCard.append(el("p", { class: "empty", text: spark.message }));
    }
    main.append(priceCard);
  }

  const filters = el("div", { class: "segmented", role: "group", "aria-label": t("Timeline filter", "时间线筛选") });
  const countLabel = (read, total) => (truncated && total !== read ? `${read}/${total}` : String(read));
  for (const [key, label, count] of [
    ["all", t("All", "全部"), countLabel(observations.length + theses.length, totalCount + theses.length)],
    ["observation", t("Observations", "观察"), countLabel(observations.length, totalCount)],
    ["belief", t("Beliefs", "信念"), countLabel(theses.length, theses.length)],
  ]) {
    filters.append(
      el("button", {
        type: "button",
        text: `${label} ${count}`,
        "aria-pressed": state.entityFilter === key ? "true" : "false",
        onclick: () => {
          state.entityFilter = key;
          state.timelineLimit = TIMELINE_PAGE;
          renderEntity();
        },
      }),
    );
  }

  const timeline = card(
    t("Timeline", "时间线"),
    truncated ? t(`newest ${readCount} of ${totalCount} at this cut`, `此时点最近 ${readCount} 条，共 ${totalCount} 条`) : t("One record, newest first", "同一档案，最新在前"),
    filters,
  );
  if (truncated) {
    timeline.append(
      el("p", { class: "page-note", text: t(`The counts show fetched/total for the returned slice. The earlier ${totalCount - readCount} observations are outside the read ceiling and are not in this response.`, `计数显示取回数/总数。更早的 ${totalCount - readCount} 条观察在读取上限之外，不在本次响应中。`) }),
    );
  }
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
      el("p", { class: "page-note", text: t("Nothing in this slice at the cut. The page stays empty rather than inferring an event.", "此时点这一分类没有记录。页面保持为空，不推断事件。") }),
    );
  } else {
    const list = el("ol", { class: "timeline" });
    const shown = items.slice(0, state.timelineLimit);
    for (const item of shown) {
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
            el("span", { text: t(`source ${observation.source || "—"}`, `来源 ${observation.source || "—"}`) }),
            el("span", { text: t(`confidence ${pct(observation.confidence)}`, `置信度 ${pct(observation.confidence)}`) }),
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
            el("span", { class: "kind", text: t("belief", "信念") }),
            el("span", { class: "tag", dataset: { status: thesis.status }, text: statusLabel(thesis.status) }),
            el("span", { text: t(`horizon ${thesis.horizon}`, `期限 ${thesis.horizon}`) }),
          ),
          el("h3", {}, el("a", { href: `#/thesis/${encodeURIComponent(thesis.id)}`, text: thesis.statement })),
        );
        if (thesis.falsifiers?.length) {
          box.append(el("p", { class: "falsifier" },
            el("span", { text: t("what would change my mind", "什么会改变判断") }),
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
    if (items.length > shown.length) {
      const remaining = items.length - shown.length;
      timeline.append(
        el("button", {
          type: "button",
          class: "button quiet timeline-more",
          text: t(`Show older (${remaining} more)`, `更早的记录（还有 ${remaining} 条）`),
          onclick: () => {
            state.timelineLimit += TIMELINE_PAGE;
            renderEntity();
          },
        }),
      );
    } else {
      timeline.append(
        el("p", { class: "page-note", text: truncated ? t(`Showing all ${items.length} fetched items.`, `已展示取回的全部 ${items.length} 条。`) : t(`Showing all ${items.length} items.`, `已展示全部 ${items.length} 条。`) }),
      );
    }
  }
  main.append(timeline);
  grid.append(main);

  const rail = el("aside", { class: "entity-rail" });
  const beliefCard = card(t("Beliefs", "信念"), t("Recorded at this cut", "此刻记录"));
  if (theses.length === 0) {
    beliefCard.append(
      el("p", { class: "page-note", text: t("No belief was recorded for this entity at the cut. Observations alone are not a thesis.", "此时点该实体没有记录信念。只有观察不构成信念。") }),
      el("a", { class: "text-link", href: "#/ledger", text: t("Read the ledger →", "查看账本 →") }),
    );
  } else {
    const list = el("ol", { class: "rail-list" });
    for (const thesis of [...theses].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))) {
      list.append(entityThesisItem(thesis, forecasts, entity));
    }
    beliefCard.append(list);
  }
  rail.append(beliefCard);

  const forecastCard = card(t("Forecast book", "预测簿"), t("Recorded probabilities", "记录的概率"));
  forecastCard.append(forecastTable(forecasts));
  rail.append(forecastCard);

  const provenance = card(t("Coverage", "覆盖"), t("What this page read", "本页读取了什么"));
  provenance.append(
    el("dl", { class: "provenance" },
      el("div", {}, el("dt", { text: t("cut", "时点") }), el("dd", { text: displayStamp(snapshot.as_of) })),
      el("div", {}, el("dt", { text: t("kinds", "类型") }), el("dd", { text: kinds.join(", ") || "—" })),
      el("div", {}, el("dt", { text: t("sources", "来源") }), el("dd", { text: sources.join(", ") || "—" })),
      el("div", {}, el("dt", { text: t("snapshot", "快照") }),
        el("dd", {}, el("code", { title: snapshot.snapshot_hash || "", text: (snapshot.snapshot_hash || "—").slice(0, 16) }))),
      el("div", {}, el("dt", { text: t("rows", "行数") }),
        el("dd", { text: t(`${snapshot.count ?? observations.length} of ${snapshot.total_at_as_of ?? observations.length}${snapshot.truncated ? " · truncated" : ""}`, `${snapshot.count ?? observations.length} / ${snapshot.total_at_as_of ?? observations.length}${snapshot.truncated ? " · 已截断" : ""}`) })),
    ),
    el("p", { class: "page-note", text: t("No quote provider is queried on this page. Every value above is a stored row read at the masthead instant.", "本页不查询任何报价源。上面的每个值都是在页首时点读取的存储行。") }),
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
  body.append(skeleton(t(`Reading coverage at ${displayStamp(selectedAsOf())}…`, `正在读取覆盖 · 时点 ${displayStamp(selectedAsOf())}…`), 4));
  setStatus(() => t("Reading entity coverage…", "正在读取实体覆盖…"));
  try {
    const payload = await api(`/api/entities?${asOfParam(state.asOf ? toApiValue(state.asOf) : null)}`);
    state.entities = payload;
    state.entitiesKey = key;
    state.entitiesPage = 0;
    renderEntities();
    const rows = payload.entities || [];
    setStatus(() => t(`${rows.length} entities with a record at ${displayStamp(payload.as_of)}`, `${rows.length} 个实体有记录 · 时点 ${displayStamp(payload.as_of)}`));
  } catch (error) {
    clear(body).append(
      emptyCard(
        t("Could not read coverage", "无法读取覆盖"),
        error.message,
        el("button", { type: "button", class: "button", text: t("Retry", "重试"), onclick: () => loadEntities({ force: true }) }),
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
  const pageCount = Math.max(1, Math.ceil(filtered.length / ENTITIES_PAGE_SIZE));
  state.entitiesPage = Math.min(Math.max(state.entitiesPage, 0), pageCount - 1);
  const pageStart = state.entitiesPage * ENTITIES_PAGE_SIZE;
  const pageRows = filtered.slice(pageStart, pageStart + ENTITIES_PAGE_SIZE);

  const aside = el("dl", { class: "heading-stats" },
    el("div", {}, el("dt", { text: t("entities", "实体") }), el("dd", { text: String(rows.length) })),
    el("div", {}, el("dt", { text: t("observations", "观察") }), el("dd", { text: String(totalObservations) })),
    el("div", {}, el("dt", { text: t("beliefs", "信念") }), el("dd", { text: String(totalTheses) })),
    el("div", {}, el("dt", { text: t("probabilities", "概率") }), el("dd", { text: String(totalForecasts) })),
  );
  body.append(
    pageHeading({
      kicker: t("Coverage at this cut", "此刻覆盖"),
      title: t("Entities", "实体"),
      sub: t("Every entity with a stored observation, a recorded belief, or both. Pin the ones you return to; the watchlist stays in this browser.", "所有拥有已存储观察、已记录信念或两者兼有的实体。把常看的实体加入关注；关注列表仅保存在本浏览器。"),
      actions: aside,
    }),
  );

  const bar = el("div", { class: "filter-bar" });
  const search = el("input", {
    type: "search",
    placeholder: t("entity id", "实体代码"),
    "aria-label": t("Filter entity id", "按实体代码筛选"),
    autocomplete: "off",
    spellcheck: "false",
    value: state.entitiesQuery,
    oninput: (event) => {
      state.entitiesQuery = event.target.value;
      state.entitiesPage = 0;
      renderEntities();
      const next = $("#entities-body input[type=search]");
      if (next) {
        next.focus();
        next.setSelectionRange(next.value.length, next.value.length);
      }
    },
  });
  bar.append(
    el("label", { class: "filter grow" }, t("Filter", "筛选"), search),
    el("button", {
      type: "button",
      class: "filter-button",
      text: t(`Pinned ${state.watchlist.length}`, `已关注 ${state.watchlist.length}`),
      "aria-pressed": pinnedOnly ? "true" : "false",
      onclick: () => {
        state.entitiesPinnedOnly = !state.entitiesPinnedOnly;
        state.entitiesPage = 0;
        renderEntities();
      },
    }),
    el("span", { class: "filter-count", text: t(`${filtered.length} of ${rows.length}`, `${filtered.length} / ${rows.length}`) }),
  );
  body.append(bar);

  if (rows.length === 0) {
    body.append(
      emptyCard(
        t("No records at this cut", "此时点没有记录"),
        t("No observation or thesis is visible at the masthead instant. Move the cut forward, or ingest a row.", "页首时点上没有可见的观察或信念。把时点向后移，或先写入一行。"),
        el("button", { type: "button", class: "button", text: t("Reset to now", "重置为现在"), onclick: () => setAsOfNow() }),
      ),
    );
    return;
  }
  if (filtered.length === 0) {
    body.append(el("p", { class: "empty", text: t("No entity matches this filter. The list is not padded with placeholder rows.", "没有实体匹配此筛选。列表不会用占位行填充。") }));
    return;
  }

  const table = el("table", { class: "data-table entity-table" });
  table.append(
    el("thead", {}, el("tr", {},
      el("th", { text: t("entity", "实体") }),
      el("th", { class: "num", text: t("obs", "观察") }),
      el("th", { class: "num", text: t("beliefs", "信念") }),
      el("th", { class: "num", text: t("probs", "概率") }),
      el("th", { class: "num", text: t("settled", "已结算") }),
      el("th", { text: t("last entry", "最近记录") }),
      el("th", { text: "" }),
    )),
  );
  const tbody = el("tbody");
  for (const row of pageRows) {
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
            : el("span", { class: "muted", text: t("beliefs only", "仅信念") }),
        ),
        el("td", { class: "row-actions" },
          el("button", {
            type: "button",
            class: "pin-button",
            text: pinned ? t("Unpin", "取消") : t("Pin", "关注"),
            "aria-label": t(`${pinned ? "Unpin" : "Pin"} ${row.entity_id}`, `${pinned ? "取消关注" : "关注"} ${row.entity_id}`),
            onclick: () => (pinned ? removeEntity(row.entity_id) : addEntity(row.entity_id)),
          }),
        ),
      ),
    );
  }
  table.append(tbody);
  body.append(el("div", { class: "table-scroll" }, table));
  if (filtered.length > ENTITIES_PAGE_SIZE) {
    body.append(pager({
      page: state.entitiesPage,
      size: ENTITIES_PAGE_SIZE,
      total: filtered.length,
      label: t("Entity pages", "实体分页"),
      onPage: (page) => {
        state.entitiesPage = page;
        renderEntities();
      },
    }));
  }
}

/* ------------------------------------------------------------------ thesis */

async function loadThesis({ force = false } = {}) {
  if (!state.thesisId) {
    showView("ledger");
    return;
  }
  const body = clear($("#thesis-body"));
  body.append(skeleton(t("Reading the belief…", "正在读取信念…"), 4));
  if (state.thesisAbort) state.thesisAbort.abort();
  const controller = new AbortController();
  state.thesisAbort = controller;
  try {
    const cut = state.asOf ? `?as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
    const statusCut = `?thesis_id=${encodeURIComponent(state.thesisId)}${state.asOf ? `&as_of=${encodeURIComponent(toApiValue(state.asOf))}` : ""}`;
    const [theses, forecasts, lifecycle] = await Promise.all([
      api(`/api/theses${cut}`, { signal: controller.signal }),
      api(`/api/forecasts${cut}`, { signal: controller.signal }),
      // The page stays readable when the log is absent or unreadable; the
      // status tag falls back to the stored thesis row in that case.
      api(`/api/thesis-status${statusCut}`, { signal: controller.signal }).catch(() => null),
    ]);
    state.ledger = { theses, forecasts };
    renderThesis(theses, forecasts, lifecycle);
  } catch (error) {
    if (error.name === "AbortError") return;
    clear(body).append(
      emptyCard(
        t("Could not read this belief", "无法读取这条信念"),
        error.message,
        el("button", { type: "button", class: "button", text: t("Retry", "重试"), onclick: () => loadThesis({ force: true }) }),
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

/* A status tag without its transition is an assertion without a reason. The
 * lifecycle log already records one entry per change, with the observation ids
 * that caused it; this card reads that log at the same masthead cut. */
function lifecycleCard(report, thesis) {
  const history = report && Array.isArray(report.history) ? report.history : [];
  const since = report?.since || thesis.as_of;
  // The row carries the latest status; at a pinned cut the card must show the
  // status the lifecycle report records there, falling back to the row only
  // when the log is unreadable.
  const shownStatus = report?.status || thesis.status;
  const sheet = card(
    t("Status history", "状态沿革"),
    t("Why the tag changed", "标签为何变化"),
  );
  sheet.append(
    el("dl", { class: "provenance lifecycle-facts" },
      el("div", {},
        el("dt", { text: t("status", "状态") }),
        el("dd", {}, el("span", { class: "tag", dataset: { status: shownStatus }, text: statusLabel(shownStatus) })),
      ),
      // ``since`` is the head transition's instant; with no log it would only
      // repeat the row's creation date, so it is not shown as a change date.
      report && history.length
        ? el("div", {}, el("dt", { text: t("since", "自") }), el("dd", { text: displayStamp(since) }))
        : null,
      el("div", {}, el("dt", { text: t("transitions", "变更次数") }), el("dd", { text: report ? String(history.length) : "—" })),
    ),
  );
  if (!report) {
    sheet.append(
      el("p", { class: "page-note", text: t("The lifecycle log could not be read at this cut. The status above still comes from the stored thesis row.", "此时点无法读取状态沿革日志。上方状态仍来自已存储的信念行。") }),
    );
  } else if (history.length === 0) {
    sheet.append(
      el("p", { class: "page-note", text: t("No transition is recorded. The status above comes from the lifecycle report at this cut; the log has no entry explaining it.", "没有记录过变更。上方状态来自此时点的状态沿革报告；日志中没有解释它的条目。") }),
    );
  } else {
    const list = el("ol", { class: "lifecycle-list" });
    for (const item of [...history].reverse()) {
      list.append(
        el("li", { class: "lifecycle-item" },
          el("div", { class: "lifecycle-head" },
            el("span", { class: "tag", dataset: { status: item.from_status }, text: statusLabel(item.from_status) }),
            el("span", { class: "lifecycle-arrow", "aria-hidden": "true", text: "→" }),
            el("span", { class: "tag", dataset: { status: item.status }, text: statusLabel(item.status) }),
            el("time", { datetime: item.as_of, text: displayStamp(item.as_of) }),
          ),
          el("p", { class: "lifecycle-reason", text: item.reason }),
          el("p", { class: "lifecycle-evidence" },
            el("span", { class: "kicker", text: t("evidence ", "证据 ") }),
            ...(Array.isArray(item.evidence) ? item.evidence : []).map((ref) =>
              el("span", { class: "lifecycle-evidence-ref" },
                el("code", { text: ref.observation_id }),
                ref.source
                  ? el("span", {
                      class: "lifecycle-evidence-meta",
                      text: `${ref.source}${ref.published_at ? ` · ${displayDate(ref.published_at)}` : ""}`,
                    })
                  : null,
              ),
            ),
          ),
        ),
      );
    }
    sheet.append(list);
    if (report.head_digest) {
      sheet.append(
        el("p", { class: "lifecycle-digest" },
          el("span", { class: "kicker", text: t("chain head ", "链头 ") }),
          el("code", { title: report.head_digest, text: report.head_digest.slice(0, 16) }),
        ),
      );
    }
    sheet.append(
      el("p", { class: "page-note", text: t("Each transition is append-only and cites stored observations; its digest binds it to the entry before it.", "每次变更仅可追加，并引用已存储观察；其摘要与前一条记录相绑定。") }),
    );
  }
  return sheet;
}

function renderThesis(theses, forecasts, lifecycle = null) {
  const body = clear($("#thesis-body"));
  const thesis = theses.find((item) => item.id === state.thesisId);
  if (!thesis) {
    setStatus(() => t("This belief is not visible at the masthead cut.", "这条信念在页首时点不可见。"));
    body.append(
      pageHeading({
        kicker: t("Belief record", "信念记录"),
        title: t("Not visible at this cut", "此时点不可见"),
        crumbs: breadcrumb([{ label: t("The desk", "研究台"), href: "#/desk" }, { label: t("Ledger", "账本"), href: "#/ledger" }, { label: t("Belief", "信念") }]),
      }),
      emptyCard(
        t("This belief is outside the cut", "这条信念在时点之外"),
        t("A thesis written after the masthead instant is not shown, even when it exists in the store today. Move the cut forward or read the ledger at now.", "晚于页首时点写入的信念不会显示，即使它今天已存在于存储中。把时点向后移，或按当前时间读取账本。"),
        el("button", { type: "button", class: "button", text: t("Reset to now", "重置为现在"), onclick: () => setAsOfNow() }),
      ),
    );
    return;
  }
  const related = forecasts.filter((item) => item.thesis_id === thesis.id);
  const settled = related.filter((item) => item.settled_at).length;
  setStatus(
    () => t(
      `${thesis.entity_id} · ${statusLabel(thesis.status)} · ${related.length} recorded ${related.length === 1 ? "probability" : "probabilities"} at ${displayStamp(thesis.as_of)}`,
      `${thesis.entity_id} · ${statusLabel(thesis.status)} · ${related.length} 个记录概率 · 时点 ${displayStamp(thesis.as_of)}`,
    ),
  );
  const sorted = [...theses].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
  const index = sorted.findIndex((item) => item.id === thesis.id);
  const newer = index > 0 ? sorted[index - 1] : null;
  const older = index >= 0 && index < sorted.length - 1 ? sorted[index + 1] : null;

  const actions = el("div", { class: "heading-actions" });
  actions.append(
    el("a", { class: "button quiet", href: `#/entity/${encodeURIComponent(thesis.entity_id)}`, text: t(`Open ${thesis.entity_id} →`, `打开 ${thesis.entity_id} →`) }),
    el("button", {
      type: "button",
      class: "button quiet",
      text: t("Back to ledger", "返回账本"),
      onclick: () => {
        state.ledgerEntity = thesis.entity_id;
        state.ledgerPage = 0;
        showView("ledger");
      },
    }),
  );

  body.append(
    pageHeading({
      kicker: t("Belief record", "信念记录"),
      title: thesis.statement,
      sub: t(`Written ${displayDate(thesis.created_at)} · horizon ${thesis.horizon} · ${related.length} recorded ${related.length === 1 ? "probability" : "probabilities"}`, `写于 ${displayDate(thesis.created_at)} · 期限 ${thesis.horizon} · ${related.length} 个记录概率`),
      actions,
      crumbs: breadcrumb([
        { label: t("The desk", "研究台"), href: "#/desk" },
        { label: t("Ledger", "账本"), href: "#/ledger" },
        { label: thesis.entity_id },
      ]),
    }),
  );

  const meta = el("div", { class: "thesis-meta" });
  meta.append(
    el("span", { class: "tag", dataset: { status: thesis.status }, text: statusLabel(thesis.status) }),
    el("span", {}, el("span", { class: "kicker", text: t("entity ", "实体 ") }), el("a", { href: `#/entity/${encodeURIComponent(thesis.entity_id)}`, text: thesis.entity_id })),
    el("span", { class: "kicker", text: t(`id ${thesis.id.slice(0, 12)}`, `编号 ${thesis.id.slice(0, 12)}`) }),
    el("span", { class: "kicker", text: t(`as of ${displayStamp(thesis.as_of)}`, `时点 ${displayStamp(thesis.as_of)}`) }),
  );
  body.append(meta);

  const grid = el("div", { class: "thesis-grid" });
  const main = el("div", { class: "thesis-main" });
  main.append(
    thesisSection(t("Assumptions", "前提"), thesis.assumptions, t("None recorded. A belief without stated assumptions is weaker, not cleaner.", "没有记录。没有写明前提的信念更弱，而不是更干净。")),
    thesisSection(t("Catalysts", "催化剂"), thesis.catalysts, t("None recorded.", "没有记录。")),
    thesisSection(t("Risks", "风险"), thesis.risks, t("None recorded.", "没有记录。")),
    thesisSection(t("Falsifiers", "反证条件"), thesis.falsifiers, t("None recorded. Without a falsifier this cannot be marked wrong.", "没有记录。没有反证条件，就无法判定这条信念错了。")),
  );
  grid.append(main);

  const rail = el("aside", { class: "thesis-rail" });
  const record = card(t("Recorded probabilities", "记录的概率"), t(`${settled} settled`, `${settled} 条已结算`));
  record.append(forecastTable(related));
  rail.append(record);

  rail.append(lifecycleCard(lifecycle, thesis));

  const provenance = card(t("Provenance", "来源"), t("Immutable record", "不可变记录"));
  provenance.append(
    el("dl", { class: "provenance" },
      el("div", {}, el("dt", { text: t("thesis", "信念") }), el("dd", {}, el("code", { text: thesis.id }))),
      el("div", {}, el("dt", { text: t("created", "创建") }), el("dd", { text: displayStamp(thesis.created_at) })),
      el("div", {}, el("dt", { text: t("as of", "时点") }), el("dd", { text: displayStamp(thesis.as_of) })),
      el("div", {}, el("dt", { text: t("persona", "角色") }), el("dd", { text: thesis.persona_id || "—" })),
    ),
  );
  rail.append(provenance);

  const nav = el("nav", { class: "thesis-nav", "aria-label": t("Belief navigation", "信念导航") });
  nav.append(
    older
      ? el("a", { class: "text-link", href: `#/thesis/${encodeURIComponent(older.id)}`, text: t("← Older belief", "← 更早的信念") })
      : el("span", { class: "muted", text: t("No older belief", "没有更早的信念") }),
    newer
      ? el("a", { class: "text-link", href: `#/thesis/${encodeURIComponent(newer.id)}`, text: t("Newer belief →", "更新的信念 →") })
      : el("span", { class: "muted", text: t("No newer belief", "没有更新的信念") }),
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
  body.append(skeleton(t(`Reading the ledger at ${displayStamp(selectedAsOf())}…`, `正在读取账本 · 时点 ${displayStamp(selectedAsOf())}…`), 4));
  setStatus(() => t("Reading the ledger…", "正在读取账本…"));
  try {
    const cut = state.asOf ? `?as_of=${encodeURIComponent(toApiValue(state.asOf))}` : "";
    const [theses, forecasts] = await Promise.all([
      api(`/api/theses${cut}`),
      api(`/api/forecasts${cut}`),
    ]);
    state.ledger = { theses, forecasts };
    state.ledgerPage = 0;
    renderLedger();
    setStatus(() => t(`${theses.length} theses · ${forecasts.length} recorded probabilities`, `${theses.length} 条信念 · ${forecasts.length} 个记录概率`));
  } catch (error) {
    clear(body).append(
      emptyCard(
        t("Could not read the ledger", "无法读取账本"),
        error.message,
        el("button", { type: "button", class: "button", text: t("Retry", "重试"), onclick: () => loadLedger({ force: true }) }),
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
        el("option", { value: entity, text: entity === "all" ? t("all entities", "全部实体") : entity }),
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
  const pageCount = Math.max(1, Math.ceil(filtered.length / LEDGER_PAGE_SIZE));
  state.ledgerPage = Math.min(Math.max(state.ledgerPage, 0), pageCount - 1);
  const pageStart = state.ledgerPage * LEDGER_PAGE_SIZE;
  const pageRows = filtered.slice(pageStart, pageStart + LEDGER_PAGE_SIZE);

  const count = $("#ledger-count");
  if (count) count.textContent = t(`${filtered.length} of ${state.ledger.theses.length}`, `${filtered.length} / ${state.ledger.theses.length}`);

  if (state.ledger.theses.length === 0) {
    body.append(
      emptyCard(
        t("No belief is visible at this cut", "此时点没有可见信念"),
        t("The ledger records beliefs; it does not invent one to fill the page. Move the cut forward, or record a belief and return.", "账本只记录信念，不会为了填满页面而虚构一条。把时点向后移，或记录一条信念后再回来。"),
        el("button", { type: "button", class: "button", text: t("Reset to now", "重置为现在"), onclick: () => setAsOfNow() }),
      ),
    );
    return;
  }
  if (filtered.length === 0) {
    body.append(
      emptyCard(
        t("No belief matches", "没有匹配的信念"),
        t("The ledger does not summarize positions it was never given. Clear a filter or record a belief at this cut.", "账本不会总结它从未收到的立场。清除筛选，或在此刻记录一条信念。"),
        el("button", {
          type: "button",
          class: "button",
          text: t("Clear filters", "清除筛选"),
          onclick: () => {
            state.ledgerQuery = "";
            state.ledgerEntity = "all";
            state.ledgerPage = 0;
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
  for (const thesis of pageRows) {
    const forecasts = state.ledger.forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
    const settled = forecasts.filter((forecast) => forecast.settled_at).length;
    const row = el("details", { class: "row" });
    const summary = el("summary", {});
    summary.append(
      el("span", { class: "row-time", text: displayDate(thesis.created_at) }),
      el("span", { class: "row-title", text: thesis.statement }),
      el("span", { class: "row-entity", text: thesis.entity_id || "—" }),
      el("span", { class: "row-counts", text: t(`${forecasts.length}p · ${settled}s`, `${forecasts.length} 概率 · ${settled} 结算`) }),
      el("span", { class: "tag", dataset: { status: thesis.status }, text: statusLabel(thesis.status) }),
    );
    row.append(summary);
    const detail = el("div", { class: "row-detail" });
    const group = (title, items, wide = false) => {
      if (!items || items.length === 0) return;
      const box = el("div", { class: wide ? "wide" : "" });
      box.append(el("h4", { text: title }), el("ul", {}, ...items.map((item) => el("li", { text: item }))));
      detail.append(box);
    };
    group(t("assumptions", "前提"), thesis.assumptions);
    group(t("catalysts", "催化剂"), thesis.catalysts);
    group(t("risks", "风险"), thesis.risks);
    group(t("falsifiers", "反证条件"), thesis.falsifiers, true);
    if (!thesis.assumptions?.length && !thesis.catalysts?.length && !thesis.risks?.length && !thesis.falsifiers?.length) {
      detail.append(el("p", { class: "page-note wide", text: t("No assumptions, catalysts, risks, or falsifiers were recorded with this thesis.", "这条信念没有记录前提、催化剂、风险或反证条件。") }));
    }
    const forecastBox = el("div", { class: "wide" });
    forecastBox.append(el("h4", { text: t("recorded probabilities", "记录的概率") }));
    forecastBox.append(forecastTable(forecasts));
    const open = el("a", {
      class: "text-link",
      href: `#/thesis/${encodeURIComponent(thesis.id)}`,
      text: t("Open as a page →", "打开独立页面 →"),
    });
    forecastBox.append(open);
    detail.append(forecastBox);
    row.append(detail);
    list.append(row);
  }
  body.append(list);
  if (filtered.length > LEDGER_PAGE_SIZE) {
    body.append(pager({
      page: state.ledgerPage,
      size: LEDGER_PAGE_SIZE,
      total: filtered.length,
      label: t("Belief pages", "信念分页"),
      onPage: (page) => {
        state.ledgerPage = page;
        renderLedger();
      },
    }));
  }
}

/* ------------------------------------------------------------------ panels */

async function loadPanels({ force = false } = {}) {
  if (state.panels && !force) {
    renderPanelIndex();
    if (state.panelId) openPanel(state.panelId, { cache: true });
    return;
  }
  setStatus(() => t("Reading the panel index…", "正在读取面板索引…"));
  try {
    state.panels = await api("/api/panels");
    renderPanelIndex();
    if (state.panelId) openPanel(state.panelId, { cache: true });
    else if (state.panels[0]?.id) openPanel(state.panels[0].id);
    setStatus(() => t(`${state.panels.length} panels`, `${state.panels.length} 个面板`));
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
        text: panelLabel(panel.id),
        "aria-pressed": state.panelId === panel.id ? "true" : "false",
        onclick: () => openPanel(panel.id),
      }),
    );
  }
}

async function loadStockChooser(host, asOf, chosen) {
  const key = asOf || "";
  let rows = null;
  if (state.stockOptions && state.stockOptionsKey === key) {
    rows = state.stockOptions;
  } else {
    try {
      const payload = await api(`/api/entities?${asOfParam(asOf)}`);
      rows = (payload.entities || []).filter(
        (row) =>
          row &&
          row.entity_id &&
          !String(row.entity_id).startsWith("panel:") &&
          (Number(row.observations) || 0) > 0,
      );
      state.stockOptions = rows;
      state.stockOptionsKey = key;
    } catch {
      rows = null;
    }
  }
  clear(host);
  if (rows === null) {
    host.append(
      el("p", {
        class: "page-note",
        text: t(
          "The entity coverage could not be read. The stock panel still needs an entity.",
          "无法读取实体覆盖。个股面板仍需要一个实体。",
        ),
      }),
    );
    return;
  }
  if (rows.length === 0) {
    host.append(
      el("p", { class: "page-note" },
        document.createTextNode(
          t(
            "No entity has a stored row at this cut. Ingest one first: ",
            "此时点没有实体存有数据。先写入数据：",
          ),
        ),
        el("code", { text: "janus quickstart --real" }),
      ),
    );
    return;
  }
  const ids = rows.map((row) => row.entity_id);
  if (chosen && !ids.includes(chosen)) ids.unshift(chosen);
  const select = el("select", {
    "aria-label": t("Entity for the stock panel", "个股面板实体"),
  });
  if (!chosen) {
    select.append(el("option", { value: "", text: t("Choose an entity", "选择实体") }));
  }
  const counts = new Map(rows.map((row) => [row.entity_id, row.observations]));
  for (const id of ids) {
    const count = counts.get(id);
    select.append(
      el("option", {
        value: id,
        text: count === undefined ? id : `${id} · ${count}`,
      }),
    );
  }
  select.value = chosen || "";
  const form = el("form", { class: "stock-picker-form" },
    el("label", { class: "stock-picker-label", text: t("Entity", "实体") }),
    select,
    el("button", { type: "submit", class: "button", text: t("Read panel", "读取面板") }),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!select.value) return;
    state.panelEntity = select.value;
    openPanel("stock");
  });
  host.append(form);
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
  const chosenEntity = state.panelEntity || state.entity;
  if (id === "stock") {
    // The chooser is drawn before the panel read. A stock panel is a question
    // about one entity, so an empty selection is not a request: asking
    // /api/panels/stock without entity_id is a 400 by contract, and retrying
    // that request cannot fix it.
    const picker = el("div", { class: "stock-picker" });
    body.append(picker);
    loadStockChooser(picker, asOf, chosenEntity);
    if (!chosenEntity) {
      state.panelView = null;
      setStatus(() => t("The stock panel needs an entity.", "个股面板需要一个实体。"));
      return;
    }
  }
  const content = el("div", { id: "panel-content" });
  body.append(content);
  content.append(
    el("p", { class: "chart-loading", text: t(`Reading ${panelLabel(id)} at ${displayStamp(asOf)}…`, `正在读取${panelLabel(id)} · 时点 ${displayStamp(asOf)}…`) }),
  );

  const params = new URLSearchParams();
  if (id === "stock" && chosenEntity) params.set("entity_id", chosenEntity);
  if (state.panelFixture) params.set("fixture", "1");
  params.set("as_of", asOf);
  setStatus(() => t(`Reading the ${panelLabel(id)} panel at ${displayStamp(asOf)}…`, `正在读取${panelLabel(id)}面板 · 时点 ${displayStamp(asOf)}…`));
  try {
    const payload = await api(`/api/panels/${id}?${params.toString()}`, {
      signal: controller.signal,
    });
    renderPanel(id, payload, asOf);
    state.panelView = { id, payload, asOf };
    setStatus(
      () =>
        payload.status === "not_materialized"
          ? t(`The ${panelLabel(id)} panel is not materialized at ${displayStamp(asOf)}.`, `${panelLabel(id)}面板在 ${displayStamp(asOf)} 尚未物化。`)
          : t(`${panelLabel(id)} panel at ${displayStamp(payload.as_of)}`, `${panelLabel(id)}面板 · 时点 ${displayStamp(payload.as_of)}`),
    );
  } catch (error) {
    if (error.name === "AbortError") return;
    setStatus(error.message, { error: true, retry: () => openPanel(id) });
    const note = el("p", { class: "empty" });
    if (id === "stock" && error.status === 400) {
      note.append(
        document.createTextNode(
          chosenEntity
            ? t(`The stock panel needs an entity. Using ${chosenEntity} produced no materialized features.`, `个股面板需要一个实体。使用 ${chosenEntity} 没有找到已物化特征。`)
            : t("The stock panel needs an entity. Choose one above.", "个股面板需要一个实体。请在上方选择。"),
        ),
      );
    } else {
      note.textContent = error.message;
    }
    content.append(note);
  }
}

function renderPanel(id, payload, asOf) {
  const body = clear($("#panel-content") || $("#panel-body"));
  const sheet = el("section", { class: "panel-sheet" });
  sheet.append(el("h3", { text: panelLabel(id) }));
  if (payload.status === "not_materialized") {
    sheet.append(
      el("p", { class: "kicker", text: t("not materialized", "尚未物化") }),
      el("p", { class: "hint", text: payload.hint || t("No stored features at this point in time.", "此时点没有已存储特征。") }),
    );
    if (payload.entity_id) {
      sheet.append(el("p", { class: "page-note", text: t(`entity ${payload.entity_id}`, `实体 ${payload.entity_id}`) }));
    }
  } else {
    const meta = el("div", { class: "entry-meta" },
      el("span", { text: t("as of ", "时点 ") }, el("strong", { text: displayStamp(payload.as_of) })),
      el("span", { text: t("features ", "特征 ") }, el("strong", { class: "digest", text: String(payload.features_hash || "—") })),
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
              document.createTextNode(` ${quadrantLabel(name)}`),
            ),
          );
        }
        figure.append(
          canvas,
          el("figcaption", { class: "chart-caption" },
            el("span", { text: t(`rotation · ${rotation.points} sectors`, `轮动 · ${rotation.points} 个行业`) }),
            el("span", { text: t("ratio ≥ 100 and momentum ≥ 100 leads", "比值 ≥ 100 且动量 ≥ 100 为领先") }),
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
        el("summary", { class: "quiet", text: t("Raw payload", "原始载荷") }),
        el("pre", { class: "raw", text: JSON.stringify(payload, null, 2) }),
      ),
    );
  }

  const actions = el("div", { class: "panel-actions" });
  if (payload.status === "not_materialized" || state.panelFixture) {
    actions.append(
      el("button", {
        type: "button",
        text: state.panelFixture ? t("Hide sample payload", "隐藏示例载荷") : t("Show sample payload", "显示示例载荷"),
        onclick: () => {
          state.panelFixture = !state.panelFixture;
          openPanel(id, { cache: true });
        },
      }),
    );
  }
  if (id === "stock") {
    const input = el("input", { type: "text", value: state.entity || "", "aria-label": t("Entity for the stock panel", "个股面板的实体"), placeholder: t("entity id", "实体代码") });
    actions.append(
      el("label", {}, document.createTextNode(t("entity", "实体")), input),
      el("button", {
        type: "button",
        text: t("Read panel", "读取面板"),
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
    sheet.prepend(el("p", { class: "sample-banner", text: t("Sample panel · illustrative data", "示例面板 · 以下为演示数据") }));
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
    el("span", {}, t("as of ", "时点 "), el("b", { text: displayStamp(view.payloadAsOf) })),
    el("span", {}, t("features ", "特征 "), el("code", { class: "digest", text: String(payload.features_hash || "—") })),
  );
  if (!view.provenance.sources.length) {
    caption.append(el("span", { text: t("no per-point evidence attached", "没有附带逐点证据") }));
  }
  if (view.dropped > 0) {
    caption.append(
      el("span", {
        class: "flag",
        text: t(`${view.dropped} future ${view.dropped === 1 ? "row" : "rows"} hidden`, `已隐藏 ${view.dropped} 条未来记录`),
      }),
    );
  }
  if (!view.sameInstant) {
    caption.append(
      el("span", {
        text: t(`read at ${displayStamp(view.selector)} · latest visible materialization`, `读取于 ${displayStamp(view.selector)} · 最近可见的物化结果`),
      }),
    );
  }
  figure.append(caption);

  const points = view.series.flatMap((series) => series.points);
  if (points.length === 0) return figure;

  const list = el("ul", { class: "chart-points", "aria-label": t(`${panelLabel(id)} chart values`, `${panelLabel(id)}图表数值`) });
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

  const appendPoints = (batch) => {
    for (const point of batch) {
      const button = el(
        "button",
        { type: "button", "aria-pressed": "false", onclick: () => select(point.key) },
        el("span", { text: point.label }),
        el("span", { class: "v", text: valueText(point.value) }),
      );
      buttons.set(point.key, button);
      list.append(el("li", {}, button));
    }
  };
  appendPoints(points.slice(0, PANEL_POINTS_PAGE));
  // A long daily series can be hundreds of buttons. Draw the first slice in
  // series order and let the reader ask for the rest; the chart and the
  // evidence are unchanged.
  const more = points.length > PANEL_POINTS_PAGE
    ? el("button", {
        type: "button",
        class: "button quiet chart-points-more",
        text: t(`Show all ${points.length} points`, `显示全部 ${points.length} 个点`),
        onclick: () => {
          appendPoints(points.slice(PANEL_POINTS_PAGE));
          more.remove();
        },
      })
    : null;
  figure.append(list);
  if (more) figure.append(more);
  figure.append(evidence);

  canvas.addEventListener("click", (event) => {
    const target = event.target.closest?.("[data-point]");
    if (target) select(target.dataset.point);
  });

  return figure;
}

function renderPointEvidence(node, payload, pointKey) {
  clear(node);
  const view = pointEvidence(payload, pointKey);
  node.append(el("p", { class: "kicker", text: t(`evidence · ${pointKey}`, `证据 · ${pointKey}`) }));
  if (view.state === "ok") {
    const list = el("ul");
    for (const item of view.evidence) {
      list.append(
        el(
          "li",
          {},
          el("code", { text: item.source_id }),
          document.createTextNode(
            t(` · ${item.kind} · published ${displayStamp(item.published_at)}`, ` · ${item.kind} · 发布于 ${displayStamp(item.published_at)}`),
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
 * that is not materialized is shown as an honest empty state with the command
 * that writes it; the contract fixture is loaded only after the reader asks
 * for it, and the banner below survives every render. */

const OVERVIEW_WATCH_LIMIT = 6;

function asOfParam(asOf) {
  return asOf ? `as_of=${encodeURIComponent(asOf)}` : "";
}

async function readPanelAt(id, asOf, signal, { sample = false } = {}) {
  try {
    if (sample) {
      const fixture = await api(`/api/panels/${id}?fixture=1&${asOfParam(asOf)}`, { signal });
      return { payload: fixture, sample: true };
    }
    const live = await api(`/api/panels/${id}?${asOfParam(asOf)}`, { signal });
    return { payload: live, sample: false };
  } catch (error) {
    if (error.name === "AbortError") throw error;
    // One unreadable panel must not blank the rest of the desk. The status is
    // kept as an error, never rewritten into "not materialized", so the card
    // can name the failed read instead of suggesting a write that will not fix
    // it.
    return {
      payload: { status: "error", panel: id, message: error.message },
      sample: false,
      error,
    };
  }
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
  clear($("#desk-tools"));
  body.append(
    el("p", { class: "chart-loading", text: t(`Reading the desk at ${displayStamp(asOf)}…`, `正在读取研究台 · 时点 ${displayStamp(asOf)}…`) }),
  );
  setStatus(() => t(`Reading the desk at ${displayStamp(asOf)}…`, `正在读取研究台 · 时点 ${displayStamp(asOf)}…`));

  try {
    const [market, sector, calibration, theses, forecasts, entities, diagnosis] = await Promise.all([
      readPanelAt("market", asOf, controller.signal, { sample: state.overviewSample }),
      readPanelAt("sector", asOf, controller.signal, { sample: state.overviewSample }),
      api(`/api/calibrate?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
      api(`/api/theses?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
      api(`/api/forecasts?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
      api(`/api/entities?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
      api(`/api/diagnosis?${asOfParam(asOf)}`, { signal: controller.signal }).catch(() => null),
    ]);

    if (controller.signal.aborted) return;
    if (market.error?.status === 401 && sector.error?.status === 401) {
      $("#token-error").hidden = !getToken();
      document.body.classList.add("locked");
      clear(body);
      setStatus(() => t("Connect to read the research desk.", "连接账本后即可查看市场研究台。"), { error: true });
      return;
    }

    document.body.classList.remove("locked");
    const symbols = [...new Set([
      selectedSymbol, ...state.watchlist,
      ...(Array.isArray(theses) ? [...theses].sort((a,b) => Date.parse(b.created_at)-Date.parse(a.created_at)).map(x => x.entity_id) : []),
      ...(entities?.entities || []).filter(x => x.last_kind === "price").map(x => x.entity_id),
    ].filter(Boolean))].slice(0, OVERVIEW_WATCH_LIMIT);
    const prices = Promise.all(symbols.map(async entity => {
      const params = new URLSearchParams({entity_id:entity, as_of:asOf, kind:"price", limit:250, newest_first:true});
      try {
        const payload = await api("/api/as_of?" + params, {signal:controller.signal});
        const rows = payload.map(row => ({time:Date.parse(row.published_at),close:row.value?.close}))
          .filter(row => Number.isFinite(row.close) && row.time <= Date.parse(asOf))
          .sort((a,b) => a.time - b.time);
        return {entity,rows};
      } catch (error) {
        return {entity,rows:[],error};
      }
    }));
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

    const securities = await prices;
    if (controller.signal.aborted) return;
    state.overview = {
      securities,
      asOf,
      incomplete: !Array.isArray(theses) || !Array.isArray(forecasts),
      market: market.payload,
      marketSample: market.sample,
      sector: sector.payload,
      sectorSample: sector.sample,
      calibration,
      theses: Array.isArray(theses) ? theses : [],
      forecasts: Array.isArray(forecasts) ? forecasts : [],
      entities: entities && Array.isArray(entities.entities) ? entities.entities : null,
      diagnosis,
      briefs,
      readAt: new Date().toISOString(),
    };
    renderOverview();
    // The masthead status is the most-read line on the page. A fixture regime
    // must not appear there as this store's state, so it is marked like the
    // KPI it repeats. When nothing is materialized and no preview was asked
    // for, the status names the empty state instead of an absent regime.
    const missing =
      market.payload.status === "not_materialized" ||
      sector.payload.status === "not_materialized";
    const regime = market.payload.regime || t("no regime", "无状态");
    const regimeText = market.sample
      ? `${t("sample", "示例")} · ${regime}`
      : regime;
    setStatus(
      () =>
        missing && !state.overviewSample
          ? t(
              `No stored panel at ${displayStamp(asOf)}. The desk shows the command that writes it.`,
              `时点 ${displayStamp(asOf)} 没有已存储面板。研究台会给出写入命令。`,
            )
          : t(
              `${regimeText} · ${state.overview.theses.length} theses · ${state.overview.forecasts.length} recorded probabilities at ${displayStamp(asOf)}`,
              `${regimeText} · ${state.overview.theses.length} 条信念 · ${state.overview.forecasts.length} 个记录概率 · 时点 ${displayStamp(asOf)}`,
            ),
    );
  } catch (error) {
    if (error.name === "AbortError") return;
    body.append(el("p", { class: "empty", text: error.message }));
    setStatus(error.message, { error: true, retry: () => loadOverview({ force: true }) });
  }
}

function deskCard({ kicker, title, className = "", note = null, sample = false }) {
  const section = el("section", { class: `desk-card ${className}`.trim() });
  const head = el("header", { class: "desk-card-head" });
  head.append(
    el("div", {},
      el("p", { class: "kicker", text: kicker }),
      el("h2", {},
        title,
        sample
          ? el("span", { class: "sample-chip", text: t("sample", "示例") })
          : null,
      ),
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
      el("th", { text: t("sector", "行业") }),
      el("th", { class: "num", text: t("RS ratio", "相对强弱比") }),
      el("th", { class: "num", text: t("momentum", "动量") }),
      el("th", { class: "num", text: t("breadth", "广度") }),
      el("th", { class: "num", text: "63d" }),
      el("th", { text: t("quadrant", "象限") }),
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
        el("td", { text: quadrantLabel(row.quadrant) }),
      ),
    );
  }
  table.append(tbody);
  return el("div", { class: "table-scroll" }, table);
}

function deskKpi(label, value, note, tone = null, onclick = null, sample = false) {
  const tag = onclick ? "button" : "div";
  const card = el(tag, {
    class: "desk-kpi",
    dataset: tone ? { tone } : {},
    type: onclick ? "button" : null,
    onclick,
  });
  const name = el("p", { class: "kicker", text: label });
  // A fixture value must say so where the value is, not only in a banner a
  // reader can scroll past. Stored KPIs never get this chip.
  if (sample) name.append(el("span", { class: "sample-chip", text: t("sample", "示例") }));
  card.append(
    name,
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

function overviewHealth(data) {
  const diagnosis = data && data.diagnosis;
  if (!diagnosis) return null;
  const observations = Number(
    diagnosis.visible_observations ?? diagnosis.observations,
  ) || 0;
  const entities = Number(diagnosis.entities) || 0;
  const panels = diagnosis.panels || {};
  const missing = Object.keys(panels).filter((panel) => !panels[panel]);
  const line = el("p", { class: "desk-health", role: "note" });
  line.append(el("span", { class: "kicker", text: t("Data health", "数据状态") }));
  if (observations === 0) {
    line.append(
      el("span", { text: t("empty store at this cut", "当前时点暂无记录") }),
      el("code", { text: "janus quickstart" }),
    );
  } else {
    line.append(
      el("span", {
        text: t(
          `${observations} observations · ${entities} entities`,
          `${observations} 条观察 · ${entities} 个实体`,
        ),
      }),
      el("span", {
        text: diagnosis.latest_observation
          ? t(
              `latest row ${displayStamp(diagnosis.latest_observation)}`,
              `最新行 ${displayStamp(diagnosis.latest_observation)}`,
            )
          : t("no visible row", "无可见行"),
      }),
    );
    if (missing.length) {
      line.append(
        el("span", {
          class: "health-warn",
          text: t(`missing ${missing.join(", ")}`, `缺少 ${missing.join(", ")}`),
        }),
      );
    } else {
      const ready = Object.entries(panels).filter(([, status]) => status);
      const cuts = new Set(ready.map(([, status]) => status.as_of));
      const text =
        cuts.size === 1
          ? t(
              `panels materialized at ${displayStamp(ready[0][1].as_of)}`,
              `面板物化于 ${displayStamp(ready[0][1].as_of)}`,
            )
          : ready
              .map(
                ([id, status]) =>
                  `${panelLabel(id.replace("panel:", ""))} @ ${displayStamp(status.as_of)}`,
              )
              .join(" · ");
      line.append(el("span", { text }));
    }
  }
  if (data.marketSample || data.sectorSample) {
    line.append(
      el("span", {
        class: "health-sample",
        text: t(
          "sample preview above — not stored data",
          "上方为示例预览，不是已存储数据",
        ),
      }),
    );
  }
  const freshness = diagnosis.freshness && diagnosis.freshness.status;
  if (freshness) {
    const label =
      freshness === "ok"
        ? t("sources fresh", "数据源新鲜")
        : freshness === "degraded"
          ? t("sources stale", "数据源滞后")
          : freshness === "unknown"
            ? t("source freshness unknown", "数据源新鲜度未知")
            : t(`sources ${freshness}`, `数据源 ${freshness}`);
    line.append(
      el("span", {
        class: freshness === "degraded" ? "health-warn" : "",
        text: label,
      }),
    );
  }
  return line;
}

function overviewSetupCard(
  data,
  { marketMissing, sectorMissing, observationCount, entityCount, entityRows },
) {
  const card = el("section", { class: "empty-card", role: "note" });
  const missing = [];
  if (marketMissing) missing.push(t("market panel", "大盘面板"));
  if (sectorMissing) missing.push(t("sector map", "行业地图"));
  const joined = missing.join(t(" and ", "与"));
  const countsKnown = entityCount !== null;
  const emptyStore = countsKnown && observationCount === 0;
  // Point the command at the newest row the selected cut can actually see.
  // Materializing at a cut before the stored history is what produces the
  // "insufficient history" refusal, and repeating that cut in the suggested
  // command would hide the fix behind the same error.
  const newestVisible = entityRows.reduce((newest, row) => {
    const stamp = row.last_published_at;
    if (!stamp) return newest;
    return !newest || stamp > newest ? stamp : newest;
  }, null);
  const materializeAt = newestVisible || data.asOf;
  card.append(
    el("h3", {
      text: emptyStore
        ? t("No stored data for this read", "此刻没有已存储数据")
        : t("No materialized panel for this read", "此时点没有已物化面板"),
    }),
    el("p", {
      text: !countsKnown
        ? t(
            `The coverage index could not be read at ${displayStamp(data.asOf)}, so the ${joined} cannot be drawn. The console reads only stored data.`,
            `无法读取 ${displayStamp(data.asOf)} 的覆盖索引，因此无法绘制${joined}。控制台只读取已存储数据。`,
          )
        : emptyStore
          ? t(
              `The store has no observations visible at ${displayStamp(data.asOf)}. The console reads only what is stored, so there is nothing to draw yet.`,
              `${displayStamp(data.asOf)} 的可见窗口内没有任何 observation。控制台只读取已存储数据，因此现在没有可画的真实面板。`,
            )
          : t(
              `The store has ${observationCount} observations across ${entityCount} entities at ${displayStamp(data.asOf)}, but the ${joined} has no materialized feature vector.`,
              `时点 ${displayStamp(data.asOf)} 有 ${observationCount} 条 observation、${entityCount} 个实体，但${joined}没有已物化特征向量。`,
            ),
    }),
  );
  if (emptyStore) {
    card.append(
      el("p", {
        class: "page-note",
        text: t(
          "Write prices first. With yfinance, install the optional data extra: uv sync --extra data.",
          "先写入行情。使用 yfinance 时先安装可选数据依赖：uv sync --extra data。",
        ),
      }),
    );
  }
  const commands = [];
  if (emptyStore) {
    const end = String(data.asOf).slice(0, 10);
    const startDate = new Date(data.asOf);
    startDate.setUTCFullYear(startDate.getUTCFullYear() - 3);
    const start = startDate.toISOString().slice(0, 10);
    commands.push(
      `janus ingest --source yfinance --entities SPY,QQQ,IWM,XLK,XLF,XLV,XLY,XLI,XLP,XLE,XLU,XLB,XLRE,XLC --start ${start} --end ${end}`,
    );
  }
  commands.push(
    `janus features materialize --from-store --entity-id panel:market --as-of ${materializeAt} --benchmark SPY --universe SPY,QQQ,IWM --index SPY=SPY --index QQQ=QQQ --index IWM=IWM`,
    `janus features materialize --from-store --entity-id panel:sector --as-of ${materializeAt} --benchmark SPY`,
  );
  for (const command of commands) card.append(el("pre", { class: "raw", text: command }));
  card.append(
    el("p", {
      class: "page-note",
      text: t(
        "Reload this page after the commands finish. janus doctor prints the store and panel state.",
        "命令完成后刷新本页。janus doctor 会打印存储与面板状态。",
      ),
    }),
  );
  const actions = el("div", { class: "panel-actions" });
  actions.append(
    el("button", {
      type: "button",
      text: t("Preview sample payload", "预览示例载荷"),
      onclick: () => {
        state.overviewSample = true;
        loadOverview({ force: true });
      },
    }),
  );
  card.append(actions);
  return card;
}

function visibleEntitySuggestions(rows, limit = 3) {
  return (rows || [])
    .filter(
      (row) =>
        row &&
        row.entity_id &&
        !String(row.entity_id).startsWith("panel:") &&
        (Number(row.observations) || 0) > 0,
    )
    .slice(0, limit)
    .map((row) => row.entity_id);
}

function regimeName(key) {
  if (key === "risk-on") return t("Risk-on", "风险偏好较高");
  if (key === "risk-off") return t("Risk-off", "风险偏好较低");
  if (key === "neutral") return t("Neutral", "中性");
  return key || "—";
}

// Only stored closes are plotted. Horizontal distance is elapsed time.
function svgElement(tag, attrs, label) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (label !== undefined) node.textContent = label;
  return node;
}

function priceScale(rows, width, height) {
  const values = rows.map(row => row.close);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const pad = (max - min) * .1 || Math.abs(max) * .01 || 1;
  const low = min - pad;
  const high = max + pad;
  const x = time => width * (time - rows[0].time) / (rows.at(-1).time - rows[0].time || 1);
  const y = price => height * (high - price) / (high - low);
  const points = rows.map(row => [x(row.time), y(row.close)].join(",")).join(" ");
  return { low, high, x, y, points };
}

function moveText(rows) {
  const base = rows[0]?.close;
  if (!base || rows.length < 2) return "—";
  const change = (rows.at(-1).close - base) / Math.abs(base) * 100;
  return (change >= 0 ? "+" : "") + change.toFixed(2) + "%";
}

const priceText = value => value.toLocaleString("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: Math.abs(value) < 1 ? 6 : 2,
});

// Calendar months, clamping March 31 to the last day of February.
function monthStart(time, months) {
  const cut = new Date(time);
  const day = cut.getDate();
  cut.setDate(1);
  cut.setMonth(cut.getMonth() - months);
  const end = new Date(cut.getFullYear(), cut.getMonth() + 1, 0);
  cut.setDate(Math.min(day, end.getDate()));
  return cut.getTime();
}

function priceView(symbol, rows, thesis) {
  const card = el("section", { class: "quote" });
  const controls = el("div", { class: "range" });
  const box = el("div", { class: "plot" });
  const value = el("strong");
  const delta = el("b");
  const stamp = el("span");
  const replay = el("button", { type: "button", class: "replay-point", text: t("Replay at cursor", "回放至选中时点") });
  card.append(el("header", {}, el("a", {href: "#/entity/" + encodeURIComponent(symbol), text: symbol + " ↗"}),
    el("span", {text: t("Closing price", "收盘价")}), controls),
    el("div", { class: "quote-line" }, value, delta, stamp), box);
  if (rows.length < 2) {
    value.textContent = rows.length ? priceText(rows[0].close) : "—";
    stamp.textContent = rows.length ? displayStamp(rows[0].time) : "";
    box.append(el("p", {class:"empty", text:t("Two stored closes are needed to draw the price history.", "当前时点不足两条收盘记录，暂无价格走势。")}));
    return card;
  }
  const note = el("span");
  card.append(el("footer", {}, note, replay));
  let activeSeries;
  let compact = window.innerWidth < 600;
  function draw(series, selected = series.length - 1) {
    activeSeries = series;
    const w = compact ? 348 : 760, h = compact ? 205 : 240;
    const {low, high, x, y, points} = priceScale(series, w, h);
    const svg = svgElement("svg", {viewBox:`-6 -14 ${w + 98} ${h + 50}`, role:"img", "aria-label":symbol + " " + moveText(series)});
    const gradient = svgElement("linearGradient", {id:"quote-area", x1:0, y1:0, x2:0, y2:1});
    for (const [offset, opacity] of [[0,.36],[1,.01]]) gradient.append(svgElement("stop", {offset, "stop-color":"currentColor", "stop-opacity":opacity}));
    svg.append(gradient);
    for (let i = 0; i <= 4; i++) {
      const py = h * i / 4;
      svg.append(svgElement("line", {x1:0,x2:w,y1:py,y2:py,class:"guide"}),
        svgElement("text",{x:w+12,y:py+4},priceText(high-(high-low)*i/4)));
      if (compact && i % 2) continue;
      const date = new Date(series[0].time + (series.at(-1).time-series[0].time)*i/4);
      svg.append(svgElement("text",{x:w*i/4,y:h+25,"text-anchor":i===0?"start":i===4?"end":"middle"},
        date.toLocaleDateString(locale==="zh"?"zh-CN":"en-US",{month:"short",day:"numeric"})));
    }
    svg.append(svgElement("polygon",{points:`0,${h} ${points} ${w},${h}`,fill:"url(#quote-area)"}),
      svgElement("polyline",{points,fill:"none",stroke:"currentColor","stroke-width":2.4,"stroke-linejoin":"round"}));
    const event = Date.parse(thesis?.created_at);
    if (event >= series[0].time && event <= series.at(-1).time) {
      const px = x(event);
      svg.append(svgElement("line",{x1:px,x2:px,y1:0,y2:h,class:"event"}),
        svgElement("text",{x:px+(px>w-100?-7:7),y:16,class:"event-label","text-anchor":px>w-100?"end":"start"},t("Thesis","提出判断")));
    }
    const cursor = svgElement("line",{y1:0,y2:h,class:"cursor"});
    const cross = svgElement("line",{x1:0,x2:w,class:"cursor"});
    const dot = svgElement("circle",{r:5.5,class:"last"});
    svg.append(cursor,cross,dot);
    const slider = el("input",{type:"range",min:"0",max:String(series.length-1),value:String(series.length-1),
      "aria-label":t("Select a close for replay","选择要回放的收盘记录")});
    function select(i) {
      const row = series[i];
      const px = x(row.time);
      cursor.setAttribute("x1",px);
      cursor.setAttribute("x2",px);
      dot.setAttribute("cx",px);
      dot.setAttribute("cy",y(row.close));
      cross.setAttribute("y1",y(row.close));
      cross.setAttribute("y2",y(row.close));
      slider.value = i;
      value.textContent = priceText(row.close);
      delta.textContent = moveText(series.slice(0,i+1));
      delta.dataset.down = String(row.close < series[0].close);
      stamp.textContent = displayStamp(row.time);
      slider.setAttribute("aria-valuetext", stamp.textContent+" "+value.textContent);
      replay.onclick = () => {
        $("#asof").value = toInputValue(new Date(Math.ceil(row.time/1000)*1000));
        applyAsOf();
      };
    }
    function locate(e) {
      const m = svg.getScreenCTM();
      if (!m) return;
      const px = (e.clientX - m.e) / m.a;
      select(series.reduce((best,row,i) => Math.abs(x(row.time)-px)<Math.abs(x(series[best].time)-px)?i:best,0));
    }
    let pinned = selected !== series.length - 1;
    svg.addEventListener("pointermove", e => { if (!pinned && e.pointerType === "mouse") locate(e); });
    svg.addEventListener("pointerleave", () => { if (!pinned) select(series.length-1); });
    svg.addEventListener("click", e => {
      const previous = slider.value;
      locate(e);
      pinned = !pinned || slider.value !== previous;
      note.textContent = pinned ? t("Pinned · Click again to release", "已锁定 · 再次点击解除") : t("Click to pin a close", "点击锁定收盘记录");
    });
    slider.oninput = () => {
      pinned = true;
      note.textContent = t("Selected with slider", "已选择回放时点");
      select(Number(slider.value));
    };
    select(selected);
    note.textContent = t("Base close · ", "区间首价 · ") + displayDate(series[0].time) + "   " + priceText(series[0].close);
    box.replaceChildren(svg,slider);
  }
  const ranges = [];
  for (const months of [1,3,6]) {
    const cut = monthStart(rows.at(-1).time, months);
    const series = rows.filter(row => row.time >= cut);
    if (series.length > 1 && rows[0].time <= cut + 4*86400000) {
      ranges.push([t(`${months}M`, `近${months}月`),series]);
    }
  }
  if (!ranges.length || ranges.at(-1)[1].length < rows.length) {
    ranges.push([t("Window", "全区间"), rows]);
  }
  const initial = ranges.length - 1;
  const event = Date.parse(thesis?.created_at);
  const first = rows.findLastIndex(row => row.time <= event);
  if (first >= 0 && first < rows.length-1) {
    ranges.push([t("Since thesis","判断以来"),rows.slice(first)]);
  }
  for (const [label,series] of ranges) {
    const button = el("button",{type:"button", text:label,
      onclick:()=>{
        for (const child of controls.children) child.setAttribute("aria-pressed",String(child===button));
        draw(series);
      }});
    controls.append(button);
  }
  controls.children[initial].click();
  const sizing = new ResizeObserver(([entry]) => {
    const width = entry.contentRect.width;
    if (!width || compact === (width < 520)) return;
    compact = width < 520;
    draw(activeSeries, Number(box.querySelector("input").value));
  });
  sizing.observe(box);
  return card;
}

let selectedSymbol = null;
function securityWorkspace(data) {
  if (!data.securities.length) return null;
  const desk = el("div",{class:"securities"});
  const board = el("section",{class:"board"},
    el("header",{},el("h2",{text:t("Coverage","标的跟踪")}),
      el("a",{href:"#/entities",text:t("All symbols →","全部标的 →")})),
    el("div",{class:"board-row labels"}, ...[t("Symbol","代码"),t("1M trend","月走势"),t("Close","收盘"),t("1M¹","月涨跌¹")].map(text=>el("span",{text}))));
  const focus = el("div",{class:"focus"});
  const research = el("div",{class:"linked"});
  const picker = el("select", {class:"symbol-picker","aria-label":t("Select symbol","切换标的")});
  desk.append(picker,focus,board,research);
  for (const {entity,rows,error} of data.securities) {
    picker.append(el("option", {value:entity,text:entity}));
    const start = rows.length ? monthStart(rows.at(-1).time,1) : 0;
    const tail = rows.filter(row => row.time >= start);
    const spark = svgElement("svg",{viewBox:"-2 -3 94 34","aria-hidden":"true"});
    if (tail.length>1) spark.append(svgElement("polyline",{points:priceScale(tail,90,28).points,fill:"none",stroke:"currentColor","stroke-width":2}));
    const button = el("button",{class:"board-row",type:"button",dataset:{down:String(tail.at(-1)?.close < tail[0]?.close),symbol:entity},
      onclick:()=>{
        selectedSymbol = entity;
        picker.value = entity;
        for (const b of board.querySelectorAll("button")) b.setAttribute("aria-pressed",String(b===button));
        const theses = data.theses.filter(item=>item.entity_id===entity).sort((a,b)=>Date.parse(b.created_at)-Date.parse(a.created_at));
        const redraw = thesis => focus.replaceChildren(priceView(entity,rows,thesis));
        if (!theses.length) redraw(null);
        research.replaceChildren(theses.length ? researchReader({...data,theses,rows},redraw) :
          el("a",{href:"#/entity/"+encodeURIComponent(entity),text:entity+t(" · No thesis yet. Open observations →"," · 暂无研究判断，查看观察记录 →")}));
        if (error) focus.querySelector(".empty").textContent = error.message;
      }},
      el("strong",{text:entity}),spark,el("span",{text:tail.length?priceText(tail.at(-1).close):"—"}),el("b",{text:moveText(tail)}));
    board.append(button);
  }
  board.append(el("p",{text:t("¹ Available closes over the month ending at each last close.","¹ 各标的最近收盘日向前一个月内的首尾涨跌幅。")}));
  const buttons = [...board.querySelectorAll("button")];
  picker.addEventListener("change", () => buttons[picker.selectedIndex].click());
  (buttons.find(b=>b.dataset.symbol===selectedSymbol) || buttons[0]).click();
  return desk;
}

function researchReader(data, redraw) {
  const theses = [...data.theses].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
  const reader = el("section", { class: "reader" });
  const copy = el("div", { class: "reading", "aria-live": "polite" });
  const info = el("section", { class: "evidence" });
  const selector = el("div", { class: "issue-list" });
  reader.append(copy);
  let request;
  function read(thesis) {
    redraw(thesis);
    request?.abort();
    request = new AbortController();
    const { signal } = request;
    clear(copy);
    clear(info);
    for (const option of selector.children) option.setAttribute("aria-pressed", String(option.dataset.id === thesis.id));
    const forecasts = data.forecasts.filter(f => f.thesis_id === thesis.id)
      .sort((a, b) => String(b.as_of).localeCompare(String(a.as_of)));
    const current = forecasts.find(f => !f.settled_at) || forecasts[0];
    copy.append(
      el("div", { class: "byline" }, el("b", { text: thesis.entity_id }), displayDate(thesis.created_at) + "  ·  " + statusLabel(thesis.status)),
      el("h1", { text: thesis.statement }),
    );
    if (current) {
      copy.append(el("div", { class: "estimate" },
        el("strong", { text: Number.isFinite(current.probability) ? pct(current.probability) : "—" }),
        el("div", {}, el("small", { text: [current.settled_at ? t("Settled", "已结算") : t("Open forecast", "待验证预测"), current.horizon, displayDate(current.as_of)].join("  ·  ") }),
          el("div", { text: current.target }))));
    }
    copy.append(el("a", { class: "read-more", href: "#/thesis/" + encodeURIComponent(thesis.id), text: t("Full research note →", "阅读完整判断 →") }));
    const timeline = el("div", { class: "updates", "aria-live": "polite" });
    const tabs = el("div", { class: "reading-tabs" });
    const tests = el("div", { class: "tests" }, el("h3", { text: t("What would change this view?", "什么会推翻这个判断？") }));
    if (thesis.falsifiers?.length) {
      for (const fact of thesis.falsifiers) tests.append(el("p", { text: fact }));
    } else tests.append(el("p", { text: t("No falsifier recorded.", "这条判断还没有记录反证条件。") }));
    tests.append(el("a", { href: "#/entity/" + encodeURIComponent(thesis.entity_id), text: t("Open entity timeline →", "查看标的时间线 →") }));
    info.append(el("div", {}, tabs, timeline), tests);
    const at = parseDate(thesis.created_at);
    const show = (rows, later, limit = 4) => {
      clear(timeline);
      for (const button of tabs.children) button.setAttribute("aria-pressed", String(button.dataset.later === String(later)));
      if (!rows.length) timeline.append(el("p", { text: later ? t("No later observations in this snapshot.", "截至所选时点，快照中没有后续观察。") : t("No observations in the original snapshot.", "当时的快照里没有观察记录。") }));
      for (const row of rows.slice(0, limit)) {
        const summary = observationSummary(row);
        const title = observationTitle(row, thesis.entity_id);
        timeline.append(el("details", {},
          el("summary", {}, el("time", { text: displayDate(row.published_at) }), el("span", { text: title })),
          el("p", { text: [summary, row.source, displayStamp(row.published_at)].filter(Boolean).join(" · ") })));
      }
      if (rows.length > limit) timeline.append(el("button", {
        type: "button", class: "text-link", text: t("More observations ↓", "查看更多观察 ↓"),
        onclick: () => {
          const expanded = [...timeline.querySelectorAll("details")].map(row => row.open);
          show(rows, later, limit + 10);
          const items = timeline.querySelectorAll("details");
          expanded.forEach((open, i) => { items[i].open = open; });
          items[limit].querySelector("summary").focus({preventScroll: true});
        },
      }));
    };
    timeline.textContent = t("Reading both snapshots…", "正在读取两个时点的记录…");
    const fetchAt = async cut => {
      const params = new URLSearchParams({entity_id: thesis.entity_id, as_of: cut, limit:250});
      params.set("newest_first", "true");
      return api("/api/as_of?" + params, {signal});
    };
    if (!at) {
      timeline.textContent = t("Missing research date.", "缺少判断日期。");
      return;
    }
    Promise.allSettled([fetchAt(at.toISOString()), fetchAt(data.asOf)]).then(results => {
      if (signal.aborted || !reader.isConnected) return;
      // Use the same series and timestamp as the price chart. This is price
      // performance over the displayed history, not a forecast outcome.
      const baseline = data.rows.findLast(row => row.time <= at.getTime());
      const latest = data.rows.at(-1);
      if (baseline?.close && latest && latest.time > at.getTime()) {
        const diff = moveText([baseline,latest]);
        const change = el("div", {class:"since", title:displayStamp(baseline.time) + " → " + displayStamp(latest.time)},
          t("Since thesis", "判断以来"),
          el("span", {text:priceText(baseline.close) + " → " + priceText(latest.close)}),
          el("b", {text:diff, dataset:{down:String(latest.close < baseline.close)}}));
        copy.insertBefore(change, copy.lastChild);
      }
      results.forEach((result, index) => {
        const later = index === 1;
        const rows = result.value?.filter(row => (Date.parse(row.published_at) > at.getTime()) === later);
        const label = later ? t("Published since", "后续发布") : t("Known then", "当时可见");
        tabs.append(el("button", { type: "button", dataset: {later: String(later)},
          text: label + "  " + (rows?.length ?? "—") + (rows?.length === 250 ? "+" : ""),
          onclick: () => {
            show(rows || [], later);
            if (!rows) timeline.textContent = t("Snapshot unavailable.", "此时点的快照读取失败。");
          },
        }));
      });
      tabs.firstChild.click();
    });
  }
  if (theses.length) {
    for (const item of theses.slice(0, 8)) {
      selector.append(el("button", { type: "button", dataset: { id: item.id }, onclick: () => read(item) },
        el("b", { text: item.entity_id }), el("span", { text: item.statement })));
    }
    if (theses.length > 1) reader.append(selector);
    reader.append(info);
    read(theses[0]);
  }
  return reader;
}

function sectorExplorer(view, canvas) {
  const chart = el("div", { class: "sector-explorer" }, canvas);
  const ranking = el("div", { class: "ranking" },
    el("strong", { text: t("63-day relative return", "63 日相对收益") }),
  );
  const dots = canvas.querySelectorAll(".rot-point");
  const entries = view.rows.map((row, i) => ({ row, dot: dots[i] }));
  entries.sort((a, b) => b.row.relative - a.row.relative);
  const detail = el("p", { class: "sector-detail", "aria-live": "polite" });
  for (const { row, dot } of entries) {
    const button = el("button", { type: "button", dataset: { quad: row.quadrant } },
      el("span", { text: row.sector }),
      el("b", { text: (row.relative >= 0 ? "+" : "") + (row.relative * 100).toFixed(1) + "%" }),
    );
    const select = () => {
      for (const item of ranking.querySelectorAll("button")) item.setAttribute("aria-pressed", String(item === button));
      for (const point of dots) point.classList.toggle("selected", point === dot);
      detail.textContent = [
        row.sector, quadrantLabel(row.quadrant),
        t("RS ratio ", "强弱比 ") + row.ratio.toFixed(1),
        t("Momentum ", "动量 ") + row.momentum.toFixed(1),
        t("Breadth ", "广度 ") + pct(row.breadth),
      ].join("   ·   ");
    };
    button.addEventListener("click", select);
    dot.addEventListener("click", select);
    ranking.append(button);
  }
  ranking.querySelector("button").click();
  chart.append(ranking, detail);
  return chart;
}

function renderOverview() {
  const data = state.overview;
  if (!data) return;
  const body = clear($("#overview-body"));
  const market = data.market || {};
  const sector = data.sector || {};
  const sample = data.marketSample || data.sectorSample;
  const marketError = market.status === "error";
  const marketMissing = market.status === "not_materialized";
  const sectorMissing = sector.status === "not_materialized";
  const entityRows = data.entities || [];
  const entityCount = data.entities === null ? null : entityRows.length;
  const observationCount = entityRows.reduce(
    (sum, row) => sum + (Number(row.observations) || 0),
    0,
  );

  const settledForecasts = data.forecasts.filter((forecast) => forecast.settled_at).length;
  const openForecasts = Math.max(0, data.forecasts.length - settledForecasts);

  const rewind = el("div", { class: "rewind" });
  for (const days of [1, 7, 30]) {
    rewind.append(el("button", {
      type: "button", text: t(`−${days}D`, `−${days} 天`),
      onclick: () => shiftAsOf(-days),
    }));
  }

  const head = el("header", { class: "desk-head" },
    el("div", { class: "records" },
      el("button", { class: "record-link", type: "button", onclick: () => showView("ledger"),
        text: [data.theses.length + (data.theses.length === 1 ? t(" thesis", " 条研究判断") : t(" theses", " 条研究判断")), openForecasts + (openForecasts === 1 ? t(" open forecast", " 条待验证预测") : t(" open forecasts", " 条待验证预测"))].join("  ·  ") }),
      el("button", { class: "record-link", type: "button", onclick: () => showView("calibration"),
        text: settledForecasts + t(" settled →", " 条已结算 →") }),
    ),
    rewind,
  );
  $("#desk-tools").replaceChildren(head);
  const health = overviewHealth(data);
  if (sample) {
    const parts = [];
    const commands = [];
    if (data.marketSample) {
      parts.push(t("market panel", "大盘面板"));
      commands.push("panel:market");
    }
    if (data.sectorSample) {
      parts.push(t("sector map", "行业地图"));
      commands.push("panel:sector");
    }
    const joined = parts.length === 2 ? t("Market & sectors", "大盘与行业") : parts[0] || t("panel", "面板");
    const banner = el("p", { class: "sample-banner", role: "note" });
    banner.append(
      el("strong", { text: t("Sample market data.", "示例市场数据。") }),
      document.createTextNode(
        t(
          ` The ${joined} shown here ${parts.length === 2 ? "are contract fixtures" : "is a contract fixture"}, not stored data. Run `,
          ` 此处展示的${joined}是契约示例，不是已存储数据。先运行 `,
        ),
      ),
      el("code", { text: "janus ingest" }),
      document.createTextNode(t(" to write prices, then ", " 写入行情，再运行 ")),
      el("code", { text: "janus features materialize --from-store --entity-id" }),
      document.createTextNode(" "),
    );
    commands.forEach((command, index) => {
      if (index > 0) banner.append(document.createTextNode(t(" and ", " 与 ")));
      banner.append(el("code", { text: command }));
    });
    banner.append(document.createTextNode(t(" to read stored panels.", " 读取已存储的面板。")));
    body.append(banner);
    const sampleActions = el("div", { class: "panel-actions" });
    sampleActions.append(
      el("button", {
        type: "button",
        text: t("Hide sample preview", "隐藏示例预览"),
        onclick: () => {
          state.overviewSample = false;
          loadOverview({ force: true });
        },
      }),
    );
    body.append(sampleActions);
  } else if (marketMissing || sectorMissing) {
    body.append(
      overviewSetupCard(data, {
        marketMissing,
        sectorMissing,
        observationCount,
        entityCount,
        entityRows,
      }),
    );
  }
  if (health) body.append(health);

  const calibration = data.calibration;
  const volatilityPercentile = market.volatility?.percentile;
  // A materialised vector carries the realised volatility the store could
  // compute; only a declared vector may carry a VIX level. Show whichever is
  // present, and name it, so a real panel never renders an unexplained dash.
  const hasVix = typeof market.volatility?.vix === "number";
  const volatilityValue = hasVix
    ? market.volatility.vix
    : market.volatility?.realized;
  const volatilityCaption = hasVix
    ? volatilityPercentile === undefined
      ? "VIX"
      : t(`VIX · ${pct(volatilityPercentile)} percentile`, `VIX · ${pct(volatilityPercentile)} 分位`)
    : volatilityPercentile === undefined
      ? t("realized volatility", "已实现波动率")
      : t(
          `realized · ${pct(volatilityPercentile)} percentile`,
          `已实现 · ${pct(volatilityPercentile)} 分位`,
        );
  const volatilityTone =
    typeof volatilityPercentile === "number" && volatilityPercentile >= 0.8
      ? "alert"
      : "amber";
  const kpis = el("div", { class: "desk-kpis" });
  const openMarket = () => {
    state.panelFixture = data.marketSample;
    state.panelId = "market";
    showView("panels");
  };
  kpis.append(
    deskKpi(
      t("regime", "状态"),
      regimeName(market.regime),
      marketError
        ? t(`read failed: ${market.message}`, `读取失败：${market.message}`)
        : marketMissing
          ? t("not materialized at this instant", "此时点未物化")
          : market.regime_stability === null || market.regime_stability === undefined
            ? t("rule-based label", "规则标签")
            : t(`stability ${num(market.regime_stability, 2)}`, `稳定性 ${num(market.regime_stability, 2)}`),
      "amber",
      openMarket,
      data.marketSample,
    ),
    deskKpi(
      t("breadth", "广度"),
      pct(market.breadth?.percent_above_ma),
      market.breadth?.mcclellan === undefined
        ? t("share above long MA", "高于长期均线的比例")
        : `McClellan ${num(market.breadth.mcclellan, 1)}`,
      null,
      openMarket,
      data.marketSample,
    ),
    deskKpi(
      t("volatility", "波动"),
      valueText(volatilityValue),
      volatilityCaption,
      volatilityTone,
      openMarket,
      data.marketSample,
    ),
    deskKpi(
      t("calibration", "校准"),
      calibration && calibration.n > 0 ? num(calibration.brier) : "—",
      calibration && calibration.n > 0
        ? t(`Brier over ${calibration.n} settled`, `Brier · ${calibration.n} 条已结算`)
        : t("no settled forecasts yet", "尚无已结算预测"),
      "teal",
      () => showView("calibration"),
    ),
    deskKpi(
      t("coverage", "覆盖"),
      // The number leads, like the other four KPIs: the 25px value column is
      // only wide enough for "126", and the unit is what overflowed.
      entityCount === null ? "—" : String(entityCount),
      data.incomplete ? t("Incomplete ledger", "账本数据不完整") : entityCount === null
        ? t("coverage index unavailable", "覆盖索引不可用")
        : t(
          `${entityCount === 1 ? "entity" : "entities"} · ${data.theses.length} theses · ${data.forecasts.length} probabilities`,
          `实体 · ${data.theses.length} 条信念 · ${data.forecasts.length} 个概率`,
        ),
      null,
      () => showView("entities"),
    ),
  );
  const records = head.querySelector(".records");
  const workspace = securityWorkspace(data);
  const marketSection = el("section", {class:"market-section"});
  body.append(kpis);
  if (workspace) body.append(workspace);
  if (data.incomplete) {
    records.replaceChildren(el("button", {
      class: "record-link", type: "button",
      text: t("Some ledger data could not be read. Retry →", "部分账本记录读取失败，重新加载 →"),
      onclick: () => loadOverview({force: true}),
    }));
  }
  body.append(records);
  body.append(marketSection);

  const grid = el("div", { class: "desk-grid" });

  const situation = deskCard({
    kicker: t("Regime model", "市场模型"),
    title: t("Situation", "态势"),
    className: "span-2",
    sample: data.marketSample,
    note: marketError && !sample
      ? t(`The market read failed: ${market.message}`, `大盘读取失败：${market.message}`)
      : data.marketSample
        ? t("Contract fixture, not stored data. Ingest prices and materialize panel:market to replace it.", "契约示例，不是已存储数据。写入行情并物化 panel:market 后替换。")
        : marketMissing && !sample
          ? t("No market vector is materialized at this instant. The setup card above shows the command that writes it.", "此时点没有已物化的大盘向量。上方设置卡给出了写入命令。")
          : t("Index levels are the materialization's own values, not a live quote.", "指数点位来自物化结果本身，不是实时报价。"),
  });
  const indices = market.indices || {};
  const indexRow = el("div", { class: "index-row" });
  const names = Object.keys(indices).sort();
  if (names.length === 0) {
    indexRow.append(el("p", { class: "empty", text: t("No index values in this payload.", "此载荷没有指数数值。") }));
  }
  for (const name of names) {
    indexRow.append(
      el("div", { class: "index-tile" },
        el("span", { class: "kicker", text: name }),
        el("strong", { text: valueText(indices[name]) }),
      ),
    );
  }
  situation.classList.replace("span-2", "situation");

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
    block.append(el("p", { class: "kicker", text: t("regime probabilities", "状态概率") }));
    const list = el("div", { class: "regime-list" });
    for (const name of probNames) {
      const value = Math.max(0, probabilities[name] || 0);
      const row = el("div", { class: "regime-row", dataset: { regime: name } });
      row.append(
        el("span", { class: "regime-name", text: regimeName(name) }),
        el("progress", {
          max: "100",
          value: (value * 100).toFixed(1),
          "aria-label": t(`${name} ${pct(value)}`, `${name} ${pct(value)}`),
        }),
        el("span", { class: "regime-pct", text: pct(value) }),
      );
      list.append(row);
    }
    block.append(list);
    if (market.regime_model) {
      block.append(el("p", { class: "desk-note", text: t(`model ${market.regime_model}`, `模型 ${market.regime_model}`) }));
    }
    situation.append(block);
  }

  situation.append(indexRow);
  const meters = el("div", { class: "meter-row" });
  if (market.breadth?.percent_above_ma !== undefined) {
    meters.append(
      meter(
        t("breadth", "广度"),
        market.breadth.percent_above_ma,
        t("Share of constituents above their long moving average.", "高于长期均线的成分股比例。"),
      ),
    );
  }
  if (market.volatility?.percentile !== undefined) {
    meters.append(
      meter(
        t("volatility percentile", "波动分位"),
        market.volatility.percentile,
        t("Where current volatility sits in its own history.", "当前波动率在其自身历史中的位置。"),
        volatilityTone,
      ),
    );
  }
  if (meters.childElementCount > 0) situation.append(meters);


  const calibrationCard = deskCard({
    kicker: t("Track record", "历史计分"),
    title: t("Calibration", "校准"),
  });
  if (calibration && calibration.n > 0) {
    calibrationCard.append(
      el("dl", { class: "cal-strip desk-cal-strip" },
        el("div", {}, el("dt", { text: t("brier", "Brier") }), el("dd", { text: num(calibration.brier) })),
        el("div", {}, el("dt", { text: t("ece", "ECE") }), el("dd", { text: num(calibration.ece) })),
        el("div", {}, el("dt", { text: t("settled", "已结算") }), el("dd", { text: String(calibration.n) })),
      ),
    );
    const curve = reliabilityChart(data.asOf, calibration.reliability || [], reliabilityLabels());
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
        text: t("Open calibration →", "打开校准 →"),
        onclick: () => showView("calibration"),
      }),
    );
  } else {
    calibrationCard.append(
      el("p", { class: "page-note", text: t("Record an outcome to see how your forecasts compare with observed frequencies.", "尚无已结算预测。记录结果后，即可对比预测概率与实际发生频率。") }),
      el("aside", { class: "score-guide" },
        el("b", { text: t("What does 70% mean?", "70% 的判断，准吗？") }),
        el("p", { text: t("Across many forecasts assigned 70%, the event should happen about 7 times in 10. The closer the observed rate is to 70%, the better calibrated that group is.", "把所有给出 70% 概率的预测放在一起。样本足够多时，实际发生的比例越接近七成，这组预测的校准就越好。") }),
      ),
      el("button", {
        type: "button",
        class: "text-link",
        text: t("Open calibration →", "打开校准 →"),
        onclick: () => showView("calibration"),
      }),
    );
  }


  const rotation = deskCard({
    kicker: t("Relative rotation", "相对轮动"),
    title: t("Sector map", "行业地图"),
    className: "span-2",
    sample: data.sectorSample,
    note: t("RS ratio against RS momentum, both centred on 100. Bubble area grows with breadth. Top-right leads; bottom-left lags.", "相对强弱比对相对动量，两者均以 100 为中心。气泡面积随广度增长。右上领先，左下落后。"),
  });
  const rotationView = rotationChart(Array.isArray(sector.sectors) ? sector.sectors : []);
  if (rotationView.state === "ok") {
    const canvas = el("div", { class: "chart-canvas" });
    canvas.innerHTML = rotationView.svg;
    const map = sectorExplorer(rotationView, canvas);
    const table = rotationLegend(rotationView);
    const toggle = el("div", { class: "switch-view" });
    for (const [label, target] of [[t("Map", "图表"), map], [t("Table", "明细"), table]]) {
      const button = el("button", { type: "button", text: label });
      button.addEventListener("click", () => {
        map.hidden = target !== map;
        table.hidden = target !== table;
        for (const option of toggle.children) option.setAttribute("aria-pressed", String(option === button));
      });
      toggle.append(button);
    }
    toggle.firstChild.click();
    rotation.querySelector("header").append(toggle);
    rotation.append(map, table,
      el("details", { class: "source-detail" },
        el("summary", { text: t("Benchmark · ", "基准 · ") + (sector.benchmark || "—") + "   /   " + displayStamp(sector.as_of || data.asOf) }),
        el("span", { class: "digest", text: t(`features ${String(sector.features_hash || "—")}`, `特征 ${String(sector.features_hash || "—")}`) }),
        rotation.querySelector(".desk-note"),
      ),
    );
  } else {
    rotation.append(el("p", { class: "empty", text: rotationView.message }));
  }
  grid.append(rotation, situation);
  grid.append(calibrationCard);

  const watch = deskCard({
    kicker: t("Watchlist", "关注列表"),
    title: t("Entities", "实体"),
    note: state.watchlist.length > OVERVIEW_WATCH_LIMIT
      ? t(`Showing the first ${OVERVIEW_WATCH_LIMIT} of ${state.watchlist.length} entities. Counts are the rows visible at this instant, not the store's current totals.`, `显示前 ${OVERVIEW_WATCH_LIMIT} 个实体，共 ${state.watchlist.length} 个。计数是此刻可见的行，不是存储的当前总量。`)
      : t("Counts are the rows visible at this instant, not the store's current totals.", "计数是此刻可见的行，不是存储的当前总量。"),
  });
  if (data.briefs.length === 0) {
    const suggestions = visibleEntitySuggestions(entityRows);
    const examples = el("div", { class: "examples" },
      ...suggestions.map((entity) =>
        el("button", {
          type: "button",
          text: entity,
          onclick: () => addEntity(entity),
        }),
      ),
      el("a", { class: "text-link", href: "#/entities", text: t("Browse entities →", "浏览实体 →") }),
    );
    watch.append(
      el("p", { class: "page-note", text: t("No entity is pinned. Use Watchlist to add a ticker to keep its record on the desk; the full coverage list lives under Entities.", "没有关注任何实体。点击「自选」添加标的，或在「研究标的」浏览所有记录。") }),
      examples,
    );
    if (suggestions.length === 0) {
      watch.append(
        el("p", { class: "page-note" },
          document.createTextNode(t("No entity has a stored row at this cut. Start with ", "此时点没有实体存有数据。从这里开始：")),
          el("code", { text: "janus quickstart --real" }),
        ),
      );
    }
  } else {
    const list = el("ul", { class: "watch-table" });
    for (const entry of data.briefs) {
      const brief = entry.brief;
      const item = el("li", {});
      if (!brief) {
        item.append(
          el("span", { class: "watch-name", text: entry.entity }),
          el("span", { class: "watch-error", text: entry.error?.message || t("unreadable", "无法读取") }),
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
            "aria-label": t(`Open ${entry.entity}`, `打开 ${entry.entity}`),
          },
            el("span", { class: "watch-name", text: entry.entity }),
            el("span", { class: "watch-meta", text: t(`${indexRow?.observations ?? observations.length} obs`, `${indexRow?.observations ?? observations.length} 观察`) }),
            el("span", { class: "watch-meta", text: t(`${indexRow?.theses ?? theses.length} theses`, `${indexRow?.theses ?? theses.length} 信念`) }),
            el("span", { class: "watch-meta", text: t(`${indexRow?.forecasts ?? probabilities.length} probs`, `${indexRow?.forecasts ?? probabilities.length} 概率`) }),
          ),
        );
        item.append(
          el("span", {
            class: "watch-latest",
            text: indexRow?.last_published_at
              ? `${indexRow.last_kind || t("row", "记录")} · ${displayDate(indexRow.last_published_at)}`
              : latest
                ? `${latest.kind} · ${displayDate(latest.published_at)}`
                : t("no observations at this cut", "此时点没有观察"),
          }),
        );
      }
      list.append(item);
    }
    watch.append(list);
    watch.append(el("a", { class: "text-link", href: "#/entities", text: t("All entities →", "全部实体 →") }));
  }
  const coverage = deskCard({
    kicker: t("Coverage", "覆盖"),
    title: t("Latest stored rows", "最近存储行"),
  });
  if (entityRows.length === 0) {
    coverage.append(
      el("p", {
        class: "page-note",
        text: entityCount === null
          ? t("The coverage index is unavailable at this cut. The desk does not guess entity names.", "此时点覆盖索引不可用。研究台不会猜测实体名称。")
          : t("No entity has a stored row at this cut.", "此时点没有实体拥有存储行。"),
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
          el("span", { class: "coverage-meta", text: `${row.last_kind || t("row", "记录")} · ${displayDate(row.last_published_at)}` }),
          el("span", { class: "coverage-counts", text: t(`${row.observations} obs · ${row.theses} beliefs`, `${row.observations} 观察 · ${row.theses} 信念`) }),
        ),
      );
    }
    coverage.append(list);
  }
  coverage.append(
    el("a", { class: "text-link", href: "#/entities", text: t("Browse coverage →", "浏览覆盖 →") }),
  );


  const deskRail = el("div", { class: "desk-rail" });
  deskRail.append(watch, coverage);
  grid.append(deskRail);

/* A first read, not a scroll. The ledger is the full list. */
const ALERT_LIMIT = 8;

function beliefRow(thesis, forecasts, withFalsifier = false) {
  const related = forecasts.filter((forecast) => forecast.thesis_id === thesis.id);
  const item = el("li", {});
  item.append(
    el("time", { datetime: thesis.created_at, text: displayDate(thesis.created_at) }),
    el("div", { class: "belief-body" },
      el("p", { class: "belief-statement" },
        el("a", { href: `#/thesis/${encodeURIComponent(thesis.id)}`, text: thesis.statement }),
      ),
      el("div", { class: "entry-meta" },
        el("a", { href: `#/entity/${encodeURIComponent(thesis.entity_id)}`, text: thesis.entity_id || "—" }),
        el("span", { text: thesis.horizon || t("no horizon", "无期限") }),
        el("span", { text: t(`${related.length} probs`, `${related.length} 概率`) }),
        el("span", { class: "tag", dataset: { status: thesis.status }, text: statusLabel(thesis.status) }),
      ),
      withFalsifier && thesis.falsifiers && thesis.falsifiers.length
        ? el("p", { class: "belief-falsifier" },
            el("span", { class: "kicker", text: t("retired if ", "反证条件 ") }),
            thesis.falsifiers[0],
            thesis.falsifiers.length > 1
              ? el("span", { class: "belief-falsifier-more", text: t(`+${thesis.falsifiers.length - 1} more`, `另 ${thesis.falsifiers.length - 1} 条`) })
              : null,
          )
        : null,
    ),
  );
  return item;
}

  // A belief alert is a status the ledger recorded, not a price move. The
  // latest-five card below shows recency, so a weakened belief written last
  // month was buried under four active ones written yesterday. This card is
  // the only desk surface that names the beliefs asking for attention.
  const alerts = deskCard({
    kicker: t("Attention", "需要关注"),
    title: t("Belief alerts", "信念提醒"),
    className: "full",
    note: t("A belief is alerting when its recorded status is strengthened or weakened at this cut. The list is read from the same ledger; it is not a notification service.", "当信念记录的状态为增强或减弱时，它处于提醒状态。此列表读取同一账本，不是通知服务。"),
  });
  const alerting = [...data.theses]
    .filter((thesis) => thesis.status === "weakened" || thesis.status === "strengthened")
    .sort((a, b) => {
      const rank = (status) => (status === "weakened" ? 0 : 1);
      const byRank = rank(a.status) - rank(b.status);
      return byRank !== 0 ? byRank : String(b.created_at).localeCompare(String(a.created_at));
    });
  if (data.theses.length === 0) {
    alerts.append(
      el("p", { class: "page-note", text: t("No belief is visible at this cut. The desk does not invent one to fill the alert list.", "此时点没有可见信念。研究台不会为了填满提醒列表而虚构一条。") }),
    );
  } else if (alerting.length === 0) {
    alerts.append(
      el("p", { class: "page-note", text: t(`${data.theses.length} ${data.theses.length === 1 ? "belief is" : "beliefs are"} stored at this cut, but none is strengthened or weakened. A belief enters this list only when the ledger records a status change.`, `此时点存有 ${data.theses.length} 条信念，但没有一条处于增强或减弱状态。只有当账本记录状态变化时，信念才会进入此列表。`) }),
    );
  } else {
    // A desk card is a first read, not a scroll: cap it and say which slice
    // of the list is drawn. The ledger keeps the rest.
    const shown = alerting.slice(0, ALERT_LIMIT);
    alerts.append(
      el("p", {
        class: "desk-note",
        text: alerting.length > shown.length
          ? t(`${alerting.length} alerting of ${data.theses.length} visible ${data.theses.length === 1 ? "belief" : "beliefs"} · showing 1–${shown.length} · weakened first`, `${data.theses.length} 条可见信念中有 ${alerting.length} 条提醒 · 显示第 1–${shown.length} 条 · 减弱优先`)
          : t(`${alerting.length} alerting of ${data.theses.length} visible ${data.theses.length === 1 ? "belief" : "beliefs"} · weakened first`, `${data.theses.length} 条可见信念中有 ${alerting.length} 条提醒 · 减弱优先`),
      }),
    );
    const list = el("ol", { class: "belief-list" });
    for (const thesis of shown) {
      list.append(beliefRow(thesis, data.forecasts, true));
    }
    alerts.append(list);
  }
  alerts.append(
    el("button", {
      type: "button",
      class: "text-link",
      text: t("Open the ledger →", "打开账本 →"),
      onclick: () => showView("ledger"),
    }),
  );
  grid.append(alerts);

  const recent = deskCard({
    kicker: t("The ledger", "账本"),
    title: t("Latest beliefs", "最近的研究判断"),
    className: "full",
  });
  const sorted = [...data.theses]
    .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
    .slice(0, 5);
  if (sorted.length === 0) {
    recent.append(
      el("p", { class: "page-note", text: t("No thesis is visible at this cut. The ledger records beliefs; it does not invent one to fill the page.", "当前时点还没有研究判断。选择其他日期，或打开账本查看记录。") }),
    );
  } else {
    const list = el("ol", { class: "belief-list" });
    for (const thesis of sorted) {
      list.append(beliefRow(thesis, data.forecasts));
    }
    recent.append(list);
  }
  recent.append(
    el("button", {
      type: "button",
      class: "text-link",
      text: t("Open the ledger →", "打开账本 →"),
      onclick: () => showView("ledger"),
    }),
  );
  recent.classList.replace("full", "span-2");
  grid.insertBefore(recent, calibrationCard);
  deskRail.classList.add("full");

  marketSection.append(grid);
}

/* ------------------------------------------------------------------ calibration */

async function loadCalibration({ force = false } = {}) {
  if (state.calibration && !force) {
    renderCalibration();
    return;
  }
  setStatus(() => t("Reading calibration…", "正在读取校准…"));
  /* Calibration is drawn from settled forecasts, so it is cut at the same
   * selector the reliability diagram will name. `selectedAsOf()` is a full ISO
   * instant; the chart refuses a missing or timezone-less value on its own. */
  const asOf = selectedAsOf();
  try {
    const report = await api(`/api/calibrate?as_of=${encodeURIComponent(asOf)}`);
    state.calibration = { ...report, as_of: asOf };
    renderCalibration();
    setStatus(
      () =>
        state.calibration.n > 0
          ? t(
              `Calibration over ${state.calibration.n} settled forecasts at ${displayStamp(asOf)}`,
              `校准基于 ${state.calibration.n} 条已结算预测 · 时点 ${displayStamp(asOf)}`,
            )
          : t("Calibration has no settled forecasts yet.", "校准还没有已结算预测。"),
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
      el("p", { class: "lede", text: t("No settled forecasts yet.", "尚无已结算预测。") }),
      el("p", { class: "empty", text: t("Brier score is the mean squared error of a probability; ECE is the gap between stated confidence and observed frequency. Both need outcomes, so this page stays empty until a forecast is settled. An empty curve would be a drawing, not a measurement.", "Brier 分数是概率的均方误差；ECE 是陈述置信度与实际频率之间的差距。两者都需要结果，因此在有预测结算之前本页保持为空。空曲线只是图形，不是测量。") }),
    );
    return;
  }

  const head = el("dl", { class: "cal-head" });
  for (const [label, value, suffix] of [
    [t("settled", "已结算"), String(report.n), t(" forecasts", " 条预测")],
    [t("brier", "Brier"), num(report.brier), ""],
    [t("log loss", "对数损失"), num(report.log_loss), ""],
    [t("ece", "ECE"), num(report.ece), ""],
  ]) {
    head.append(
      el("div", {},
        el("dt", { text: label }),
        el("dd", { text: value }, suffix ? el("small", { text: suffix }) : null),
      ),
    );
  }
  body.append(head);

  const curve = reliabilityChart(selectedAsOf(), report.reliability || [], reliabilityLabels());
  const curveSection = el("section", { class: "cal-section" });
  curveSection.append(el("h3", { text: t("Reliability diagram", "可靠性图") }));
  if (curve.state === "ok") {
    const figure = el("figure", { class: "chart-card reliability" });
    const canvas = el("div", { class: "chart-canvas narrow" });
    canvas.innerHTML = curve.svg;
    figure.append(
      canvas,
      el("figcaption", { class: "chart-caption" },
        el("span", {
          text: t(`${curve.points} populated ${curve.points === 1 ? "bucket" : "buckets"}; dot size is settled forecasts.`, `${curve.points} 个非空分桶；圆点大小表示已结算预测数。`),
        }),
        el("span", { text: t("Above the diagonal: underconfident. Below: overconfident.", "对角线之上：信心不足。之下：过度自信。") }),
      ),
    );
    curveSection.append(figure);
  } else {
    curveSection.append(el("p", { class: "empty", text: curve.message }));
  }
  const guide = el("aside", { class: "cal-section cal-guide" });
  guide.append(
    el("h3", { text: t("How to read it", "如何阅读") }),
    el("p", { class: "page-note", text: t("Each dot is one probability bucket. Its x is the probability the ledger stated; its y is the frequency that actually happened. A bucket with no settled forecast is absent, never drawn at zero.", "每个圆点是一个概率分桶。横轴是账本陈述的概率，纵轴是实际发生的频率。没有已结算预测的分桶不会出现，也绝不会画在零位。") }),
    el("dl", { class: "provenance" },
      el("div", {}, el("dt", { text: t("brier", "Brier") }), el("dd", { text: t("mean squared error of the stated probability; lower is better", "陈述概率的均方误差；越低越好") })),
      el("div", {}, el("dt", { text: t("ece", "ECE") }), el("dd", { text: t("expected calibration error; the average gap between stated and observed", "期望校准误差；陈述与实际之间的平均差距") })),
      el("div", {}, el("dt", { text: t("gap", "差距") }), el("dd", { text: t("observed minus stated; positive means underconfident", "实际减陈述；正值表示信心不足") })),
    ),
  );
  const figureRow = el("div", { class: "cal-figure-row" });
  figureRow.append(curveSection, guide);
  body.append(figureRow);

  const buckets = (report.reliability || []).filter((bucket) => bucket.count > 0);
  const section = el("section", { class: "cal-section" });
  section.append(el("h3", { text: t("Reliability buckets", "可靠性分桶") }));
  if (buckets.length === 0) {
    section.append(el("p", { class: "empty", text: t("No populated bucket.", "没有非空分桶。") }));
  } else {
    const table = el("table");
    table.append(
      el("thead", {}, el("tr", {},
        el("th", { text: t("bucket", "分桶") }),
        el("th", { class: "num", text: "n" }),
        el("th", { class: "num", text: t("mean probability", "平均概率") }),
        el("th", { class: "num", text: t("observed frequency", "实际频率") }),
        el("th", { class: "num", text: t("gap", "差距") }),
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

  for (const [key, title, field] of [
    ["by_horizon", t("By horizon", "按期限"), t("horizon", "期限")],
    ["by_regime", t("By regime", "按状态"), t("regime", "状态")],
    ["by_persona", t("By persona", "按角色"), t("persona", "角色")],
  ]) {
    const groups = report[key] || {};
    const entries = Object.entries(groups);
    const part = el("section", { class: "cal-section" });
    part.append(el("h3", { text: title }));
    if (entries.length === 0) {
      part.append(el("p", { class: "empty", text: t("No settled slice in this dimension.", "此维度没有已结算切片。") }));
    } else {
      const table = el("table");
      table.append(
        el("thead", {}, el("tr", {},
          el("th", { text: field }),
          el("th", { class: "num", text: "n" }),
          el("th", { class: "num", text: t("brier", "Brier") }),
          el("th", { class: "num", text: t("ece", "ECE") }),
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
    ["overview", t("The desk", "研究台"), t("market state, rotation, latest beliefs", "市场状态、轮动、最近的研究判断")],
    ["entities", t("Entities", "实体"), t("coverage at this cut", "此刻覆盖")],
    ["ledger", t("Ledger", "账本"), t("every belief, one page", "每条信念，同一页")],
    ["calibration", t("Calibration", "校准"), t("how earlier probabilities scored", "早先概率的计分")],
  ]) {
    if (match(label) || match(hint)) rows.push({ kind: "view", id: view, label, hint });
  }
  for (const panel of ["market", "sector", "stock"]) {
    if (match(panel) || match("panel")) {
      rows.push({ kind: "panel", id: panel, label: t(`${panel} panel`, `${panelLabel(panel)}面板`), hint: t("materialized features", "已物化特征") });
    }
  }
  if (index) {
    for (const entity of index.entities) {
      if (!match(entity.entity_id)) continue;
      rows.push({
        kind: "entity",
        id: entity.entity_id,
        label: entity.entity_id,
        hint: t(`${entity.observations} obs · ${entity.theses} beliefs · ${entity.forecasts} probs`, `${entity.observations} 观察 · ${entity.theses} 信念 · ${entity.forecasts} 概率`),
      });
    }
    for (const thesis of index.theses) {
      if (!match(thesis.statement) && !match(thesis.entity_id) && !match(thesis.id)) continue;
      rows.push({
        kind: "thesis",
        id: thesis.id,
        entity: thesis.entity_id,
        label: thesis.statement,
        hint: `${thesis.entity_id} · ${statusLabel(thesis.status)} · ${thesis.horizon}`,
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
    paletteResults.append(el("p", { class: "palette-empty", text: t("Reading the ledger…", "正在读取账本…") }));
    return;
  }
  if (paletteRows.length === 0) {
    paletteResults.append(
      el("p", { class: "palette-empty", text: t("No match at this cut. Search does not invent an entity or a belief.", "此时点没有匹配。搜索不会虚构实体或信念。") }),
    );
    return;
  }
  let lastKind = null;
  paletteRows.forEach((row, position) => {
    if (row.kind !== lastKind) {
      const title =
        row.kind === "view" ? t("Sections", "栏目")
        : row.kind === "panel" ? t("Panels", "面板")
        : row.kind === "entity" ? t("Entities", "实体")
        : t("Beliefs", "信念");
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
  paletteResults.replaceChildren(el("p", { class: "palette-empty", text: t("Reading the ledger…", "正在读取账本…") }));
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

function viewTitle(view) {
  return {
    overview: t("The desk", "研究台"),
    entities: t("Entities", "实体"),
    entity: t("Entity", "实体"),
    thesis: t("Belief", "信念"),
    ledger: t("Ledger", "账本"),
    panels: t("Panels", "面板"),
    calibration: t("Calibration", "校准"),
  }[view] || "Janus";
}

function navViewFor(view) {
  if (view === "entity") return "entities";
  if (view === "thesis") return "ledger";
  return view;
}

function syncTitle() {
  const view = state.view;
  document.title =
    view === "entity" && state.entity ? `${state.entity} — Janus`
    : `${viewTitle(view)} — Janus`;
}

function showView(view, { fromHash = false } = {}) {
  state.view = view;
  setStatus(() => "");
  const activeView = navViewFor(view);
  for (const button of document.querySelectorAll(".tabs button[data-view]")) {
    const active = button.dataset.view === activeView;
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const section of document.querySelectorAll(".view")) {
    section.hidden = section.id !== `view-${view}`;
  }
  syncTitle();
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
  // A preview belongs to the instant it was requested at. Moving the cut back
  // to live reads must never keep drawing the sample over newer real rows.
  state.overviewSample = false;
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
  resetEntityWindow();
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

/* preferences: language and theme */
for (const button of document.querySelectorAll("[data-locale-btn]")) {
  button.addEventListener("click", () => setLocale(button.dataset.localeBtn));
  if (button.dataset.localeBtn === locale) button.setAttribute("aria-pressed", "true");
}
$("#theme-toggle")?.addEventListener("click", () => {
  setTheme(theme === "dark" ? "light" : "dark");
});

/* ledger filters */
$("#ledger-filter").addEventListener("change", () => {
  state.ledgerPage = 0;
  renderLedger();
});
$("#ledger-entity").addEventListener("change", (event) => {
  state.ledgerEntity = event.target.value;
  state.ledgerPage = 0;
  renderLedger();
});
let ledgerTimer = null;
$("#ledger-search").addEventListener("input", (event) => {
  state.ledgerQuery = event.target.value;
  state.ledgerPage = 0;
  clearTimeout(ledgerTimer);
  ledgerTimer = setTimeout(renderLedger, 120);
});

setChartLocale(locale);
syncStaticText();
readURL();
syncURL();
renderWatchlist();
if (!getToken()) {
  // The proxy may still inject a token; do not block the first read.
  setStatus(() => t("Same-origin deployments connect automatically. Local use reads a bearer token.", "同源部署会自动连接。本地使用需要读取持有者令牌。"));
}
showView(state.view, { fromHash: true });

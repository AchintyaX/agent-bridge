// agent-bridge web dashboard. A thin client of the local Bridge HTTP API (see docs/api.md).
//
// Security: every string inside a task (description, docs entries, activity, error text) is written
// by a worker or a caller, so it is untrusted. The DOM is built with createElement + textContent
// only. The only piece of data ever used in a URL, a hash or an attribute is the task id, and only
// after it matches TASK_ID_RE. Class names derived from data come from fixed allow-lists.

const TASK_ID_RE = /^t-[0-9a-f]{8}$/;

const STATE_LABELS = {
  queued: "Queued",
  running: "Running",
  verifying: "Verifying",
  merging: "Merging",
  succeeded: "Succeeded",
  failed: "Failed",
  cancelled: "Cancelled",
  needs_user: "Needs you",
};
const HARNESS_LABELS = { "claude-code": "Claude Code", cursor: "Cursor", pi: "Pi", codex: "Codex" };
const TERMINAL_STATES = new Set(["succeeded", "failed", "cancelled", "needs_user"]);
const ACTIVITY_KINDS = new Set(["init", "text", "tool_started", "tool_completed", "notice", "result", "other"]);

const ACTIVITY_POLL_MS = 2000;
const SIGNED_OUT_RETRY_MS = 5000;
const DETAIL_REFRESH_DEBOUNCE_MS = 250;
const THEME_KEY = "agent-bridge.theme";
const FILTER_KEY = "agent-bridge.filter";

// ---------------------------------------------------------------- small helpers

const $ = (id) => document.getElementById(id);

/** createElement with a class and optional text. Text always goes through textContent. */
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function append(parent, ...children) {
  for (const c of children) if (c) parent.appendChild(c);
  return parent;
}

function isValidId(id) {
  return typeof id === "string" && TASK_ID_RE.test(id);
}

function taskHref(id) {
  return isValidId(id) ? "#/tasks/" + id : "#/";
}

function stateClass(state) {
  return Object.hasOwn(STATE_LABELS, state) ? state : "unknown";
}

function stateLabel(state) {
  return Object.hasOwn(STATE_LABELS, state) ? STATE_LABELS[state] : "Unknown";
}

/** "claude-code" -> "Claude Code"; an unknown harness id is shown as sent. */
function harnessLabel(harness) {
  return Object.hasOwn(HARNESS_LABELS, harness) ? HARNESS_LABELS[harness] : str(harness);
}

function isTerminalState(state) {
  return TERMINAL_STATES.has(state);
}

function str(v) {
  return typeof v === "string" ? v : v === null || v === undefined ? "" : String(v);
}

function firstLine(text, max = 100) {
  const line = str(text).trim().split("\n", 1)[0] || "";
  return line.length > max ? line.slice(0, max - 1) + "…" : line;
}

/** Accepts epoch seconds, epoch milliseconds or an ISO-8601 string. Returns ms or NaN. */
function toMs(v) {
  if (typeof v === "number" && Number.isFinite(v)) return v < 1e12 ? v * 1000 : v;
  if (typeof v === "string" && v) {
    const n = Number(v);
    if (Number.isFinite(n)) return toMs(n);
    return Date.parse(v);
  }
  return NaN;
}

function relTime(ms) {
  if (!Number.isFinite(ms)) return "";
  let s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 5) return "just now";
  if (s < 60) return s + "s ago";
  let m = Math.floor(s / 60);
  if (m < 60) return m + "m ago";
  const h = Math.floor(m / 60);
  m %= 60;
  if (h < 24) return h + "h " + (m ? m + "m " : "") + "ago";
  const d = Math.floor(h / 24);
  s = h % 24;
  return d + "d " + (s ? s + "h " : "") + "ago";
}

function absTime(ms) {
  return Number.isFinite(ms) ? new Date(ms).toLocaleString() : "";
}

function formatDuration(sec) {
  if (typeof sec !== "number" || !Number.isFinite(sec)) return "—";
  if (sec < 1) return Math.round(sec * 1000) + " ms";
  if (sec < 60) return sec.toFixed(1) + " s";
  return Math.floor(sec / 60) + "m " + Math.round(sec % 60) + "s";
}

function storageGet(key) {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key, value) {
  try {
    if (value === null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, value);
  } catch {
    /* storage disabled: the choice just isn't remembered */
  }
}

function announce(text) {
  const a = $("announcer");
  a.textContent = "";
  // A fresh text node after a tick makes screen readers repeat identical messages.
  setTimeout(() => {
    a.textContent = text;
  }, 30);
}

/** A span whose text is a live relative time ("3m ago"); refreshed by the 1 s ticker. */
const liveTimes = new WeakMap();
function ageSpan(ms, prefix = "") {
  const span = el("span", "age");
  span.dataset.live = "1";
  liveTimes.set(span, { ms, prefix });
  span.textContent = prefix + relTime(ms);
  if (Number.isFinite(ms)) span.title = absTime(ms);
  return span;
}

function tickTimes() {
  for (const span of document.querySelectorAll(".age[data-live]")) {
    const t = liveTimes.get(span);
    if (t) span.textContent = t.prefix + relTime(t.ms);
  }
}

async function copyText(text, button) {
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    const ta = el("textarea", "visually-hidden");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    ta.remove();
  }
  const old = button.dataset.label || button.textContent;
  button.dataset.label = old;
  button.textContent = ok ? "Copied" : "Copy failed";
  announce(ok ? "Copied to clipboard" : "Could not copy");
  setTimeout(() => {
    button.textContent = button.dataset.label;
  }, 1500);
}

function copyButton(text, label = "Copy") {
  const b = el("button", "pill pill-small", label);
  b.type = "button";
  b.addEventListener("click", () => copyText(text, b));
  return b;
}

/** Detail re-renders replace nodes; these keys (kept in JS, never in attributes) let focus survive. */
const focusKeys = new WeakMap();
function focusKey(node, key) {
  focusKeys.set(node, key);
  return node;
}

function badge(state, large = false) {
  return el("span", "badge badge-" + stateClass(state) + (large ? " badge-large" : ""), stateLabel(state));
}

// ---------------------------------------------------------------- API

class SignedOut extends Error {}

/** fetch() against the same origin with the session cookie. 401 anywhere means signed out. */
async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    cache: "no-store",
    ...options,
    headers: { Accept: "application/json", ...(options.headers || {}) },
  });
  if (res.status === 401) {
    goSignedOut();
    throw new SignedOut();
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  return { status: res.status, ok: res.ok, data };
}

// ---------------------------------------------------------------- state

const state = {
  conn: "connecting", // connecting | live | reconnecting | signedout
  tasks: new Map(), // id -> summary (with _createdMs)
  filter: storageGet(FILTER_KEY) === "all" ? "all" : "active",
  route: { kind: "list" }, // {kind:"list"} | {kind:"task", id} | {kind:"bad"}
  es: null,
  backoffMs: 1000,
  reconnectTimer: null,
  signedOutTimer: null,
};

/** Per-open-task view state. Replaced whenever the route changes to another task. */
let view = null;

function newView(id) {
  return {
    id,
    gen: Symbol(id),
    data: null,
    dataSig: "",
    lastSummarySig: "",
    notFound: false,
    loadError: "",
    cancel: "idle", // idle | confirm | busy
    cancelError: "",
    open: new Map(), // details key -> bool (user choices survive re-renders)
    activitySig: "",
    follow: true,
    activityTimer: null,
    refreshTimer: null,
    focusOnRender: false,
    els: null,
  };
}

function normalizeSummary(raw, receivedAt) {
  if (!raw || typeof raw !== "object" || !isValidId(raw.id)) return null;
  const t = { ...raw };
  // Prefer the server's created_at: it is stable across updates, so ordering and the card
  // signature don't jitter. age_s (relative to this clock) is only a fallback.
  const parsed = toMs(raw.created_at);
  if (Number.isFinite(parsed)) {
    t._createdMs = parsed;
  } else if (typeof raw.age_s === "number" && Number.isFinite(raw.age_s)) {
    const derived = receivedAt - raw.age_s * 1000;
    // Keep the earlier estimate when it is within network jitter, so the card stays put.
    const prev = state.tasks.get(raw.id);
    t._createdMs = prev && Math.abs(prev._createdMs - derived) < 2000 ? prev._createdMs : derived;
  } else {
    t._createdMs = NaN;
  }
  t._terminal = typeof raw.terminal === "boolean" ? raw.terminal : isTerminalState(raw.state);
  return t;
}

function summarySig(t) {
  if (!t) return "";
  return JSON.stringify([t.state, t.updated_at, t.entries, t.last_entry, t.error, t.merged_commit]);
}

function applySnapshot(list) {
  const now = Date.now();
  const next = new Map();
  if (Array.isArray(list)) {
    for (const raw of list) {
      const t = normalizeSummary(raw, now);
      if (t) next.set(t.id, t);
    }
  }
  state.tasks = next;
  state.backoffMs = 1000;
  renderList();
  if (view) scheduleDetailRefresh(0);
}

function applyTask(raw) {
  const t = normalizeSummary(raw, Date.now());
  if (!t) return;
  state.tasks.set(t.id, t);
  renderList();
  if (view && view.id === t.id && summarySig(t) !== view.lastSummarySig) scheduleDetailRefresh();
}

// ---------------------------------------------------------------- connection

const CONN_LABELS = {
  connecting: "Connecting",
  live: "Live",
  reconnecting: "Reconnecting",
  signedout: "Signed out",
};

function setConn(c) {
  if (state.conn === c) return;
  state.conn = c;
  const box = $("conn");
  box.dataset.conn = c;
  $("conn-label").textContent = CONN_LABELS[c];
  box.title = c === "live" ? "Receiving live updates" : CONN_LABELS[c];
}

function closeStream() {
  if (state.es) {
    state.es.close();
    state.es = null;
  }
  clearTimeout(state.reconnectTimer);
  state.reconnectTimer = null;
}

function openStream() {
  closeStream();
  const es = new EventSource("/api/events", { withCredentials: true });
  state.es = es;
  es.addEventListener("open", () => {
    if (state.es === es) setConn("live");
  });
  es.addEventListener("snapshot", (ev) => {
    if (state.es !== es) return;
    setConn("live");
    const data = parseJSON(ev.data);
    applySnapshot(data && data.tasks);
  });
  es.addEventListener("task", (ev) => {
    if (state.es !== es) return;
    applyTask(parseJSON(ev.data));
  });
  es.addEventListener("ping", () => {
    if (state.es === es && state.conn !== "live") setConn("live");
  });
  es.addEventListener("error", () => {
    if (state.es !== es) return;
    if (es.readyState === EventSource.CLOSED) {
      // The browser gave up (non-200 answer, e.g. 401 after a server restart). Find out why.
      es.close();
      state.es = null;
      setConn("reconnecting");
      scheduleReconnect();
    } else {
      setConn("reconnecting"); // EventSource retries on its own
    }
  });
}

function parseJSON(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function scheduleReconnect() {
  clearTimeout(state.reconnectTimer);
  const wait = state.backoffMs;
  state.backoffMs = Math.min(state.backoffMs * 2, 15000);
  state.reconnectTimer = setTimeout(connect, wait);
}

/** Check the session with a plain GET (EventSource can't see status codes), then stream. */
async function connect() {
  if (state.conn === "signedout") return;
  try {
    const { ok, data } = await api("/api/tasks?scope=all");
    if (!ok) throw new Error("bad status");
    applySnapshot(data && data.tasks);
    openStream();
  } catch (e) {
    if (e instanceof SignedOut) return;
    setConn("reconnecting");
    scheduleReconnect();
  }
}

function goSignedOut() {
  if (state.conn === "signedout") return;
  closeStream();
  closeView();
  $("detail").replaceChildren();
  setConn("signedout");
  $("signed-out").hidden = false;
  $("list-pane").hidden = true;
  $("detail-pane").hidden = true;
  $("main").classList.add("is-signed-out");
  document.title = "Signed out · agent-bridge";
  clearInterval(state.signedOutTimer);
  state.signedOutTimer = setInterval(checkSignedIn, SIGNED_OUT_RETRY_MS);
}

async function checkSignedIn() {
  let res;
  try {
    res = await fetch("/api/tasks?scope=all", { credentials: "same-origin", cache: "no-store" });
  } catch {
    return; // server down: keep waiting
  }
  if (res.status === 401) return;
  clearInterval(state.signedOutTimer);
  state.signedOutTimer = null;
  $("signed-out").hidden = true;
  $("list-pane").hidden = false;
  $("detail-pane").hidden = false;
  $("main").classList.remove("is-signed-out");
  state.conn = "connecting";
  setConn("reconnecting");
  state.backoffMs = 1000;
  announce("Signed in");
  await connect();
  route(false);
}

// ---------------------------------------------------------------- task list

const rowEls = new Map(); // id -> {li, a, sig}

function sortedTasks() {
  return [...state.tasks.values()].sort((a, b) => {
    const d = (b._createdMs || 0) - (a._createdMs || 0);
    return d !== 0 ? d : a.id < b.id ? -1 : 1;
  });
}

function entryKindLabel(entry) {
  if (entry.blocked) return "Blocked";
  return str(entry.file).toUpperCase().startsWith("DECISIONS") ? "Decision" : "Change";
}

/** Only what a card displays: an update that changes nothing visible doesn't rebuild it. */
function cardSig(t) {
  const e = t.last_entry && typeof t.last_entry === "object" ? t.last_entry : null;
  const err = t.error && typeof t.error === "object" ? t.error : null;
  return JSON.stringify([
    t.state,
    t.title,
    t.harness,
    t.repo_name,
    t.target_branch,
    t._createdMs,
    t.entries,
    e ? [e.file, e.title, !!e.blocked] : null,
    err ? [err.user_action, err.message] : null,
  ]);
}

function buildRowContent(t) {
  const frag = document.createDocumentFragment();

  const top = el("div", "row-top");
  append(top, badge(t.state), el("span", "row-title", t.title || "(no description)"));

  const meta = el("div", "row-meta");
  append(meta, el("span", null, harnessLabel(t.harness)));
  if (t.repo_name) meta.appendChild(el("span", null, t.repo_name + (t.target_branch ? " → " + t.target_branch : "")));
  meta.appendChild(ageSpan(t._createdMs));

  const entry = el("div", "row-entry");
  if (t.last_entry && typeof t.last_entry === "object") {
    append(
      entry,
      el("span", "tl-tag", entryKindLabel(t.last_entry)),
      el("span", "row-entry-title", t.last_entry.title || "(untitled entry)"),
    );
  } else {
    entry.appendChild(el("span", "row-entry-title muted", "No progress entries yet"));
  }
  const n = Number.isFinite(t.entries) ? t.entries : 0;
  entry.appendChild(el("span", "row-entry-count", n + (n === 1 ? " entry" : " entries")));

  append(frag, top, meta, entry);

  const err = t.error && typeof t.error === "object" ? t.error : null;
  if (t.state === "needs_user") {
    const action = el("div", "row-action");
    append(action, el("strong", null, "Action needed: "));
    action.appendChild(document.createTextNode(str(err && (err.user_action || err.message)) || "open the task for details"));
    frag.appendChild(action);
  } else if (t.state === "failed" && err && err.message) {
    frag.appendChild(el("div", "row-action muted", firstLine(err.message, 160)));
  }
  return frag;
}

function renderList() {
  const all = sortedTasks();
  const active = all.filter((t) => !t._terminal);
  $("count-active").textContent = String(active.length);
  $("count-all").textContent = String(all.length);
  $("filter-active").setAttribute("aria-pressed", String(state.filter === "active"));
  $("filter-all").setAttribute("aria-pressed", String(state.filter === "all"));

  const shown = state.filter === "active" ? active : all;
  const ul = $("task-list");
  const selected = view ? view.id : null;
  const hadFocusId = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.id : null;

  const keep = new Set();
  shown.forEach((t, i) => {
    let row = rowEls.get(t.id);
    if (!row) {
      const li = el("li");
      const a = el("a", "task-row");
      a.href = taskHref(t.id);
      a.dataset.id = t.id;
      li.appendChild(a);
      row = { li, a, sig: "" };
      rowEls.set(t.id, row);
    }
    const sig = cardSig(t);
    if (sig !== row.sig) {
      row.a.replaceChildren(buildRowContent(t));
      row.sig = sig;
    }
    row.a.classList.toggle("is-needs-user", t.state === "needs_user");
    if (t.id === selected) row.a.setAttribute("aria-current", "page");
    else row.a.removeAttribute("aria-current");
    keep.add(t.id);
    if (ul.children[i] !== row.li) ul.insertBefore(row.li, ul.children[i] || null);
  });
  for (const [id, row] of rowEls) {
    if (!keep.has(id)) {
      row.li.remove();
      rowEls.delete(id);
    }
  }
  if (hadFocusId && document.activeElement === document.body) {
    const row = rowEls.get(hadFocusId);
    if (row) row.a.focus();
  }

  const empty = $("list-empty");
  empty.hidden = shown.length > 0;
  if (!shown.length) {
    const others = all.length - shown.length;
    $("list-empty-title").textContent = all.length ? "No active tasks" : "No tasks yet";
    $("list-empty-text").textContent = all.length
      ? "Nothing is running right now."
      : "Tasks submitted from Claude Code, Cursor, Pi or Codex show up here.";
    const btn = $("list-empty-show-all");
    btn.hidden = !(state.filter === "active" && others > 0);
    btn.textContent = "Show all tasks (" + others + ")";
  }

  const needs = all.filter((t) => t.state === "needs_user").length;
  if (state.conn !== "signedout") {
    document.title = (needs ? needs + " need" + (needs === 1 ? "s" : "") + " you · " : "") + "agent-bridge";
  }
}

function setFilter(f) {
  state.filter = f;
  storageSet(FILTER_KEY, f);
  renderList();
}

// ---------------------------------------------------------------- routing

function parseRoute() {
  const h = window.location.hash || "";
  const m = /^#\/tasks\/([^/?#]*)$/.exec(h);
  if (m) return isValidId(m[1]) ? { kind: "task", id: m[1] } : { kind: "bad" };
  return { kind: "list" };
}

function route(fromUser) {
  if (state.conn === "signedout") return;
  const r = parseRoute();
  state.route = r;
  $("main").classList.toggle("route-detail", r.kind !== "list");

  if (r.kind === "task") {
    if (!view || view.id !== r.id) {
      closeView();
      view = newView(r.id);
      view.focusOnRender = fromUser;
      buildDetailSkeleton();
      loadDetail();
      startActivityPolling();
    }
  } else {
    closeView();
    const detail = $("detail");
    detail.replaceChildren();
    if (r.kind === "bad") {
      detail.hidden = false;
      $("detail-placeholder").hidden = true;
      append(
        detail,
        backLink(),
        el("h1", "detail-title", "Not a task link"),
        el("p", "muted", "Task links look like #/tasks/t-1a2b3c4d."),
      );
    } else {
      detail.hidden = true;
      $("detail-placeholder").hidden = false;
      if (fromUser) {
        const row = rowEls.get(state.lastViewedId);
        if (row && window.matchMedia("(max-width: 860px)").matches) row.a.focus();
      }
    }
  }
  renderList();
}

function closeView() {
  if (!view) return;
  state.lastViewedId = view.id;
  stopActivityPolling();
  clearTimeout(view.refreshTimer);
  view = null;
}

function backLink() {
  const a = el("a", "back-link", "← All tasks");
  a.href = "#/";
  return a;
}

// ---------------------------------------------------------------- task detail

function section(title, note) {
  const s = el("section", "section");
  const head = el("div", "section-head");
  const h = el("h2", "section-title", title);
  head.appendChild(h);
  const noteEl = el("span", "section-note", note || "");
  head.appendChild(noteEl);
  const body = el("div", "section-body");
  append(s, head, body);
  return { root: s, head, body, note: noteEl };
}

function buildDetailSkeleton() {
  const detail = $("detail");
  detail.replaceChildren();
  detail.hidden = false;
  $("detail-placeholder").hidden = true;

  const head = el("header", "detail-head");
  const callout = el("div");
  const progress = section("Progress");
  const spec = section("Spec");
  const verify = section("Verification");
  const git = section("Git");
  const activity = section("Activity");

  // Activity log: persistent across detail refreshes so scroll position and focus survive.
  const tools = el("div", "log-tools");
  const followBtn = el("button", "pill pill-small", "Pause");
  followBtn.type = "button";
  tools.appendChild(followBtn);
  activity.head.appendChild(tools);
  const log = el("ol", "log");
  log.tabIndex = 0;
  log.setAttribute("aria-label", "Worker activity log");
  log.appendChild(el("li", "log-empty", "Loading activity…"));
  activity.body.appendChild(log);

  followBtn.addEventListener("click", () => {
    if (!view) return;
    setFollow(!view.follow);
    if (view.follow) log.scrollTop = log.scrollHeight;
  });
  log.addEventListener("scroll", () => {
    if (!view) return;
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
    if (atBottom !== view.follow) setFollow(atBottom);
  });

  append(
    detail,
    backLink(),
    head,
    callout,
    progress.root,
    spec.root,
    verify.root,
    git.root,
    activity.root,
  );
  head.appendChild(el("p", "muted", "Loading task…"));
  view.els = { head, callout, progress, spec, verify, git, activity, log, followBtn };
}

function setFollow(on) {
  view.follow = on;
  view.els.followBtn.textContent = on ? "Pause" : "Resume";
  view.els.activity.note.textContent = on ? "" : "Paused: scroll to the bottom or press Resume to follow";
}

function scheduleDetailRefresh(delay = DETAIL_REFRESH_DEBOUNCE_MS) {
  if (!view) return;
  clearTimeout(view.refreshTimer);
  view.refreshTimer = setTimeout(loadDetail, delay);
}

async function loadDetail() {
  const v = view;
  if (!v || !isValidId(v.id)) return;
  let res;
  try {
    res = await api("/api/tasks/" + v.id);
  } catch (e) {
    if (e instanceof SignedOut || view !== v) return;
    v.loadError = "Could not reach the Bridge server. Retrying…";
    renderDetail();
    scheduleDetailRefresh(3000);
    return;
  }
  if (view !== v) return;
  v.loadError = "";
  if (res.status === 404) {
    v.notFound = true;
    v.data = null;
    renderDetail();
    return;
  }
  if (!res.ok || !res.data || typeof res.data.task !== "object" || !res.data.task) {
    v.loadError = "The server sent an unexpected answer (HTTP " + res.status + ").";
    renderDetail();
    return;
  }
  v.notFound = false;
  const sig = JSON.stringify(res.data);
  if (res.data.summary) {
    const t = normalizeSummary(res.data.summary, Date.now());
    if (t) {
      v.lastSummarySig = summarySig(t);
      // Keep the list in step even if an SSE event was missed.
      if (!state.tasks.has(t.id) || summarySig(state.tasks.get(t.id)) !== v.lastSummarySig) {
        state.tasks.set(t.id, t);
        renderList();
      }
    }
  }
  if (sig === v.dataSig) return;
  v.dataSig = sig;
  v.data = res.data;
  renderDetail();
  if (!isTerminalState(str(res.data.task.state))) startActivityPolling();
}

function currentState() {
  return view && view.data ? str(view.data.task.state) : "";
}

function renderDetail() {
  const v = view;
  if (!v || !v.els) return;
  const { head, callout } = v.els;
  const detailRoot = $("detail");
  const prevFocus = detailRoot.contains(document.activeElement) ? focusKeys.get(document.activeElement) : undefined;

  if (v.notFound) {
    head.replaceChildren(
      el("h1", "detail-title", "Task not found"),
      el("p", "muted", "No task with id " + v.id + ". It may have been removed."),
    );
    callout.replaceChildren();
    for (const k of ["progress", "spec", "verify", "git", "activity"]) v.els[k].root.hidden = true;
    stopActivityPolling();
    return;
  }
  for (const k of ["progress", "spec", "verify", "git", "activity"]) v.els[k].root.hidden = false;

  if (!v.data) {
    head.replaceChildren(el("p", "notice", v.loadError || "Loading task…"));
    return;
  }

  const { task, summary, entries } = v.data;
  const spec = task.spec && typeof task.spec === "object" ? task.spec : {};
  const st = str(task.state);
  const sum = summary && typeof summary === "object" ? summary : {};

  // ---- header
  const top = el("div", "detail-head-top");
  const cancelBox = el("div", "cancel-box");
  append(top, badge(st, true), cancelBox);
  const title = el("h1", "detail-title", firstLine(spec.description, 140) || sum.title || "(no description)");
  title.tabIndex = -1;
  focusKey(title, "title");
  const meta = el("div", "detail-meta");
  append(
    meta,
    el("span", "mono", task.id),
    el("span", null, harnessLabel(spec.harness)),
    sum.repo_name ? el("span", null, sum.repo_name + " → " + str(spec.target_branch || sum.target_branch)) : null,
    ageSpan(toMs(task.created_at), "started "),
    ageSpan(toMs(task.updated_at), "updated "),
  );
  head.replaceChildren(top, title, meta);
  if (v.loadError) head.appendChild(el("p", "notice", v.loadError));
  renderCancel(cancelBox, st);

  // ---- needs_user / error callout
  callout.replaceChildren();
  const err = task.error && typeof task.error === "object" ? task.error : null;
  if (st === "needs_user" || (st === "failed" && err)) {
    callout.appendChild(buildCallout(st, err, v.data.needs_user_sentence));
  }

  renderProgress(Array.isArray(entries) ? entries : []);
  renderSpec(task, spec);
  renderVerification(st, Array.isArray(task.verification_report) ? task.verification_report : []);
  renderGit(task);

  if (v.focusOnRender) {
    v.focusOnRender = false;
    title.focus({ preventScroll: false });
  } else if (prevFocus && !detailRoot.contains(document.activeElement)) {
    for (const n of detailRoot.querySelectorAll("h1, button, summary, a")) {
      if (focusKeys.get(n) === prevFocus) {
        n.focus({ preventScroll: true });
        break;
      }
    }
  }
}

function renderCancel(box, st) {
  const v = view;
  box.replaceChildren();
  if (isTerminalState(st)) {
    v.cancel = "idle";
    return;
  }
  if (v.cancel === "idle") {
    const b = focusKey(el("button", "pill pill-danger", "Cancel task"), "cancel");
    b.type = "button";
    b.addEventListener("click", () => {
      v.cancel = "confirm";
      v.cancelError = "";
      renderCancel(box, currentState());
      const yes = box.querySelector("[data-confirm]");
      if (yes) yes.focus();
    });
    box.appendChild(b);
  } else {
    const busy = v.cancel === "busy";
    const yes = el("button", "pill pill-danger pill-primary", busy ? "Cancelling…" : "Yes, cancel it");
    yes.type = "button";
    yes.dataset.confirm = "1";
    focusKey(yes, "cancel-yes");
    yes.disabled = busy;
    const no = focusKey(el("button", "pill", "Keep running"), "cancel-no");
    no.type = "button";
    no.disabled = busy;
    const back = () => {
      v.cancel = "idle";
      renderCancel(box, currentState());
      const b = box.querySelector("button");
      if (b) b.focus();
    };
    no.addEventListener("click", back);
    const onKey = (ev) => {
      if (ev.key === "Escape" && v.cancel === "confirm") back();
    };
    yes.addEventListener("keydown", onKey);
    no.addEventListener("keydown", onKey);
    yes.addEventListener("click", () => doCancel(box));
    append(box, el("span", "confirm-text", "Stop this task?"), yes, no);
  }
  if (v.cancelError) box.appendChild(el("p", "cancel-error", v.cancelError));
}

async function doCancel(box) {
  const v = view;
  if (!v || !isValidId(v.id)) return;
  v.cancel = "busy";
  v.cancelError = "";
  renderCancel(box, currentState());
  let res;
  try {
    res = await api("/api/tasks/" + v.id + "/cancel", {
      method: "POST",
      headers: { "X-Bridge-Csrf": "1" },
    });
  } catch (e) {
    if (e instanceof SignedOut) return;
    res = null;
  }
  if (view !== v) return;
  v.cancel = "idle";
  if (res && res.ok) {
    announce("Task cancelled");
    scheduleDetailRefresh(0);
  } else {
    v.cancelError =
      res === null
        ? "Could not reach the Bridge server."
        : res.status === 404
          ? "This task no longer exists."
          : "Cancel was refused (HTTP " + res.status + ").";
    announce(v.cancelError);
  }
  renderCancel(box, currentState());
}

function buildCallout(st, err, sentence) {
  const box = el("div", "callout" + (st === "failed" ? " is-failed" : ""));
  box.setAttribute("role", "region");
  box.setAttribute("aria-label", st === "needs_user" ? "Action needed" : "Error");
  box.appendChild(el("p", "callout-title", st === "needs_user" ? "Action needed" : "Failed"));
  if (sentence) box.appendChild(el("p", "callout-sentence", sentence));
  if (err && err.user_action) {
    const ua = el("div", "user-action");
    append(ua, el("div", "user-action-text", err.user_action), focusKey(copyButton(str(err.user_action)), "copy-ua"));
    box.appendChild(ua);
  }
  if (err && err.message) box.appendChild(el("p", "callout-message", err.message));
  if (err) {
    const bits = [err.kind, err.source, err.harness].filter(Boolean).map(str);
    if (bits.length) box.appendChild(el("p", "callout-kind", bits.join(" · ")));
    if (err.detail) box.appendChild(collapsible("err-detail", "Details", el("pre", "tl-body", err.detail), false));
  }
  return box;
}

/** <details> whose open state survives re-renders. */
function collapsible(key, summaryNode, bodyNode, defaultOpen) {
  const d = el("details");
  const s = focusKey(el("summary"), "sum:" + key);
  if (typeof summaryNode === "string") s.textContent = summaryNode;
  else s.appendChild(summaryNode);
  append(d, s, bodyNode);
  const v = view;
  d.open = v && v.open.has(key) ? v.open.get(key) : defaultOpen;
  d.addEventListener("toggle", () => {
    if (v) v.open.set(key, d.open);
  });
  return d;
}

function renderProgress(entries) {
  const { body, note } = view.els.progress;
  body.replaceChildren();
  const changes = entries.filter((e) => entryKindLabel(e) !== "Decision").length;
  note.textContent = entries.length
    ? changes + " change" + (changes === 1 ? "" : "s") + ", " + (entries.length - changes) + " decision" +
      (entries.length - changes === 1 ? "" : "s")
    : "";
  if (!entries.length) {
    body.appendChild(el("p", "none", "No CHANGELOG or DECISIONS entries yet."));
    return;
  }
  const ol = el("ol", "timeline");
  entries.forEach((e, i) => {
    if (!e || typeof e !== "object") return;
    const kind = entryKindLabel(e);
    const isDecision = str(e.file).toUpperCase().startsWith("DECISIONS");
    const latest = i === entries.length - 1;
    const li = el(
      "li",
      "tl-item" + (isDecision ? " is-decision" : "") + (e.blocked ? " is-blocked" : "") + (latest ? " is-latest" : ""),
    );
    li.appendChild(el("span", "tl-marker"));
    const card = el("div", "tl-card");
    const head = el("span", "tl-head");
    const ms = toMs(e.timestamp);
    const time = el("span", "tl-time", Number.isFinite(ms) ? absTime(ms) : str(e.timestamp));
    append(
      head,
      el("span", "tl-tag", kind === "Blocked" ? "Blocked" : isDecision ? "Decision" : "Change"),
      el("span", "tl-title", e.title || "(untitled)"),
      time,
    );
    const bodyText = str(e.body).trim();
    if (bodyText) {
      const key = "e:" + i + ":" + str(e.file) + ":" + str(e.timestamp);
      card.appendChild(collapsible(key, head, el("pre", "tl-body", bodyText), latest || !!e.blocked));
    } else {
      card.appendChild(head);
    }
    li.appendChild(card);
    ol.appendChild(li);
  });
  body.appendChild(ol);
}

function kvList(pairs) {
  const dl = el("dl", "kv");
  for (const [k, val] of pairs) {
    dl.appendChild(el("dt", null, k));
    const dd = el("dd");
    if (val instanceof Node) dd.appendChild(val);
    else dd.textContent = str(val);
    dl.appendChild(dd);
  }
  return dl;
}

function mono(text) {
  return el("code", null, text);
}

function renderSpec(task, spec) {
  const { body } = view.els.spec;
  body.replaceChildren();
  body.appendChild(el("pre", "spec-description", str(spec.description) || "(no description)"));

  const crit = Array.isArray(spec.success_criteria) ? spec.success_criteria : [];
  const ver = Array.isArray(spec.verification) ? spec.verification : [];
  const critList = el("ul", "plain-list");
  for (const c of crit) critList.appendChild(el("li", null, c));
  const verList = el("ul", "code-list");
  for (const c of ver) verList.appendChild(append(el("li"), mono(c)));

  body.appendChild(
    kvList([
      ["Success criteria", crit.length ? critList : el("span", "none", "none given")],
      ["Verification", ver.length ? verList : el("span", "none", "none given")],
      ["Harness", harnessLabel(spec.harness)],
      ["Repository", mono(str(spec.repo_path))],
      ["Base", spec.base_branch ? mono(str(spec.base_branch)) : "where you left off (snapshot)"],
      ["Target", mono(str(spec.target_branch || "main"))],
      ["Model", spec.model ? mono(str(spec.model)) : "CLI default"],
      ["Timeout", spec.timeout_s ? spec.timeout_s + " s" : "server default"],
      ["Docs folder", task.docs_path ? mono(str(task.docs_path)) : "—"],
    ]),
  );
}

function renderVerification(st, report) {
  const { body, note } = view.els.verify;
  body.replaceChildren();
  if (!report.length) {
    note.textContent = "";
    body.appendChild(
      el(
        "p",
        "none",
        st === "verifying" ? "Bridge is running the verification commands…" : "Bridge has not run verification yet.",
      ),
    );
    return;
  }
  const passed = report.filter((r) => r && r.exit_code === 0 && !r.timed_out).length;
  note.textContent = passed + " of " + report.length + " passed";
  const wrap = el("div", "table-wrap");
  const table = el("table");
  const thead = el("thead");
  const hr = el("tr");
  for (const h of ["Command", "Exit", "Duration", "Output"]) {
    const th = el("th", null, h);
    th.scope = "col";
    hr.appendChild(th);
  }
  thead.appendChild(hr);
  const tbody = el("tbody");
  report.forEach((r, i) => {
    if (!r || typeof r !== "object") return;
    const tr = el("tr");
    tr.appendChild(append(el("td"), mono(str(r.command))));
    const ok = r.exit_code === 0 && !r.timed_out;
    const exitText = r.timed_out ? "timed out" : r.exit_code === null || r.exit_code === undefined ? "—" : str(r.exit_code);
    tr.appendChild(append(el("td", "num"), el("span", "exit " + (ok ? "is-ok" : "is-bad"), exitText)));
    tr.appendChild(el("td", "num", formatDuration(r.duration_s)));
    const out = str(r.output);
    const td = el("td");
    if (out.trim()) {
      const lines = out.split("\n").length;
      td.appendChild(collapsible("v:" + i, "Show output (" + lines + " line" + (lines === 1 ? "" : "s") + ")", el("pre", null, out), false));
    } else {
      td.appendChild(el("span", "none", "no output"));
    }
    tr.appendChild(td);
    tbody.appendChild(tr);
  });
  append(table, thead, tbody);
  wrap.appendChild(table);
  body.appendChild(wrap);
}

function renderGit(task) {
  const { body } = view.els.git;
  body.replaceChildren();
  const dash = (v) => (v ? mono(str(v)) : "—");
  body.appendChild(
    kvList([
      ["Branch", dash(task.branch)],
      ["Worktree", dash(task.worktree_path)],
      ["Base commit", dash(task.base_commit)],
      ["Merged commit", task.merged_commit ? mono(str(task.merged_commit)) : "not merged"],
      ["Session", dash(task.session_id)],
      ["Resumes", str(task.resumes ?? 0)],
    ]),
  );
  const warnings = Array.isArray(task.warnings) ? task.warnings : [];
  if (warnings.length) {
    body.appendChild(el("h3", "section-note", "Warnings reported by the worker"));
    const ul = el("ul", "warnings");
    for (const w of warnings) ul.appendChild(el("li", null, w));
    body.appendChild(ul);
  }
}

// ---------------------------------------------------------------- activity log

function stopActivityPolling() {
  if (view) {
    clearTimeout(view.activityTimer);
    view.activityTimer = null;
  }
}

function startActivityPolling() {
  if (!view || view.activityTimer) return;
  pollActivity();
}

async function pollActivity() {
  const v = view;
  if (!v || !isValidId(v.id)) return;
  v.activityTimer = -1; // in flight
  let res = null;
  try {
    res = await api("/api/tasks/" + v.id + "/activity?limit=500");
  } catch (e) {
    if (e instanceof SignedOut) return;
  }
  if (view !== v) return;
  if (res && res.status === 404) {
    renderActivity([], false, "No activity log for this task.");
  } else if (res && res.ok && res.data) {
    renderActivity(Array.isArray(res.data.events) ? res.data.events : [], !!res.data.truncated);
  }
  const st = currentState() || (state.tasks.get(v.id) || {}).state;
  if (st && isTerminalState(st)) {
    v.activityTimer = null; // final fetch done; loadDetail restarts polling if the task runs again
  } else {
    v.activityTimer = setTimeout(pollActivity, ACTIVITY_POLL_MS);
  }
}

function renderActivity(events, truncated, emptyText) {
  const v = view;
  const sig = JSON.stringify([events, truncated, emptyText || ""]);
  if (sig === v.activitySig) return;
  v.activitySig = sig;
  const log = v.els.log;
  const prevTop = log.scrollTop;
  const items = [];
  if (truncated) items.push(el("li", "log-empty", "Older lines are not shown."));
  for (const e of events) {
    if (!e || typeof e !== "object") continue;
    const kind = ACTIVITY_KINDS.has(e.kind) ? e.kind : "other";
    const li = el("li", "k-" + kind);
    // Only failed tools are listed as completed (successes fold into their start line).
    const label = kind === "tool_completed" ? "tool failed" : kind.replace("_", " ");
    append(li, el("span", "log-kind", label), el("span", "log-text", e.summary));
    items.push(li);
  }
  if (!events.length) items.push(el("li", "log-empty", emptyText || "No activity yet."));
  log.replaceChildren(...items);
  if (v.follow) log.scrollTop = log.scrollHeight;
  else log.scrollTop = prevTop;
  if (!v.follow) v.els.activity.note.textContent = "Paused: scroll to the bottom or press Resume to follow";
  else v.els.activity.note.textContent = events.length ? events.length + " events" : "";
}

// ---------------------------------------------------------------- theme

function systemDark() {
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function applyTheme(choice) {
  const root = document.documentElement;
  if (choice === "light" || choice === "dark") root.dataset.theme = choice;
  else delete root.dataset.theme;
  const dark = choice ? choice === "dark" : systemDark();
  $("theme-toggle").setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
  $("theme-toggle").title = dark ? "Switch to light theme" : "Switch to dark theme";
}

function initTheme() {
  const saved = storageGet(THEME_KEY);
  applyTheme(saved === "light" || saved === "dark" ? saved : null);
  $("theme-toggle").addEventListener("click", () => {
    const cur = document.documentElement.dataset.theme;
    const dark = cur ? cur === "dark" : systemDark();
    const next = dark ? "light" : "dark";
    // Picking what the system already shows means "follow the system" again.
    const followSystem = (next === "dark") === systemDark();
    storageSet(THEME_KEY, followSystem ? null : next);
    applyTheme(followSystem ? null : next);
  });
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    const saved = storageGet(THEME_KEY);
    applyTheme(saved === "light" || saved === "dark" ? saved : null);
  });
}

// ---------------------------------------------------------------- boot

function init() {
  initTheme();
  $("filter-active").addEventListener("click", () => setFilter("active"));
  $("filter-all").addEventListener("click", () => setFilter("all"));
  $("list-empty-show-all").addEventListener("click", () => setFilter("all"));
  $("signed-out-retry").addEventListener("click", checkSignedIn);
  window.addEventListener("hashchange", () => route(true));
  setInterval(tickTimes, 1000);
  route(false);
  connect();
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
else init();

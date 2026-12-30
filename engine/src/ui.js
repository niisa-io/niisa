// SPDX-License-Identifier: AGPL-3.0-only
// Niisa Explorer (docs/explorer-design.md). Step 1: servers and connection, the tree, tabs,
// breadcrumbs and Back, favourites and filter, ⌘K, the "changed" banner, the dimension's
// Elements tree grid, and (until step 3 replaces it) the first pivot.
"use strict";

// ----- basics ---------------------------------------------------------------------------------
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
// An element's weight under its parent, when it is not 1: a badge after its name (× −1 red, × 0 grey).
const FUNNEL = `<svg viewBox="0 0 16 16" width="11" height="11" aria-hidden="true"><path d="M1.5 2h13l-5 6.2V13l-3 1.5V8.2z" fill="currentColor"/></svg>`;
const wbadge = (w) => {
  if (w === undefined || w === null || String(w) === "1") return "";
  const t = String(w), neg = t.startsWith("-"), zero = Number(t) === 0;
  return `<span class="wbadge${neg ? " neg" : zero ? " zero" : ""}" title="Weight ${esc(t)} under its parent">× ${esc(neg ? "−" + t.slice(1) : t)}</span>`;
};
const fail = (e) => `<p class="error">${esc(e.message || e)}</p>`;
const store = {
  get(k, d) { try { const v = localStorage.getItem("niisa." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem("niisa." + k, JSON.stringify(v)); } catch (e) { /* storage off: per-visit only */ } },
};
// The locale values and times show in (display formats; the picker is near the end).
const LOCALE_NAMES = {"en-AU": "English (Australia)", "en-US": "English (United States)", "en-GB": "English (United Kingdom)",
                      "de-DE": "German (Germany)", "fr-FR": "French (France)", "de-CH": "German (Switzerland)"};
let serverLocale = "en-US";
// "none" (the user, Dec 26): no formats, values exactly as stored; times in the browser's own way.
const NO_FORMATS = "none";
const myLocale = () => { const l = store.get("locale", null); return l in LOCALE_NAMES || l === NO_FORMATS ? l : null; };
function shownLocale() { return myLocale() || serverLocale; }
const localeName = (l) => l === NO_FORMATS ? "None (exact values)" : LOCALE_NAMES[l] || l;
const gridLocale = () => shownLocale() === NO_FORMATS ? null : shownLocale();
const timeLocale = () => shownLocale() === NO_FORMATS ? undefined : shownLocale();
const visit = {
  get(k) { try { return sessionStorage.getItem("niisa." + k); } catch (e) { return null; } },
  set(k, v) { try { sessionStorage.setItem("niisa." + k, v); } catch (e) { /* storage off */ } },
};
// A dimension: elements in a hierarchy (one total over its children).
const DIM_ICON = `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5.5" y="1.5" width="5" height="3.5" rx="1"></rect><rect x="1.5" y="11" width="5" height="3.5" rx="1"></rect><rect x="9.5" y="11" width="5" height="3.5" rx="1"></rect><path d="M8 5v3M4 11V8h8v3"></path></svg>`;
const fmtNum = (n) => Number(n).toLocaleString("en-US");
const plural = (n, one, many) => `${fmtNum(n)} ${n === 1 ? one : many || one + "s"}`;

// ----- servers --------------------------------------------------------------------------------
// The server that served this page is "here" (same origin); others are added by the user and
// must allow this page's origin (niisa serve … --ui-allow-origin).
let servers = [];
function loadServers() {
  const params = new URLSearchParams(location.search);
  const given = params.get("token");
  if (given) {
    visit.set("token.here", given);
    if (store.get("remember.here", true)) store.set("token.here", given);
    history.replaceState(null, "", location.pathname + location.hash);
  }
  const here = {id: "here", url: "", alias: store.get("alias.here", ""), remember: store.get("remember.here", true),
                token: given || visit.get("token.here") || store.get("token.here", ""), status: "disconnected"};
  const saved = store.get("servers", []).map((s) => ({...s, token: s.remember ? s.token : (visit.get("token." + s.id) || ""), status: "disconnected"}));
  servers = [here, ...saved];
}
function saveServers() {
  store.set("servers", servers.filter((s) => s.id !== "here").map((s) => ({id: s.id, url: s.url, alias: s.alias, remember: s.remember, token: s.remember ? s.token : ""})));
  for (const s of servers) if (s.id !== "here" && !s.remember) visit.set("token." + s.id, s.token);
  store.set("alias.here", servers[0].alias || "");
}
const serverById = (id) => servers.find((s) => s.id === id);
const serverName = (s) => s.alias || (s.info && s.info.name) || (s.id === "here" ? "This server" : s.url);
const serverAddr = (s) => s.url ? s.url.replace(/^https?:\/\//, "") : location.host;

// Reads the page is waiting on (not the background polls): after a moment a status line says the
// server is busy, as it is while an agent's change runs (the user, Nov 29).
// It names what holds the server, from the Engine view the live line asks for every 2 seconds:
// "Waiting: forecaster is committing to niisa-finance (3.2 s so far)" (the user, Dec 3).
const waiting = new Set();
const DOING = {commit_sandbox: "committing to", load_data: "loading data into", load_dimension: "loading a dimension into", save_rule: "saving a rule in",
  delete_rule: "deleting a rule in", add_cube: "adding a cube to", add_dimension: "adding a dimension to", batch: "running a batch on",
  create_sandbox: "opening a sandbox on", refresh_sandbox: "refreshing a sandbox on", write_cells: "writing to", copy_slice: "copying in",
  checkpoint: "saving a checkpoint of", restore_model: "restoring", delete_model: "deleting"};
function waitingText(w) {
  const since = Date.now() - w.t;
  const live = w.srv && w.srv.live && Date.now() - w.srv.live.at < 6000 ? w.srv.live : null;
  const r = live && live.x.running;
  const several = servers.filter((s) => s.token && !s.off).length > 1;
  const at = several && w.srv ? ` on ${serverName(w.srv)}` : "";
  if (!r) return `Waiting for the server${at}: a change is running there (an agent's write or structure change). The page updates when it is done.`;
  const who = r.client || (r.session ? `agent session #${r.session}` : "the Explorer");
  const what = DOING[r.tool] ? `is ${DOING[r.tool]} ${r.model || "the server"}` : `is running ${r.tool}${r.model ? ` on ${r.model}` : ""}`;
  const behind = live.x.waiting > 1 ? `; ${live.x.waiting} calls wait for it` : "";
  return `Waiting${at}: ${who} ${what} (${msText(r.ms + (Date.now() - live.at))} so far${behind}). This page has waited ${msText(since)} and updates when it is done.`;
}
function showWaiting() {
  let chip = $("#waiting");
  const long = [...waiting].filter((w) => Date.now() - w.t > 800).sort((a, b) => a.t - b.t);
  if (!long.length) { if (chip) chip.remove(); return; }
  if (!chip) { chip = document.createElement("div"); chip.id = "waiting"; chip.className = "waiting"; chip.setAttribute("role", "status"); document.body.appendChild(chip); }
  chip.textContent = waitingText(long[0]);
}
setInterval(showWaiting, 400);
// The header's live line, on every page: what each connected server runs now (tool, model, agent,
// seconds so far) and how many calls wait, from engine_info every 2 seconds; hidden when all are
// idle (the user, Nov 29). engine_info takes no model's lock, so it moves while a call runs.
let liveAsking = false;
async function showLive() {
  const el = $("#live");
  if (!el || liveAsking || document.hidden) return;
  liveAsking = true;
  try {
    // Every server with a token that was not disconnected by hand: a server busy when the page
    // opened has not connected yet (its server_info waits), and that is when the line matters.
    const on = servers.filter((s) => s.token && !s.off);
    const infos = await Promise.all(on.map((s) => rpc(s, "engine_info").then((x) => [s, x]).catch(() => null)));
    const parts = [];
    for (const [s, x] of infos.filter(Boolean)) {
      s.live = {x, at: Date.now()}; // for the waiting line (showWaiting)
      if (!x.running && !x.waiting) continue;
      const where = on.length > 1 ? `${esc(serverName(s))}: ` : "";
      const r = x.running;
      const run = r ? `<b>${esc(r.tool)}</b>${r.model ? ` on ${esc(r.model)}` : ""} for ${esc(r.client || (r.session ? `session #${r.session}` : "Explorer"))}, ${msText(r.ms)}` : "";
      const wait = x.waiting ? `${r ? " · " : ""}<span class="${x.waiting ? "live-wait" : ""}">${fmtNum(x.waiting)} waiting</span>` : "";
      parts.push(where + run + wait);
    }
    el.innerHTML = parts.length ? `<span class="live-dot" aria-hidden="true"></span>${parts.join(" &nbsp;|&nbsp; ")}` : "";
    el.classList.toggle("hidden", !parts.length);
  } finally {
    liveAsking = false;
  }
}
setInterval(showLive, 2000);
setTimeout(showLive, 0); // at once too, once the page's code has all loaded
async function rpc(srv, tool, args = {}) {
  const w = tool === "server_info" || tool === "engine_info" ? null : {t: Date.now(), srv};
  if (w) waiting.add(w);
  try {
    return await rpcCall(srv, tool, args);
  } finally {
    if (w) { waiting.delete(w); showWaiting(); }
  }
}
async function rpcCall(srv, tool, args) {
  let r;
  try {
    r = await fetch((srv.url || "") + "/call", {method: "POST", headers: {"Content-Type": "application/json", "X-Niisa-Token": srv.token || ""},
                                                body: JSON.stringify({tool, arguments: args})});
  } catch (e) {
    if (tool !== "engine_info") lost(srv); // asked every 2 seconds, connected or not
    throw new Error(`Cannot reach ${serverName(srv)} (${serverAddr(srv)}).` + (srv.url ? " If it runs, start it with --ui-allow-origin " + location.origin + "." : ""));
  }
  let j;
  try { j = await r.json(); } catch (e) { throw new Error(`${serverName(srv)} answered ${r.status}.`); }
  if (r.status === 403) { srv.status = "disconnected"; srv.error = "The token was not accepted."; renderTree(); }
  if (j.error) throw new Error(j.error);
  // Models in alphabetical order everywhere (the user, Nov 30): the tree, the server page, the palette.
  const byName = (a, b) => String(a.name ?? a).localeCompare(String(b.name ?? b), undefined, {sensitivity: "base", numeric: true});
  if (tool === "server_info" && Array.isArray(j.models)) j.models.sort(byName);
  if (tool === "list_models" && Array.isArray(j.models)) j.models.sort(byName);
  if (tool === "server_info" || tool === "list_models") return j;
  if (!j.ok) throw new Error([j.result.problem, j.result.suggestion].filter(Boolean).join("\n") || JSON.stringify(j.result));
  return j.result;
}

// A server that stopped answering is retried, more slowly each time, then left disconnected.
function lost(srv) {
  if (srv.status === "disconnected") return;
  srv.status = "reconnecting";
  srv.tries = (srv.tries || 0) + 1;
  renderTree();
  clearTimeout(srv.retry);
  if (srv.tries > 6) { srv.status = "disconnected"; srv.error = "Not answering."; renderTree(); return; }
  srv.retry = setTimeout(() => connect(srv, true), Math.min(30000, 1000 * 2 ** srv.tries));
}

async function connect(srv, quiet) {
  if (!srv.token) { srv.status = "disconnected"; srv.error = "No token yet."; renderTree(); return; }
  srv.off = false;
  if (!quiet) { srv.status = "reconnecting"; renderTree(); }
  try {
    const info = await rpc(srv, "server_info");
    srv.info = info; srv.status = "connected"; srv.error = ""; srv.tries = 0;
    for (const m of info.models) seen[srv.id + "|" + m.name] = seen[srv.id + "|" + m.name] ?? m.version;
  } catch (e) {
    if (srv.status !== "reconnecting") { srv.status = "disconnected"; srv.error = e.message; }
  }
  renderTree();
  if (state.node.startsWith("server|" + srv.id) || parse(state.node).sid === srv.id) renderMain();
}
function disconnect(srv) {
  clearTimeout(srv.retry);
  srv.off = true; // by hand
  srv.status = "disconnected"; srv.error = ""; srv.info = null;
  for (const k of Object.keys(descs)) if (k.startsWith(srv.id + "|")) delete descs[k];
  renderTree(); renderMain();
}

// ----- models: describe_model per (server, model), cached until Refresh ------------------------
const descs = {};
async function describe(sid, model) {
  const key = sid + "|" + model;
  if (!descs[key]) descs[key] = rpc(serverById(sid), "describe_model", {model}).catch((e) => { delete descs[key]; throw e; });
  return descs[key];
}
const peek = {};   // resolved descriptions, for drawing the tree without waiting
async function described(sid, model) { const d = await describe(sid, model); peek[sid + "|" + model] = d; return d; }

// ----- state: the selected node, its tab, history, favourites; kept in the address bar --------
// Nodes: server|sid, model|sid|model, cube|sid|model|cube, dim|sid|model|dimension.
const parse = (n) => { const [kind, sid, model, name] = n.split("|"); return {kind, sid, model, name}; };
const state = {node: "server|here", tab: {}, history: [], open: store.get("open", {"server|here": true}), favs: store.get("favs", []), filter: "", treeHidden: store.get("treeHidden", false), system: store.get("system", false), order: store.get("order", "az")};
const seen = {};   // server|model -> the version last shown

function go(node, tab, keepHistory) {
  if (!keepHistory && node !== state.node) state.history.push(state.node);
  state.node = node;
  if (tab) state.tab[parse(node).kind] = tab;
  closeWindows();
  writeHash();
  renderTree(); renderMain();
}
function writeHash() {
  const t = state.tab[parse(state.node).kind];
  history.replaceState(null, "", location.pathname + "#" + encodeURIComponent(state.node) + (t ? "/" + encodeURIComponent(t) : ""));
}
function readHash() {
  const [n, t] = location.hash.slice(1).split("/").map((x) => decodeURIComponent(x || ""));
  if (n && /^(server|model|cube|dim|trash)\|/.test(n)) { state.node = n; if (t) state.tab[parse(n).kind] = t; }
}
function back() {
  const prev = state.history.pop();
  if (prev) go(prev, null, true);
}
const isFav = (n) => state.favs.includes(n);
function toggleFav(n) {
  state.favs = isFav(n) ? state.favs.filter((x) => x !== n) : [...state.favs, n];
  store.set("favs", state.favs);
  renderTree();
}
function labelOf(n) {
  const p = parse(n), srv = serverById(p.sid);
  if (!srv) return {label: n, where: "", glyph: "?"};
  if (p.kind === "trash") return {label: "Trash", where: serverName(srv), glyph: TRASH_ICON};
  const label = p.kind === "server" ? serverName(srv) : p.kind === "model" ? p.model : p.name;
  const where = p.kind === "server" ? serverAddr(srv) : [serverName(srv), p.kind === "model" ? "" : p.model].filter(Boolean).join(" › ");
  return {label, where, glyph: {server: "◉", model: "M", cube: "▦", dim: DIM_ICON}[p.kind]};
}

// ----- the tree -------------------------------------------------------------------------------
// System objects (attribute cubes, #_ dimensions) show only when "Show system objects" is on.
const userDims = (d) => d.dimensions.filter((x) => state.system || !x.name.startsWith("#_"));
const userCubes = (d) => d.cubes.filter((c) => c.kind === "model" || c.kind === "link" || (state.system && c.kind === "attribute"));
// The tree's order of cubes and dimensions (the user, Nov 28): A to Z (numbers in order, case
// ignored), or as they were added (the model's order).
const byName = new Intl.Collator(undefined, {numeric: true, sensitivity: "base"});
const ordered = (list) => state.order === "az" ? [...list].sort((a, b) => byName.compare(a.name, b.name)) : list;

// Each model's state (the user, Dec 20): green, open; amber, open but something needs attention
// (its warnings), or still opening; red, down. One model's state says nothing of the others'.
const modelDot = (m) => m.warnings ? {dot: "attention", dotTip: m.warnings.join(" ")} : {dot: "connected", dotTip: "Open and working normally"};
const awayText = (u) => u.state === "opening" ? "opening…" : u.left_out ? "left out" : "down";

function renderTree() {
  const nav = $("#tree");
  document.body.classList.toggle("no-tree", state.treeHidden);
  nav.classList.toggle("hidden", state.treeHidden);
  if (!$("#tree-list")) {
    nav.innerHTML = `<input class="tsearch" id="tree-filter" placeholder="Filter the tree" aria-label="Filter the tree">`
      + `<div class="tctl"><div class="seg" role="group" aria-label="Order of cubes and dimensions" title="Order of cubes and dimensions">`
      + [["az", "A–Z", "A to Z"], ["added", "Added", "As they were added"]].map(([v, l, t]) => `<button data-order="${v}" aria-pressed="${state.order === v}" title="${t}">${l}</button>`).join("")
      + `</div><label class="tswitch" title="Show the cubes and dimensions Niisa makes for itself (attributes, inputs)"><input type="checkbox" role="switch" id="show-system"${state.system ? " checked" : ""}><span class="tswitch-track"></span>System objects</label></div><div id="tree-list"></div>`;
    $("#tree-filter").oninput = (ev) => { state.filter = ev.target.value.trim().toLowerCase(); renderTree(); };
    $("#show-system").onchange = (ev) => { state.system = ev.target.checked; store.set("system", state.system); renderTree(); };
    for (const b of nav.querySelectorAll("[data-order]")) b.onclick = () => {
      state.order = b.dataset.order; store.set("order", state.order);
      nav.querySelectorAll("[data-order]").forEach((x) => x.setAttribute("aria-pressed", x === b)); renderTree(); };
  }
  const row = (n, depth, o) => `<div class="trow"><button class="tnode${state.node === n ? " on" : ""}" style="padding-left:${6 + depth * 14}px" data-node="${esc(n)}"${o.toggle ? ` data-toggle="1"` : ""}>`
    + `<span class="caret">${o.caret || ""}</span>${o.dot ? `<span class="dot ${o.dot}" role="img" aria-label="${esc(o.dotTip || o.dot)}" title="${esc(o.dotTip || o.dot)}"></span>` : ""}<span class="glyph${o.link ? " link" : ""}">${o.glyph}</span>`
    + `<span class="tlabel">${esc(o.label)} <span class="tsmall"${o.tip ? ` title="${esc(o.tip)}"` : ""}>${esc(o.small || "")}</span></span></button>`
    + `<button class="star${isFav(n) ? " on" : ""}" data-star="${esc(n)}" aria-label="${isFav(n) ? "Remove from" : "Add to"} favourites">${isFav(n) ? "★" : "☆"}</button></div>`;
  const q = state.filter;
  let html = `<div class="tsec">★ Favourites</div>`;
  html += state.favs.length ? state.favs.map((n) => { const l = labelOf(n); return row(n, 0, {glyph: l.glyph, label: l.label, small: l.where}); }).join("")
    : `<div class="tsmall" style="padding: 0 8px 6px">Star any item to keep it here.</div>`;
  html += `<div class="tsec">Servers <button class="addbtn" id="add-server">+ Add server</button></div>`;
  for (const srv of servers) {
    const sn = "server|" + srv.id, open = state.open[sn] && srv.status === "connected";
    if (!q || serverName(srv).toLowerCase().includes(q)) html += row(sn, 0, {glyph: "◉", label: serverName(srv), small: serverAddr(srv), dot: srv.status, caret: srv.status === "connected" ? (open ? "▾" : "▸") : "", toggle: true});
    if (srv.status !== "connected" || !(open || q)) continue;
    for (const m of srv.info.models) {
      const mn = `model|${srv.id}|${m.name}`, mopen = state.open[mn];
      if (!q || m.name.toLowerCase().includes(q)) html += row(mn, 1, {glyph: "M", label: m.name, ...modelDot(m), small: `v${m.version}`, tip: `Version ${m.version}. ${VERSION_TIP}`, caret: mopen ? "▾" : "▸", toggle: true});
      if (!(mopen || q)) continue;
      const d = peek[srv.id + "|" + m.name];
      if (!d) {
        if (mopen) { html += `<div class="tsmall" style="padding-left:48px">loading…</div>`; described(srv.id, m.name).then(renderTree, () => {}); }
        continue;
      }
      const cubes = ordered(userCubes(d).filter((c) => !q || c.name.toLowerCase().includes(q))), dims = ordered(userDims(d).filter((x) => !q || x.name.toLowerCase().includes(q)));
      const cubeRow = (c, depth) => row(`cube|${srv.id}|${m.name}|${c.name}`, depth, {glyph: c.kind === "link" ? "⇄" : "▦", link: c.kind === "link", label: c.name});
      if (cubes.length && q) for (const c of cubes) html += cubeRow(c, 2);
      else if (cubes.length) {
        html += `<div class="tgroup" style="padding-left:34px">Cubes</div>`;
        // Links are not listed: the rules that read them show them (⇄), and so does the model's Links tab.
        for (const c of cubes.filter((x) => x.kind !== "link")) html += cubeRow(c, 3);
      }
      if (dims.length) { if (!q) html += `<div class="tgroup" style="padding-left:34px">Dimensions</div>`;
        for (const x of dims) html += row(`dim|${srv.id}|${m.name}|${x.name}`, q ? 2 : 3, {glyph: DIM_ICON, label: x.name, small: fmtNum(x.elements)}); }
    }
    // Models the server did not open, or is still opening: shown after the others, never selected; a click shows the server page.
    for (const u of srv.info.unavailable || []) {
      if (!q || u.name.toLowerCase().includes(q)) html += row(sn, 1, {glyph: "M", label: u.name, small: awayText(u), dot: u.state === "opening" ? "opening" : u.left_out ? "" : "down", dotTip: u.problem}).replace('"tnode on"', '"tnode"');
    }
  }
  // The Trash, at the foot of the tree (the user, Dec 3): each connected server's deleted models.
  const bins = servers.filter((s) => s.status === "connected" && s.info && s.info.trash != null);
  if (bins.length) html += `<div class="ttrash"><div class="tsec">Trash</div>` + bins.map((s) => row("trash|" + s.id, 0, {glyph: TRASH_ICON,
    label: bins.length > 1 ? `Trash · ${serverName(s)}` : "Trash", small: s.info.trash ? plural(s.info.trash, "model") : "empty"})).join("") + `</div>`;
  $("#tree-list").innerHTML = html;
}
const TRASH_ICON = "🗑\uFE0E";
$("#tree").addEventListener("click", (ev) => {
  const star = ev.target.closest("[data-star]");
  if (star) return toggleFav(star.dataset.star);
  if (ev.target.closest("#add-server")) return addServerDialog();
  const grp = ev.target.closest("[data-group]");
  if (grp) { const g = grp.dataset.group; state.open[g] = !state.open[g]; store.set("open", state.open); renderTree(); return; }
  const b = ev.target.closest("[data-node]");
  if (!b) return;
  const n = b.dataset.node;
  // the caret opens and closes, in one click, whatever is selected; the name selects (and opens)
  if (b.dataset.toggle && (state.node === n || ev.target.closest(".caret"))) { state.open[n] = !state.open[n]; store.set("open", state.open); renderTree(); return; }
  if (b.dataset.toggle) { state.open[n] = true; store.set("open", state.open); }
  go(n);
});
$("#tree").addEventListener("contextmenu", (ev) => {
  const b = ev.target.closest("[data-node]");
  if (!b) return;
  ev.preventDefault();
  const n = b.dataset.node, p = parse(n), k = p.kind, srv = serverById(p.sid);
  const dimAttrs = k === "dim" ? ((peek[p.sid + "|" + p.model] || {}).dimensions || []).find((x) => x.name === p.name) : null;
  menu(ev.clientX, ev.clientY, labelOf(n).label, [
    ...(k === "server" ? [["⤒ Import a model package…", () => packageImportDialog(srv)], ["↻ Reload from disk…", () => reloadDialog(srv)], ["⟳ Restart server…", () => restartDialog(srv)]] : []),
    ...(k === "model" ? [["⤒ Import a new dimension (CSV)…", () => importDimDialog(srv, p.model, null)], ["⤒ Import a new cube (CSV)…", () => importCubeDialog(srv, p.model)], ["⤓ Export as a model package…", () => packageDialog(srv, p.model)],
                         [`${TRASH_ICON} Delete model…`, () => deleteModelDialog(srv, p.model)]] : []),
    ...(k === "cube" ? [["⤓ Export cube data (CSV)…", () => exportDialog(srv, p.model, p.name)],
                        ["⤓ Export rules (text)", () => exportRules(srv, p.model, p.name)],
                        ["⤒ Import data (CSV)…", () => importDialog(srv, p.model, p.name)]] : []),
    ...(k === "dim" ? [["⤒ Import elements (CSV)…", () => importDimDialog(srv, p.model, p.name)],
                       ["⤓ Export elements and hierarchy (CSV)", () => exportFile(srv, p.model, "dimension", p.name)],
                       ["⤓ Export attribute values (CSV)", dimAttrs && !(dimAttrs.attributes || []).length ? null : () => exportFile(srv, p.model, "attributes", p.name), dimAttrs && !(dimAttrs.attributes || []).length ? "no attributes" : ""]] : []),
    ...(k === "cube" || k === "dim" ? [["⧉ Copy to another model…", null, "comes later"]] : []),
    [isFav(n) ? "★ Remove from favourites" : "☆ Add to favourites", () => toggleFav(n)],
    ["↻ Refresh", () => refresh(parse(n).sid)],
  ]);
});

// ----- server and files (step 5): reload from disk, export, import -----------------------------
function save(name, text, type = "text/csv") {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(text instanceof Blob ? text : new Blob([text], {type: type + ";charset=utf-8"}));
  a.download = name.replace(/[\\/:*?"<>|]/g, "_");
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}
function toast(html, bad) {
  const t = document.createElement("div");
  t.className = "toast" + (bad ? " bad" : ""); t.setAttribute("role", "status"); t.innerHTML = html;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), bad ? 9000 : 4000);
}
async function exportFile(srv, model, what, name, extra = {}) {
  try {
    const r = await rpc(srv, "export", {model, what, name, ...extra});
    save(r.file, r.csv);
    toast(`Exported ${esc(plural(r.rows, "row"))} to <b>${esc(r.file)}</b>.`);
  } catch (e) { toast(esc(e.message), true); }
}
// A cube's data: input cells (reloadable with Import) or every leaf cell with a value. Totals come
// from the Data tab's Export view, which writes what the pivot shows.
function exportDialog(srv, model, cube) {
  const m = modal(`<h2>Export ${esc(cube)}</h2>
    <label class="row" style="gap:8px;align-items:flex-start;margin:8px 0"><input type="radio" name="ex-what" value="inputs" checked><span><b>Input cells</b><br><span class="muted" style="font-size:13px">What was typed or loaded. Import it back to get the same cube: rules and totals recalculate.</span></span></label>
    <label class="row" style="gap:8px;align-items:flex-start;margin:8px 0"><input type="radio" name="ex-what" value="rules"><span><b>Inputs and rule-calculated values</b><br><span class="muted" style="font-size:13px">Every leaf cell with a value. Not for importing back: the rule values would become inputs.</span></span></label>
    <p style="font-size:13px"><b>Consolidations are excluded:</b> both choices write leaf cells only (text cells included). For totals, open the cube's Data tab and use <b>Export view</b>, which writes what the pivot shows, totals included.</p>
    <p class="from" style="font-size:13px;margin:8px 0">For now the Explorer exports at most <b>1,000,000 cells</b> at a time. Larger cubes: <span class="code">niisa dump ENGINE_DIR "${esc(cube)}" OUT.csv</span> (add <span class="code">--rules</span> for rule values). Streaming without a limit is coming.</p>
    <div class="row" style="margin-top:12px"><button class="btn" id="ex-go">Export</button><button class="btn2" id="ex-cancel">Cancel</button></div>`);
  $("#ex-cancel", m).onclick = closeModal;
  $("#ex-go", m).onclick = async (ev) => {
    ev.target.disabled = true; ev.target.textContent = "Exporting…";
    const rules = $("input[name=ex-what]:checked", m).value === "rules";
    closeModal();
    await exportFile(srv, model, "cube", cube, rules ? {rules: true} : {});
  };
}
const csvField = (v) => { const t = v === null || v === undefined ? "" : String(v); return /[",\r\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t; };
async function exportRules(srv, model, cube) {
  try {
    const d = await describe(srv.id, model);
    const c = d.cubes.find((x) => x.name === cube);
    save(`${model} - ${cube} rules.txt`, (c.rules || []).join("\n\n") + "\n", "text/plain");
    toast(`Exported ${esc(plural((c.rules || []).length, "rule"))}.`);
  } catch (e) { toast(esc(e.message), true); }
}
function reloadDialog(srv) {
  const open = srv.info ? srv.info.open_sandboxes : 0;
  const m = modal(`<h2>Reload from disk</h2><p>Read every model on <b>${esc(serverName(srv))}</b> again from its files: committed data and structure as saved, and any model added to or removed from its folder.</p>
    <p class="muted" style="font-size:13px">A server started with --memory-only has not saved its commits; they are lost. Reload is refused while any sandbox is open${open ? ` (${esc(open)} open now)` : ""}.</p>
    <div id="rl-out"></div><div class="row" style="margin-top:12px"><button class="btn" id="rl-go">Reload</button><button class="btn2" id="rl-cancel">Cancel</button></div>`);
  $("#rl-cancel", m).onclick = closeModal;
  $("#rl-go", m).onclick = async (ev) => {
    ev.target.disabled = true; ev.target.textContent = "Reloading…";
    try {
      const r = await rpc(srv, "reload_models");
      closeModal(); refresh(srv.id);
      toast(`Reloaded ${esc(r.reloaded.join(", "))} in ${esc(r.seconds)} s.`);
    } catch (e) { $("#rl-out", m).innerHTML = fail(e); ev.target.disabled = false; ev.target.textContent = "Reload"; }
  };
}
// Model packages (Nov 30): Package runs export_model and downloads the file it wrote; Import
// package uploads a file into the models folder's packages folder and runs import_model. Agents
// do the same with those two tools.
const PACKAGE = ".niisa.tar.gz";
async function packageFetch(srv, file) {
  const r = await fetch((srv.url || "") + "/package/download", {method: "POST", headers: {"Content-Type": "application/json", "X-Niisa-Token": srv.token || ""},
                                                             body: JSON.stringify({file})});
  if (!r.ok) { let j = {}; try { j = await r.json(); } catch (e) { /* not JSON */ } throw new Error(j.error || `${serverName(srv)} answered ${r.status}.`); }
  return r.blob();
}
function packageDialog(srv, model) {
  const m = modal(`<h2>Package ${esc(model)}</h2><p>One file holding the model as it is committed now: its dimensions, cubes, rules, subsets and every input cell.
      Give it to someone; they import it with <b>Import package…</b> on their server's page, or their agent calls <code>import_model</code>.</p>
    <p class="muted" style="font-size:13px">Left out: the commit history and open sandboxes. Links to other models travel as their definitions and last values; the other models are not included.
      A copy stays in the models folder's <code>packages</code> folder.</p>
    <div id="pk-out"></div><div class="row" style="margin-top:12px"><button class="btn" id="pk-go">Make and download</button><button class="btn2" id="pk-cancel">Cancel</button></div>`);
  $("#pk-cancel", m).onclick = closeModal;
  $("#pk-go", m).onclick = async (ev) => {
    ev.target.disabled = true; ev.target.textContent = "Making the package…";
    try {
      let file, note = "";
      try {
        const r = await rpc(srv, "export_model", {model});
        file = r.file;
        if (r.links_read) note = ` Its links read ${esc(r.links_read.join(", "))}, which ${r.links_read.length === 1 ? "is" : "are"} not in it.`;
      } catch (e) {
        // the same version packaged before: the file is the same, so it is downloaded again
        const again = /already holds '(.+\.niisa\.tar\.gz)'/.exec(e.message);
        if (!again) throw e;
        file = again[1];
      }
      ev.target.textContent = "Downloading…";
      const blob = await packageFetch(srv, file);
      save(file, blob);
      closeModal();
      toast(`Packaged <b>${esc(model)}</b> as <b>${esc(file)}</b> (${esc(bytes(blob.size))}).${note}`);
    } catch (e) { $("#pk-out", m).innerHTML = fail(e); ev.target.disabled = false; ev.target.textContent = "Make and download"; }
  };
}
function packageImportDialog(srv) {
  const m = modal(`<h2>Import a model package</h2><p class="dsub">A new model from a package file (made with Package…, or by an agent with export_model).</p>
    <h3 class="dstep"><span>1</span>The file</h3>
    ${fileZone("pk-file", ".gz,application/gzip", "a .niisa.tar.gz file")}
    <h3 class="dstep"><span>2</span>Its name here</h3>
    <label class="field">Model name<input id="pk-name" class="tsearch" style="margin:0" placeholder="the name it was exported with" aria-label="Model name"></label>
    <p class="muted" style="font-size:12px">Leave it empty to keep the package's name; give another when this server already has a model by that name.
      The new model's history starts at the import.</p>
    <div id="pk-out" class="dout"></div>
    <div class="dfoot"><button class="btn2" id="pk-cancel">Cancel</button><span class="dfoot-hint"></span><button class="btn" id="pk-go" disabled>Import</button></div>`);
  movableDialog(m); wireDrops(m);
  $("#pk-cancel", m).onclick = closeModal;
  const input = $("#pk-file", m), go = $("#pk-go", m);
  input.addEventListener("change", () => {
    const f = input.files[0];
    const ok = f && f.name.toLowerCase().endsWith(PACKAGE);
    go.disabled = !ok;
    $("#pk-out", m).innerHTML = f && !ok ? fail(`${f.name} is not a model package: its name ends in ${PACKAGE}.`) : "";
  });
  go.onclick = async () => {
    const f = input.files[0];
    if (!f) return;
    go.disabled = true; go.textContent = "Uploading…";
    try {
      const up = await fetch((srv.url || "") + "/package/upload?file=" + encodeURIComponent(f.name),
                             {method: "POST", headers: {"Content-Type": "application/gzip", "X-Niisa-Token": srv.token || ""}, body: f});
      let j = {};
      try { j = await up.json(); } catch (e) { /* not JSON */ }
      if (!up.ok) throw new Error(j.error || `${serverName(srv)} answered ${up.status}.`);
      go.textContent = "Importing…";
      const name = $("#pk-name", m).value.trim();
      const r = await rpc(srv, "import_model", {file: j.file, ...(name ? {name} : {})});
      closeModal(); refresh(srv.id);
      toast(`Imported <b>${esc(r.model)}</b> (version ${esc(r.from_version)} of ${esc(r.from_model)}).`
        + (r.links_without_source ? ` Its links read ${esc(r.links_without_source.join(", "))}, not on this server: those link cubes keep the values they were packaged with.` : ""),
        false);
    } catch (e) { $("#pk-out", m).innerHTML = fail(e); go.disabled = false; go.textContent = "Import"; }
  };
}
// Restart: the server runs its binary again (a newer installed build takes over). Agents'
// sessions reconnect by themselves; the page waits for the new process, then reconnects.
// Open sandboxes on the server page (Nov 30): who opened each and when, what it holds; its changes,
// and commit or discard, for sandboxes an agent left open (they hold back a restart).
async function serverSandboxes(srv) {
  const el = $("#srv-sandboxes");
  if (!el) return;
  let list;
  try { list = (await rpc(srv, "sandboxes", {})).sandboxes; } catch (e) { el.innerHTML = `<h3>Open sandboxes</h3>${fail(e)}`; return; }
  if (!$("#srv-sandboxes")) return;
  const who = (b) => !b || b.kind === "not recorded" ? `<span class="muted">not recorded</span>` : b.kind === "explorer" ? "the Explorer"
    : `${b.principal ? `<b>${esc(b.principal)}</b> ` : ""}${esc(b.client || b.kind)}${b.client_version ? ` <span class="tsmall">${esc(b.client_version)}</span>` : ""}${b.session ? ` <span class="tsmall">session #${esc(b.session)}</span>` : ""}`;
  el.innerHTML = `<h3>Open sandboxes</h3>` + (!list.length ? `<p class="muted" style="margin:0">None open.</p>`
    : `<table class="list"><tr><th>Model</th><th>Sandbox</th><th>Opened by</th><th>Opened</th><th>Writes</th><th>Structure changes</th><th>Base</th><th></th></tr>${list.map((s, i) =>
      `<tr><td>${esc(s.model)}</td><td><b>${esc(s.id)}</b>${s.name && s.name !== s.id ? `<div class="tsmall">${esc(s.name)}</div>` : ""}</td>`
      + `<td>${who(s.by)}${s.connected ? "" : `<div class="tsmall">not connected now</div>`}</td><td class="muted">${s.opened ? esc(when(s.opened)) : "before this build"}${sbBack(s)}</td>`
      + `<td>${fmtNum(s.writes)}</td><td>${fmtNum(s.structure_changes)}</td><td class="muted">v${esc(s.base_version)}${s.behind ? ` <span class="tsmall">(${esc(s.behind)} behind)</span>` : ""}</td>`
      + `<td style="white-space:nowrap"><button class="btn2" data-sbx="${i}" data-act="diff">Changes…</button> <button class="btn2" data-sbx="${i}" data-act="commit">Commit…</button> <button class="btn2" data-sbx="${i}" data-act="discard">Discard…</button></td></tr>`).join("")}</table>
      <p class="muted" style="font-size:12px;margin:8px 0 0">Open sandboxes come back after a restart, a kill or a crash; a restart is refused only while one is open that would not. Commit checks the sandbox first, as commit_sandbox does, and Activity records it as the Explorer's. Discard drops its writes and structure changes; it cannot be undone.</p>`);
  el.onclick = (ev) => { const b = ev.target.closest("[data-sbx]"); if (b) sandboxDialog(srv, list[+b.dataset.sbx], b.dataset.act); };
}
// Durable sandboxes (step 4): whether a sandbox came back after a restart, and one a restart would lose.
function sbBack(s) {
  const r = s.restored;
  const back = !r ? "" : `<div class="tsmall">came back after a restart${r.at ? `: ${esc(when(r.at))}` : ""}${r.refreshed_from !== null && r.refreshed_from !== undefined
    ? `, refreshed from v${esc(r.refreshed_from)}: the model's structure changed since it opened` : ""}</div>`;
  return back + (s.lost_on_restart ? `<div class="tsmall error">would not come back after a restart</div>` : "");
}
function sandboxDialog(srv, s, act) {
  const title = {diff: "Changes in", commit: "Commit", discard: "Discard"}[act];
  const what = `<b>${esc(s.id)}</b>${s.name && s.name !== s.id ? ` (${esc(s.name)})` : ""} in <b>${esc(s.model)}</b>`;
  const text = act === "commit" ? `Make its ${esc(plural(s.writes, "write"))} and ${esc(plural(s.structure_changes, "structure change"))} part of the model, as a new version.`
    : act === "discard" ? `Drop its ${esc(plural(s.writes, "write"))} and ${esc(plural(s.structure_changes, "structure change"))}. This cannot be undone.` : "";
  const m = modal(`<h2>${title} sandbox</h2><p>${what}. ${text}</p><div id="sb-diff"><p class="muted">Reading its changes…</p></div><div id="sb-out"></div>
    <div class="row" style="margin-top:12px">${act === "diff" ? "" : `<button class="btn" id="sb-go">${title}</button>`}<button class="btn2" id="sb-cancel">${act === "diff" ? "Close" : "Cancel"}</button></div>`);
  $("#sb-cancel", m).onclick = closeModal;
  const cellText = (c) => esc(Array.isArray(c) ? c.join(", ") : c && typeof c === "object" ? Object.values(c).join(", ") : String(c));
  const val = (v) => v === null || v === undefined ? `<span class="muted">empty</span>` : esc(v);
  rpc(srv, "sandbox_action", {model: s.model, sandbox: s.id, action: "diff"}).then((d) => {
    const box = $("#sb-diff", m);
    if (!box) return;
    const rows = d.changes || [];
    box.innerHTML = `<p class="muted" style="font-size:13px">${esc(plural(d.changed_inputs || 0, "input"))} different from the model now${d.truncated ? ", the first 50 shown" : ""}.</p>`
      + (rows.length ? `<div style="max-height:40vh;overflow:auto"><table class="list"><tr><th>Cube</th><th>Cell</th><th>Model now</th><th>Sandbox</th></tr>${rows.map((r) =>
        `<tr><td>${esc(r.cube)}</td><td>${cellText(r.cell)}</td><td>${val(r.against)}</td><td><b>${val(r.sandbox)}</b></td></tr>`).join("")}</table></div>` : "")
      + (d.conflicts && d.conflicts.length ? `<p class="error" style="font-size:13px">${esc(plural(d.conflicts.length, "cell"))} it wrote changed in the model since it branched.</p>` : "");
  }, (e) => { const box = $("#sb-diff", m); if (box) box.innerHTML = fail(e); });
  const go = $("#sb-go", m);
  if (go) go.onclick = async () => {
    go.disabled = true; go.textContent = act === "commit" ? "Committing…" : "Discarding…";
    try {
      const r = await rpc(srv, "sandbox_action", {model: s.model, sandbox: s.id, action: act});
      closeModal();
      toast(act === "commit" ? `Committed ${esc(s.id)} as version ${esc(r.version)}.` : `Discarded ${esc(s.id)}.`);
      refresh(srv.id);
    } catch (e) { $("#sb-out", m).innerHTML = fail(e); go.disabled = false; go.textContent = title; }
  };
}
// The server's Access tab (Dec 14): principals and their roles, grants, tokens (expiry, last use,
// Revoke…) and the latest changes. Oversight: rights are given with niisa access/principal/grant/token
// or the access tools; a token can be revoked here, to stop an agent at once.
async function drawAccess(srv) {
  const pane = $("#pane");
  pane.innerHTML = `<p class="muted">Reading…</p>`;
  let a;
  try { a = await rpc(srv, "access_info"); } catch (e) { if ($("#pane") === pane) pane.innerHTML = `<div class="card">${fail(e)}</div>`; return; }
  if ($("#pane") !== pane) return;
  const how = `<p class="muted" style="font-size:13px;margin:8px 0 0">Rights are given on the command line (<code>niisa principal</code>, <code>niisa grant</code>, <code>niisa token create</code>) or by a server admin's agent with the access tools. See <code>docs/access.md</code>.</p>`;
  if (!a.folder) { pane.innerHTML = `<div class="card"><p style="margin:0">This server serves one model, so it has no access store: every session may do everything.</p></div>`; return; }
  if (!a.store) {
    const me = esc(a.server_principal || "you");
    pane.innerHTML = `<div class="card offbanner"><h3>Access control is off</h3><p style="margin:0">This server has no access store, so nothing is checked: every agent that reaches it may read, write and commit anything, on every model, and MCP over HTTP cannot be turned on.</p>
      <p style="margin:10px 0 0">Turning it on makes <b>${me}</b> (the user this server runs as, whom your own local agents act for) server admin. From then on a principal the store does not hold may do nothing: add the others, and give their roles rights, before they connect.</p>
      <div class="row" style="margin-top:12px"><button class="btn" id="acc-on">Turn on access control</button></div><div id="acc-out"></div>
      <p class="muted" style="font-size:13px;margin:8px 0 0">The same from a terminal: <code>niisa access on</code>; <code>niisa access off</code> turns it off again. Or ask a server admin's agent: <code>create_principal</code> with <code>turn_on: true</code>.</p></div>`;
    $("#acc-on", pane).onclick = () => {
      const m = modal(`<h2>Turn on access control</h2><p><b>${me}</b> becomes server admin. Every other principal may do nothing until it is added and its roles are given rights, on every model of this server. Agents connected as ${me} keep every right.</p>
        <div id="on-out"></div><div class="row" style="margin-top:12px"><button class="btn" id="on-go">Turn on</button><button class="btn2" id="on-cancel">Cancel</button></div>`);
      $("#on-cancel", m).onclick = closeModal;
      const go = $("#on-go", m);
      go.onclick = async () => {
        go.disabled = true; go.textContent = "Turning on…";
        try { await rpc(srv, "access_on"); closeModal(); toast(`Access control is on: ${me} is server admin.`); drawAccess(srv); }
        catch (e) { $("#on-out", m).innerHTML = fail(e); go.disabled = false; go.textContent = "Turn on"; }
      };
    };
    return;
  }
  const s = a.access, day = (t) => t ? esc(new Date(t).toLocaleString(timeLocale())) : `<span class="muted">never</span>`;
  const principals = Object.entries(s.principals || {}).sort((x, y) => x[0].localeCompare(y[0]));
  const right = (r) => `<span class="rightbadge">${esc(r)}</span>`;
  const on = (g) => esc(g.model === "*" || !g.model ? "every model" : g.model) + (g.cube ? ` › ${esc(g.cube)}` : "");
  const rolesOf = (name) => principals.filter(([, p]) => (p.roles || []).some((r) => r.toLowerCase() === name.toLowerCase())).map(([n]) => esc(n));
  const roleRows = Object.keys(s.roles || {}).sort().map((r) => {
    const gs = (s.grants || []).filter((g) => g.role.toLowerCase() === r.toLowerCase());
    const what = r === "server-admin" ? "everything on the server" : gs.length ? gs.map((g) => `${on(g)} ${right(g.right)}`).join("<br>") : `<span class="muted">no grants</span>`;
    const who = rolesOf(r);
    return `<tr><td><b>${esc(r)}</b></td><td>${what}</td><td>${who.length ? who.join(", ") : `<span class="muted">nobody</span>`}</td></tr>`;
  }).join("");
  const toks = (s.tokens || []).slice().sort((x, y) => (y.last_used || "").localeCompare(x.last_used || ""));
  const tokRows = toks.map((t, i) => `<tr${t.expired ? ` class="muted"` : ""}><td><code>${esc(t.id)}</code></td><td><b>${esc(t.principal)}</b></td>`
    + `<td>${t.models && t.models.length ? t.models.map(esc).join(", ") : `<span class="muted">all it can reach</span>`}</td>`
    + `<td>${t.ceiling ? right(t.ceiling) : `<span class="muted">its rights</span>`}</td>`
    + `<td>${t.expires ? (t.expired ? `<span class="error">expired</span> ` : "") + day(t.expires) : "never"}</td><td>${day(t.last_used)}</td>`
    + `<td class="muted">${esc(t.created_by || "")}<div class="tsmall">${day(t.created)}</div></td>`
    + `<td style="text-align:right"><button class="btn2 danger" data-tok="${i}">Revoke…</button></td></tr>`).join("");
  const opText = (w) => {
    if (!w || typeof w !== "object") return esc(String(w ?? ""));
    const rest = Object.entries(w).filter(([k]) => k !== "op").map(([k, v]) => `${esc(k)} ${esc(Array.isArray(v) ? v.join(", ") : typeof v === "object" && v ? JSON.stringify(v) : String(v))}`);
    return `<b>${esc(w.op || "change")}</b> ${rest.join(" · ")}`;
  };
  pane.innerHTML = `<div class="card"><h3>Principals <span class="muted" style="font-size:12px;font-weight:normal">${principals.length}</span></h3>`
    + (principals.length ? `<table class="list"><tr><th>Principal</th><th>Kind</th><th>Roles</th></tr>${principals.map(([n, p]) =>
      `<tr><td><b>${esc(n)}</b></td><td>${esc(p.kind || "")}</td><td>${(p.roles || []).map(esc).join(", ") || `<span class="muted">none</span>`}</td></tr>`).join("")}</table>` : `<p class="muted" style="margin:0">None.</p>`)
    + `</div><div class="card"><h3>Roles and what they may do</h3><table class="list"><tr><th>Role</th><th>Grants</th><th>Principals</th></tr>${roleRows}</table>`
    + `<p class="muted" style="font-size:13px;margin:8px 0 0">A cube grant overrides the model's right for that cube. A sandbox is its opener's; a model admin may also read, commit or discard it.</p></div>`
    + `<div class="card"><h3>Tokens <span class="muted" style="font-size:12px;font-weight:normal">${toks.length}</span></h3>`
    + (toks.length ? `<table class="list"><tr><th>Token</th><th>Principal</th><th>Models</th><th>At most</th><th>Expires</th><th>Last used</th><th>Made by</th><th></th></tr>${tokRows}</table>`
      : `<p class="muted" style="margin:0">None: agents on this computer connect through the local socket as its user.</p>`)
    + `<p class="muted" style="font-size:13px;margin:8px 0 0">niisa keeps only a hash of each token. Revoking one refuses its next call; a session using it over HTTP ends.</p></div>`
    + `<div class="card"><h3>Latest changes</h3>${a.log.length ? `<table class="list"><tr><th>When</th><th>By</th><th>Change</th></tr>${a.log.map((e) =>
      `<tr><td class="muted">${day(e.ts)}</td><td>${esc(e.by || "")}</td><td>${opText(e.what)}</td></tr>`).join("")}</table>` : `<p class="muted" style="margin:0">None yet.</p>`}${how}</div>`;
  pane.onclick = (ev) => {
    const b = ev.target.closest("[data-tok]");
    if (!b) return;
    const t = toks[+b.dataset.tok];
    const m = modal(`<h2>Revoke token</h2><p>Token <code>${esc(t.id)}</code> of <b>${esc(t.principal)}</b>, last used ${day(t.last_used)}. Every call with it is refused from now on, and its HTTP sessions end. This cannot be undone: the principal needs a new token.</p>
      <div id="tok-out"></div><div class="row" style="margin-top:12px"><button class="btn danger" id="tok-go">Revoke</button><button class="btn2" id="tok-cancel">Cancel</button></div>`);
    $("#tok-cancel", m).onclick = closeModal;
    const go = $("#tok-go", m);
    go.onclick = async () => {
      go.disabled = true; go.textContent = "Revoking…";
      try { await rpc(srv, "revoke_token", {id: t.id}); closeModal(); toast(`Revoked token ${esc(t.id)} of ${esc(t.principal)}.`); drawAccess(srv); }
      catch (e) { $("#tok-out", m).innerHTML = fail(e); go.disabled = false; go.textContent = "Revoke"; }
    };
  };
}
// The Trash's page: each deleted model with Restore and Delete for good, and Empty trash.
async function drawTrash(srv) {
  const pane = $("#pane");
  pane.innerHTML = `<p class="muted">Reading…</p>`;
  const t = await rpc(srv, "trash");
  if ($("#pane") !== pane) return;
  const ms = t.models || [];
  if (!ms.length) {
    pane.innerHTML = `<div class="card"><p class="muted" style="margin:0">The trash is empty. A deleted model comes here, with its data and history, until it is restored or deleted for good.</p></div>`;
    return;
  }
  const total = ms.reduce((a, m) => a + (m.bytes || 0), 0);
  pane.innerHTML = `<div class="card"><table class="list"><tr><th>Model</th><th>Deleted</th><th>Size on disk</th><th></th></tr>${ms.map((m) =>
    `<tr><td><b>${esc(m.name)}</b></td><td>${m.deleted ? esc(new Date(m.deleted * 1000).toLocaleString(timeLocale())) : "–"}</td><td>${m.bytes == null ? "in memory" : bytes(m.bytes)}</td>`
    + `<td style="text-align:right;white-space:nowrap"><button class="btn2" data-trash="restore" data-model="${esc(m.name)}">Restore</button> `
    + `<button class="btn2 danger" data-trash="delete" data-model="${esc(m.name)}">Delete for good…</button></td></tr>`).join("")}</table>
    <div class="row" style="margin-top:12px;align-items:center;gap:12px"><button class="btn2 danger" data-trash="empty">Empty trash…</button>
    <span class="muted" style="font-size:13px">${plural(ms.length, "model")}${t.kept_on_disk ? `, ${bytes(total)} on disk` : ", kept in memory until the server stops"}. Restore brings a model back as it was deleted.</span></div>
    <div id="trash-out"></div></div>`;
  pane.onclick = async (ev) => {
    const b = ev.target.closest("[data-trash]");
    if (!b) return;
    if (b.dataset.trash !== "restore") return trashDialog(srv, b.dataset.trash, b.dataset.model, ms.length);
    b.disabled = true; b.textContent = "Restoring…";
    try {
      await rpc(srv, "trash_action", {action: "restore", model: b.dataset.model});
      toast(`Restored ${esc(b.dataset.model)}.`);
      refresh(srv.id);
    } catch (e) { $("#trash-out").innerHTML = fail(e); b.disabled = false; b.textContent = "Restore"; }
  };
}
// A model's Delete (the user, Dec 3): to the Trash, with its data and history; restored from there.
function deleteModelDialog(srv, model) {
  const m = modal(`<h2>Delete model</h2><p>Move <b>${esc(model)}</b> to the Trash of <b>${esc(serverName(srv))}</b>, with its data and history.
    Agents and the Explorer no longer see it; Restore in the Trash brings it back as it is now.</p>
    <p class="muted" style="font-size:13px">Refused while another model's links read it, while it has open sandboxes, or if it is the server's only model.</p>
    <div id="dm-out"></div><div class="row" style="margin-top:12px"><button class="btn danger" id="dm-go">Move to Trash</button><button class="btn2" id="dm-cancel">Cancel</button></div>`);
  $("#dm-cancel", m).onclick = closeModal;
  $("#dm-go", m).onclick = async (ev) => {
    ev.target.disabled = true; ev.target.textContent = "Deleting…";
    try {
      await rpc(srv, "delete_model", {model});
      closeModal();
      toast(`Moved ${esc(model)} to the Trash.`);
      if (parse(state.node).sid === srv.id && parse(state.node).model === model) state.node = "server|" + srv.id;
      refresh(srv.id);
    } catch (e) { $("#dm-out", m).innerHTML = fail(e); ev.target.disabled = false; ev.target.textContent = "Move to Trash"; }
  };
}
function trashDialog(srv, action, model, count) {
  const all = action === "empty";
  const m = modal(`<h2>${all ? "Empty the trash" : "Delete for good"}</h2>
    <p>Delete ${all ? `all ${esc(plural(count, "model"))} in the trash of <b>${esc(serverName(srv))}</b>` : `<b>${esc(model)}</b>`} for good, with ${all ? "their" : "its"} data and history.</p>
    <p class="error" style="font-size:13px">This cannot be undone: ${all ? "they" : "it"} cannot be restored afterwards.</p>
    <div id="tr-out"></div><div class="row" style="margin-top:12px"><button class="btn danger" id="tr-go">Delete for good</button><button class="btn2" id="tr-cancel">Cancel</button></div>`);
  $("#tr-cancel", m).onclick = closeModal;
  $("#tr-go", m).onclick = async (ev) => {
    ev.target.disabled = true; ev.target.textContent = "Deleting…";
    try {
      const r = await rpc(srv, "trash_action", all ? {action: "empty"} : {action: "delete", model});
      closeModal();
      toast(`Deleted ${esc(r.deleted_for_good.join(", ") || "nothing")} for good.`);
      refresh(srv.id);
    } catch (e) { $("#tr-out", m).innerHTML = fail(e); ev.target.disabled = false; ev.target.textContent = "Delete for good"; }
  };
}
function restartDialog(srv, normal) {
  const info = srv.info || {}, d = info.details || {}, open = info.open_sandboxes || 0;
  const built = d.built ? new Date(d.built * 1000).toLocaleString(timeLocale()) : "unknown";
  const m = modal(`<h2>Restart ${normal ? "normally" : "server"}</h2><p>Stop <b>${esc(serverName(srv))}</b> and start it again from its binary, ${normal
      ? "out of safe mode: every model it can open is served for reading and writing again, and links between models are filled. Models left out with --only or --skip are opened too."
      : "with the same models and settings."} A newer build installed since it started takes over (this one: ${esc(d.binary || "?")}, built ${esc(built)}).</p>
    <p class="muted" style="font-size:13px">Committed data is kept, and open sandboxes come back as they were${open ? ` (${esc(open)} open now)` : ""}; one whose model's structure changed since it opened comes back refreshed. Restart is refused only while a sandbox is open that would not come back. A call in progress finishes first; agents connected through niisa connect reconnect by themselves.</p>
    <div id="rs-out"></div><div class="row" style="margin-top:12px"><button class="btn" id="rs-go">Restart</button><button class="btn2" id="rs-cancel">Cancel</button></div>`);
  $("#rs-cancel", m).onclick = closeModal;
  $("#rs-go", m).onclick = async (ev) => {
    ev.target.disabled = true; ev.target.textContent = "Restarting…";
    try {
      const r = await rpc(srv, "restart", normal ? {normal: true} : {});
      const was = r.instance, until = Date.now() + 60000;
      let fresh = null;
      while (Date.now() < until) {
        await new Promise((ok) => setTimeout(ok, 700));
        try { const i = await rpc(srv, "server_info", {}); if (i.instance && i.instance !== was) { fresh = i; break; } } catch (e) { /* still starting */ }
      }
      if (!fresh) throw new Error("The server did not come back within a minute; see its log, or start it again (Claude Desktop does on its next session).");
      srv.info = fresh; closeModal(); refresh(srv.id);
      const b = fresh.details.built ? new Date(fresh.details.built * 1000).toLocaleString(timeLocale()) : "?";
      toast(`Restarted: binary built ${esc(b)}.`);
    } catch (e) { $("#rs-out", m).innerHTML = fail(e); ev.target.disabled = false; ev.target.textContent = "Restart"; }
  };
}
// Import: the chosen CSV goes to the server, which checks it with load_data (dry run) and, on a
// second press, loads it. A load commits at once; it can be undone by reverting that version.
function importDialog(srv, model, cube) {
  const m = modal(`<h2>Import data into ${esc(cube)}</h2><p class="dsub">Load cells from a CSV file. Check it first: nothing changes until you load.</p>
    <h3 class="dstep"><span>1</span>The file</h3>
    ${fileZone("im-file", ".csv,text/csv", "a CSV file")}
    ${helpBox(`<ul><li>A header row.</li><li>One column per dimension of ${esc(cube)}, named as the dimension.</li><li>A <code>value</code> column with the numbers or text.</li><li>A cube export from Niisa has this shape.</li></ul>`)}
    <h3 class="dstep"><span>2</span>Options</h3>
    <div class="fgrid"><label class="field">Mode<select id="im-mode"><option value="set">Set: replace the cells named</option><option value="add">Add: add to what is there</option></select></label>
      <label class="field">Decimal separator<select id="im-dec">${DECIMALS}</select></label></div>
    ${optBox("im-round", "Round extra decimals", "Otherwise a value with more decimals than its cell keeps is refused.")}
    <div id="im-out" class="dout"></div>
    ${dialogFoot("im", "Load and commit")}`);
  movableDialog(m); wireDrops(m);
  let text = null, checked = false;
  const args = () => ({model, cube, csv: text, mode: $("#im-mode", m).value, ...($("#im-dec", m).value ? {decimal: $("#im-dec", m).value} : {}), ...($("#im-round", m).checked ? {round: true} : {})});
  const summary = (r) => `<table class="props">${Object.entries(r).filter(([k, v]) => v !== null && v !== "" && typeof v !== "object" && !RESULT_HIDDEN.includes(k)).map(([k, v]) => `<tr><th>${esc(k.replace(/_/g, " "))}</th><td>${esc(v)}</td></tr>`).join("")}</table>`
    + Object.entries(r).filter(([k, v]) => v && typeof v === "object" && k !== "context").map(([k, v]) => `<details><summary>${esc(k.replace(/_/g, " "))}</summary><pre class="code" style="white-space:pre-wrap;max-height:180px;overflow:auto">${esc(JSON.stringify(v, null, 1).slice(0, 4000))}</pre></details>`).join("");
  const reset = () => { checked = false; $("#im-load", m).disabled = true; };
  $("#im-cancel", m).onclick = closeModal;
  ["im-mode", "im-dec", "im-round"].forEach((id) => { $("#" + id, m).onchange = reset; });
  $("#im-file", m).onchange = async (ev) => {
    reset(); const f = ev.target.files[0];
    if (!f) { text = null; return; }
    if (f.size > 60 * 1024 * 1024) { text = null; $("#im-out", m).innerHTML = fail(new Error("The Explorer imports files up to 60 MB; load larger ones with load_data from the import folder.")); return; }
    text = await f.text(); picked(m, "im-file", f, text);
  };
  $("#im-check", m).onclick = async (ev) => {
    if (!text) { $("#im-out", m).innerHTML = fail(new Error("Choose a CSV file first.")); return; }
    ev.target.disabled = true;
    try { const r = await rpc(srv, "import", {...args(), dry_run: true}); $("#im-out", m).innerHTML = `<h4 class="dres ok">Checked: nothing has changed yet</h4>` + summary(r); checked = true; $("#im-load", m).disabled = false; }
    catch (e) { $("#im-out", m).innerHTML = fail(e); reset(); }
    ev.target.disabled = false;
  };
  $("#im-load", m).onclick = async (ev) => {
    if (!checked) return;
    if (!ev.target.dataset.sure) { ev.target.dataset.sure = "1"; ev.target.textContent = "Click again to load and commit"; return; }
    ev.target.disabled = true; ev.target.textContent = "Loading…";
    try { const r = await rpc(srv, "import", {...args(), dry_run: false}); $("#im-out", m).innerHTML = `<h4 class="dres done">Loaded and committed</h4>` + summary(r) + `<p class="muted" style="font-size:12px">To undo it, use Undo… on its row in the model's Activity tab.</p>`; refresh(srv.id); }
    catch (e) { $("#im-out", m).innerHTML = fail(e); }
    ev.target.textContent = "Load and commit"; delete ev.target.dataset.sure; reset();
  };
}

// Shared parts of the import dialogs (the user, Nov 29: tidy them): numbered steps, a drop zone
// for the file, the file's format folded away, options with a line each, and a footer with
// Cancel on the left and Check, then the action, on the right.
const fileZone = (id, accept, what, small) => `<label class="drop${small ? " small" : ""}" for="${id}" data-drop-zone><input type="file" id="${id}" accept="${accept}" class="vh">`
  + `<span class="drop-main" id="${id}-main">Choose ${what}</span><span class="drop-sub" id="${id}-sub">or drop it here</span></label>`;
const DECIMALS = `<option value="">as the model says</option><option value=".">1234.56 (point)</option><option value=",">1.234,56 (comma)</option>`;
// Answer fields written for agents (how to call again): the dialog says it in its own words.
const RESULT_HIDDEN = ["dry_run", "note", "context"];
const helpBox = (html) => `<details class="help"><summary>What the file needs</summary>${html}</details>`;
const optBox = (id, label, desc) => `<label class="opt"><input type="checkbox" id="${id}"><span><b>${label}</b>${desc ? `<small>${desc}</small>` : ""}</span></label>`;
const dialogFoot = (p, action) => `<div class="dfoot"><button class="btn2" id="${p}-cancel">Cancel</button><span class="dfoot-hint">Check, then ${esc(action.toLowerCase())}.</span>`
  + `<button class="btn2" id="${p}-check">Check</button><button class="btn" id="${p}-load" disabled>${esc(action)}</button></div>`;
// A file chosen (or dropped): the zone names it, with its rows for a CSV.
function picked(m, id, f, text) {
  const zone = $(`label[for="${id}"]`, m);
  if (!zone) return;
  zone.classList.toggle("has", !!f);
  $(`#${id}-main`, m).textContent = f ? f.name : zone.dataset.what;
  $(`#${id}-sub`, m).textContent = f ? (text !== undefined ? `${plural(text.split("\n").filter((l) => l.trim()).length - 1, "row")} · ` : "") + bytes(f.size) + " · choose another" : "or drop it here";
}
function wireDrops(m) {
  for (const zone of m.querySelectorAll("[data-drop-zone]")) {
    const input = zone.querySelector("input"), id = input.id;
    zone.dataset.what = $(`#${id}-main`, m).textContent;
    input.addEventListener("change", () => { const f = input.files[0]; picked(m, id, f); });
    zone.addEventListener("dragover", (ev) => { ev.preventDefault(); zone.classList.add("over"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("over"));
    zone.addEventListener("drop", (ev) => { ev.preventDefault(); zone.classList.remove("over");
      if (ev.dataTransfer.files.length) { input.files = ev.dataTransfer.files; input.dispatchEvent(new Event("change")); } });
  }
}

// The naming rules (stage plan, Nov 26), shown beside every place a name is given: on hover and
// on focus (keyboard), and read out by screen readers.
const NAMING_RULES = "Names can hold letters, digits, spaces and signs: : , ! ; ' + / # ~ and paired brackets all work, also in rules. "
  + "Refused for new names: an empty name; a name starting with #_ (kept for the names Niisa makes); more than 255 characters; "
  + "square brackets that do not pair up, or a name wholly in [ ] or { } (a rule would read them as its own). "
  + "Tabs, line breaks and runs of spaces become one space, and outer spaces are dropped. "
  + "Names ignore case and spacing: 'Sales' and 'sales' name the same element, so a second row with it gives it a second parent. "
  + "Names a model already has keep working.";
// A refusal, with the naming rules beside it when a name broke them.
const refusedName = (e) => fail(e) + (/has an empty name|reserved for the names niisa generates|characters long; names are at most|brackets a rule would read/.test(e.message || "")
  ? `<p class="muted" style="font-size:12px;margin:4px 0 0">See the naming rules ${namingInfo()}</p>` : "");
const namingInfo = () => `<span class="info" tabindex="0" role="note" aria-label="${esc(NAMING_RULES)}" data-tip="${esc(NAMING_RULES)}">ⓘ</span>`;

// Import a dimension: the chosen CSV goes to the server, which checks it with load_dimension
// (dry run) and, on a second press, loads it and commits. dim null: a new dimension, named here.
function importDimDialog(srv, model, dim) {
  const m = modal(`<h2>${dim ? `Import elements into ${esc(dim)}` : "Import a new dimension"}</h2><p class="dsub">${dim ? "Add elements, parents and attribute values from a CSV file." : "A new dimension, its hierarchy and attributes from a CSV file."} Check it first: nothing changes until you load.</p>
    ${dim ? "" : `<h3 class="dstep"><span>1</span>Name</h3><div class="fgrid"><label class="field"><span>Name of the new dimension ${namingInfo()}</span><input id="di-name" placeholder="e.g. Region"></label></div>`}
    <h3 class="dstep"><span>${dim ? 1 : 2}</span>The file</h3>
    ${fileZone("di-file", ".csv,text/csv", "a CSV file")}
    ${helpBox(`<ul><li><code>element</code>: the element's name (required; also <code>child</code>).</li><li><code>parent</code>: its total; blank for a top element. An element may have a row per parent.</li><li><code>weight</code>: how it counts in its total; 1 if blank.</li><li><code>type</code>: a cell type such as fixed(2) or text, for a measures dimension; usually blank.</li><li>Every other column is an attribute; after choosing the file, untick any to leave out.</li><li>Names follow the naming rules ${namingInfo()}. A dimension export from Niisa has this shape.</li></ul>`)}
    <div id="di-cols" class="dcols"></div>
    ${dim ? `<h3 class="dstep"><span>2</span>Options</h3>
      ${optBox("di-move", "Move existing elements", "They take the file's parents and weights; their data and attributes stay with them. To insert a level, list each new total under its parent and give the existing elements their new totals as parents.")}
      ${optBox("di-delete", "Delete elements the file does not list", "Their data is cleared. Undo it from the model's Activity.")}` : ""}
    <div id="di-out" class="dout"></div>
    ${dialogFoot("di", "Load and commit")}`);
  movableDialog(m); wireDrops(m);
  let text = null, checked = false;
  const name = () => dim || ($("#di-name", m).value || "").trim();
  const flag = (id) => { const el = $("#" + id, m); return el && el.checked; };
  const ignored = () => [...m.querySelectorAll("#di-cols input[data-col]")].filter((x) => !x.checked).map((x) => x.dataset.col);
  const args = () => ({model, dimension: name(), csv: text, ...(flag("di-move") ? {move: true} : {}), ...(flag("di-delete") ? {delete: true} : {}),
                       ...(ignored().length ? {ignore_columns: ignored()} : {})});
  // The header's columns other than element, parent, weight and type (and their aliases): each a choice.
  const RESERVED_COLS = ["element", "child", ":child", ":element", "parent", ":parent", "weight", ":weight", "type", ":type", "nodetype", ":nodetype"];
  const headerOf = (t) => { const line = (t.split(/\r?\n/)[0] || "").replace(/^\uFEFF/, ""), out = []; let cur = "", q = false;
    const count = (c) => line.split(c).length - 1, sep = count("\t") > 0 ? "\t" : count(";") > count(",") ? ";" : ",";
    for (const ch of line) { if (ch === '"') q = !q; else if (ch === sep && !q) { out.push(cur.trim()); cur = ""; } else cur += ch; }
    out.push(cur.trim()); return out.filter(Boolean); };
  const ROLE = {element: "element", child: "element", ":child": "element", ":element": "element", parent: "parent", ":parent": "parent",
                weight: "weight", ":weight": "weight", type: "type", ":type": "type", nodetype: "type", ":nodetype": "type"};
  const showColumns = () => {
    const head = text ? headerOf(text) : [];
    const others = head.filter((h) => !RESERVED_COLS.includes(h.toLowerCase()));
    const used = head.filter((h) => ROLE[h.toLowerCase()]);
    const usedLine = head.length ? `<p style="margin:8px 0 4px"><b>Hierarchy columns:</b> ${used.length ? used.map((h) => `<code>${esc(h)}</code> → ${esc(ROLE[h.toLowerCase()])}`).join(", ") : "none found"}${used.some((h) => ROLE[h.toLowerCase()] === "element") ? "" : ` <span style="color:var(--error)">(no element column: name one element, child or :child)</span>`}</p>` : "";
    $("#di-cols", m).innerHTML = usedLine + (others.length ? `<p style="margin:8px 0 4px"><b>Other columns</b> (${esc(others.length)}), loaded as attributes when ticked: <label class="row" style="display:inline-flex;gap:4px;margin-left:8px"><input type="checkbox" id="di-all" checked> all</label></p><div class="row" style="flex-wrap:wrap;gap:4px 14px;max-height:200px;overflow:auto">${others.map((h) => `<label class="row" style="gap:4px"><input type="checkbox" data-col="${esc(h)}" checked> ${esc(h)}</label>`).join("")}</div>` : "");
    const boxes = [...m.querySelectorAll("#di-cols input[data-col]")], all = $("#di-all", m);
    const sync = () => { if (!all) return; const on = boxes.filter((x) => x.checked).length; all.checked = on === boxes.length; all.indeterminate = on > 0 && on < boxes.length; };
    boxes.forEach((el) => { el.onchange = () => { sync(); reset(); }; });
    if (all) all.onchange = () => { boxes.forEach((x) => { x.checked = all.checked; }); all.indeterminate = false; reset(); };
  };
  const summary = (r) => `<table class="props">${Object.entries(r).filter(([k, v]) => v !== null && v !== "" && typeof v !== "object" && !RESULT_HIDDEN.includes(k)).map(([k, v]) => `<tr><th>${esc(k.replace(/_/g, " "))}</th><td>${esc(v)}</td></tr>`).join("")}</table>`
    + Object.entries(r).filter(([k, v]) => v && typeof v === "object" && k !== "context").map(([k, v]) => `<details${["not_applied", "refused"].includes(k) ? " open" : ""}><summary>${esc(k.replace(/_/g, " "))}${Array.isArray(v) ? ` (${esc(v.length)})` : ""}</summary><pre class="code" style="white-space:pre-wrap;max-height:180px;overflow:auto">${esc(JSON.stringify(v, null, 1).slice(0, 4000))}</pre></details>`).join("");
  const reset = () => { checked = false; $("#di-load", m).disabled = true; };
  $("#di-cancel", m).onclick = closeModal;
  ["di-move", "di-delete", "di-name"].forEach((id) => { const el = $("#" + id, m); if (el) el.oninput = el.onchange = reset; });
  $("#di-file", m).onchange = async (ev) => {
    reset(); const f = ev.target.files[0];
    if (!f) { text = null; return; }
    if (f.size > 60 * 1024 * 1024) { text = null; $("#di-out", m).innerHTML = fail(new Error("The Explorer imports files up to 60 MB; load larger ones with load_dimension from the import folder.")); return; }
    text = await f.text(); showColumns(); picked(m, "di-file", f, text);
  };
  $("#di-check", m).onclick = async (ev) => {
    if (!name()) { $("#di-out", m).innerHTML = fail(new Error("Name the new dimension first.")); return; }
    if (!text) { $("#di-out", m).innerHTML = fail(new Error("Choose a CSV file first.")); return; }
    ev.target.disabled = true;
    try { const r = await rpc(srv, "import_dimension", {...args(), dry_run: true}); $("#di-out", m).innerHTML = `<h4 class="dres ok">Checked: nothing has changed yet</h4>` + summary(r); checked = true; $("#di-load", m).disabled = false; }
    catch (e) { $("#di-out", m).innerHTML = refusedName(e); reset(); }
    ev.target.disabled = false;
  };
  $("#di-load", m).onclick = async (ev) => {
    if (!checked) return;
    if (!ev.target.dataset.sure) { ev.target.dataset.sure = "1"; ev.target.textContent = "Click again to load and commit"; return; }
    ev.target.disabled = true; ev.target.textContent = "Loading…";
    try { const r = await rpc(srv, "import_dimension", {...args(), dry_run: false}); $("#di-out", m).innerHTML = `<h4 class="dres done">Loaded and committed</h4>` + summary(r) + `<p class="muted" style="font-size:12px">To undo it, use Undo… on its row in the model's Activity tab.</p>`; refresh(srv.id); }
    catch (e) { $("#di-out", m).innerHTML = refusedName(e); }
    ev.target.textContent = "Load and commit"; delete ev.target.dataset.sure; reset();
  };
}

// Import a new cube (Nov 28): a CSV whose columns name the model's dimensions, and a value
// column (as a cube export writes it). load_cube checks every row against the new cube (dry
// run), then adds the cube and loads it on a second press.
function importCubeDialog(srv, model) {
  const m = modal(`<h2>Import a new cube</h2><p class="dsub">A new cube and its data from a CSV file. Check it first: nothing changes until you add it.</p>
    <h3 class="dstep"><span>1</span>The data file</h3>
    ${fileZone("ic-file", ".csv,text/csv", "a CSV file")}
    ${helpBox(`<ul><li>A header row.</li><li>One column per dimension of the new cube, named as ${esc(model)}'s dimensions, in the cube's order. Import a missing dimension first.</li><li>A <code>value</code> column.</li><li>A cube export from Niisa or another planning tool usually has this shape.</li></ul>`)}
    <div id="ic-cols" class="dcols"></div>
    <h3 class="dstep"><span>2</span>The cube</h3>
    <div class="fgrid"><label class="field"><span>Name ${namingInfo()}</span><input id="ic-name" placeholder="Taken from the file name"></label>
      <label class="field">Cell type<input id="ic-type" placeholder="fixed(2)"><span class="hint">fixed(n) keeps n decimals; blank: fixed(2)</span></label></div>
    <label class="field">Description<input id="ic-desc" placeholder="What the cube holds"></label>
    <h3 class="dstep"><span>3</span>Options</h3>
    <div class="fgrid"><label class="field">Decimal separator<select id="ic-dec">${DECIMALS}</select></label>
      ${optBox("ic-round", "Round extra decimals", "Otherwise a value with more decimals than the cell type keeps is refused.")}</div>
    <div id="ic-out" class="dout"></div>
    ${dialogFoot("ic", "Add the cube and load")}`);
  movableDialog(m); wireDrops(m);
  let text = null, checked = false;
  const val = (id) => ($("#" + id, m).value || "").trim();
  const args = () => ({model, cube: val("ic-name"), csv: text, ...(val("ic-desc") ? {description: val("ic-desc")} : {}), ...(val("ic-type") ? {default_type: val("ic-type")} : {}),
                       ...(val("ic-dec") ? {decimal: val("ic-dec")} : {}), ...($("#ic-round", m).checked ? {round: true} : {})});
  const headerOf = (t) => { const line = (t.split(/\r?\n/)[0] || "").replace(/^\uFEFF/, ""), out = []; let cur = "", q = false;
    const count = (c) => line.split(c).length - 1, sep = count("\t") > 0 ? "\t" : count(";") > count(",") ? ";" : ",";
    for (const ch of line) { if (ch === '"') q = !q; else if (ch === sep && !q) { out.push(cur.trim()); cur = ""; } else cur += ch; }
    out.push(cur.trim()); return out.filter(Boolean); };
  const showColumns = async () => {
    const head = text ? headerOf(text) : [];
    let dims = [];
    try { dims = (await described(srv.id, model)).dimensions.map((x) => x.name); } catch (e) { /* matched on the server anyway */ }
    const norm = (x) => x.toLowerCase().replace(/\s+/g, " ").trim();
    const row = (h) => { const v = ["value", "#value"].includes(norm(h)), d = dims.find((x) => norm(x) === norm(h));
      return `<tr><td><code>${esc(h)}</code></td><td>${v ? "the values" : d ? `dimension ${esc(d)}` : `<span style="color:var(--error)">not a dimension of ${esc(model)}: import it first</span>`}</td></tr>`; };
    $("#ic-cols", m).innerHTML = head.length ? `<table class="props" style="margin:4px 0 8px">${head.map(row).join("")}</table>` : "";
  };
  const summary = (r) => `<table class="props">${Object.entries(r).filter(([k, v]) => v !== null && v !== "" && typeof v !== "object" && !RESULT_HIDDEN.includes(k)).map(([k, v]) => `<tr><th>${esc(k.replace(/_/g, " "))}</th><td>${esc(v)}</td></tr>`).join("")}</table>`
    + Object.entries(r).filter(([k, v]) => v && typeof v === "object" && k !== "context").map(([k, v]) => `<details${k === "refused_by_reason" ? " open" : ""}><summary>${esc(k.replace(/_/g, " "))}</summary><pre class="code" style="white-space:pre-wrap;max-height:180px;overflow:auto">${esc(JSON.stringify(v, null, 1).slice(0, 4000))}</pre></details>`).join("");
  const reset = () => { checked = false; $("#ic-load", m).disabled = true; };
  $("#ic-cancel", m).onclick = closeModal;
  ["ic-name", "ic-desc", "ic-type", "ic-dec", "ic-round"].forEach((id) => { const el = $("#" + id, m); el.oninput = el.onchange = reset; });
  $("#ic-file", m).onchange = async (ev) => {
    reset(); const f = ev.target.files[0];
    if (!f) { text = null; return; }
    if (f.size > 60 * 1024 * 1024) { text = null; $("#ic-out", m).innerHTML = fail(new Error("The Explorer imports files up to 60 MB; load larger ones with load_cube from the import folder.")); return; }
    text = await f.text();
    if (!val("ic-name")) $("#ic-name", m).value = f.name.replace(/\.csv$/i, "");
    await showColumns();
    picked(m, "ic-file", f, text);
  };
  $("#ic-check", m).onclick = async (ev) => {
    if (!val("ic-name")) { $("#ic-out", m).innerHTML = fail(new Error("Name the new cube first.")); return; }
    if (!text) { $("#ic-out", m).innerHTML = fail(new Error("Choose a CSV file first.")); return; }
    ev.target.disabled = true;
    try { const r = await rpc(srv, "import_cube", {...args(), dry_run: true}); $("#ic-out", m).innerHTML = `<h4 class="dres ok">Checked: nothing has changed yet</h4>` + summary(r); checked = true; $("#ic-load", m).disabled = false; }
    catch (e) { $("#ic-out", m).innerHTML = refusedName(e); reset(); }
    ev.target.disabled = false;
  };
  $("#ic-load", m).onclick = async (ev) => {
    if (!checked) return;
    if (!ev.target.dataset.sure) { ev.target.dataset.sure = "1"; ev.target.textContent = "Click again to add and load"; return; }
    ev.target.disabled = true; ev.target.textContent = "Loading…";
    try { const r = await rpc(srv, "import_cube", {...args(), dry_run: false}); $("#ic-out", m).innerHTML = `<h4 class="dres done">Added and loaded</h4>` + summary(r) + `<p class="muted" style="font-size:12px">Two versions: the cube, then its data. To undo, use Undo… on their rows in the model's Activity tab, the data first.</p>`; refresh(srv.id); }
    catch (e) { $("#ic-out", m).innerHTML = refusedName(e); }
    ev.target.textContent = "Add the cube and load"; delete ev.target.dataset.sure; reset();
  };
}

// ----- the main pane --------------------------------------------------------------------------
const TABS = {trash: ["Models"], server: ["Connection", "Map", "Access", "Logs"], model: ["Overview", "Map", "Links", "Security", "Activity"], cube: ["Overview", "Rules", "Data", "Activity"], dim: ["Overview", "Elements", "Attributes", "Subsets", "Activity"]};
const DEFAULT_TAB = {trash: "Models", server: "Connection", model: "Overview", cube: "Data", dim: "Overview"};
let drawn = 0;   // guards against a slow answer drawing over a newer page

// The last drawn content of a page part, by page (node, tab) and part: while a new read waits (an
// agent's change holds the server), it stays on screen dimmed with "Updating…" instead of "Reading…".
const lastDrawn = {};
const HELD = ["el-grid", "pv-box", "act-list", "pane"];
function keepDrawn() {
  const page = $("#main").dataset.shown;
  if (!page) return;
  for (const id of HELD) {
    const el = $("#" + id);
    if (el && !el.querySelector(".held") && !/^\s*<p class="muted"[^>]*>Reading…<\/p>\s*$/.test(el.innerHTML)) lastDrawn[page + "|" + id] = el.innerHTML;
  }
}
const pageKey = () => { const p = parse(state.node); return state.node + "|" + (state.tab[p.kind] || ""); };
const held = (id, style) => {
  const h = lastDrawn[pageKey() + "|" + id];
  return h ? `<div class="held"><div class="held-note">Updating… the last data read is shown until the new read comes back.</div><div class="held-body">${h}</div></div>`
           : `<p class="muted"${style ? ` style="${style}"` : ""}>Reading…</p>`;
};
async function renderMain() {
  keepDrawn();
  const ticket = ++drawn, p = parse(state.node), srv = serverById(p.sid), main = $("#main");
  if (!srv) { state.node = "server|here"; return renderMain(); }
  const tab = TABS[p.kind].includes(state.tab[p.kind]) ? state.tab[p.kind] : DEFAULT_TAB[p.kind];
  // Full view belongs to the page it was asked on: another page or tab leaves it (the user, Dec 29).
  if (state.maximised && main.dataset.shown && main.dataset.shown !== state.node + "|" + (state.tab[p.kind] || "")) { state.maximised = false; document.body.classList.remove("maxed"); showTreeButton(); }
  main.dataset.shown = state.node + "|" + (state.tab[p.kind] || "");
  const crumbs = [["server|" + p.sid, serverName(srv)]];
  if (p.model) crumbs.push([`model|${p.sid}|${p.model}`, p.model]);
  if (p.name) crumbs.push([state.node, p.name]);
  const head = (glyph, title, sub, tag, extra) => `<div class="crumbs"><button class="back" id="back"${state.history.length ? "" : " disabled"}>← Back</button>`
    + crumbs.map(([n, l], i) => `<button class="crumb" data-go="${esc(n)}">${esc(l)}</button>${i < crumbs.length - 1 ? "<span>›</span>" : ""}`).join("") + `</div>`
    + `<h2 class="title"><span class="glyph${tag ? " link" : ""}">${glyph}</span>${esc(title)}${tag ? ` <span class="tag">${esc(tag)}</span>` : ""}</h2><p class="sub">${esc(sub)}${extra || ""}</p>`
    + ((((srv.info || {}).models || []).find((m) => m.name === p.model) || {}).warnings || []).map((w) => `<div class="mwarn" role="status">${esc(w)}</div>`).join("")
    + `<div class="tabs" role="tablist">${TABS[p.kind].map((t) => `<button class="tab${t === tab ? " on" : ""}" role="tab" data-tab="${t}">${t}</button>`).join("")}</div><div id="pane"></div>`;
  try {
    if (p.kind === "server") {
      main.innerHTML = head("◉", serverName(srv), serverAddr(srv));
      return tab === "Logs" ? drawLogs(srv) : tab === "Access" ? drawAccess(srv) : tab === "Map" ? drawMap(srv) : drawServer(srv);
    }
    if (p.kind === "trash") {
      main.innerHTML = head(TRASH_ICON, "Trash", `Models deleted from ${serverName(srv)}, kept with their data and history until restored or deleted for good. Agents can move models here and restore them, but only you can delete one for good. Cubes, dimensions, elements, attributes and links deleted inside a model are not listed here: reverting the commit that deleted them brings them back.`);
      return drawTrash(srv);
    }
    if (srv.status !== "connected") { main.innerHTML = head("◉", p.name || p.model, "") ; $("#pane").innerHTML = `<p class="muted">${esc(serverName(srv))} is not connected.</p>`; return; }
    const d = await described(p.sid, p.model);
    if (ticket !== drawn) return;
    if (p.kind === "model") {
      main.innerHTML = head("M", p.model, `${plural(userCubes(d).length, "cube")} · ${plural(userDims(d).length, "dimension")} · `, "", versionLink(p.sid, p.model, versionOf(srv, p.model)));
      return ({Overview: drawModelOverview, Map: () => drawMap(srv, p.model), Links: drawLinks, Security: drawSecurity, Activity: drawActivity})[tab](d, p);
    }
    if (p.kind === "cube") {
      const c = d.cubes.find((x) => x.name === p.name);
      if (!c) throw new Error(`There is no cube '${p.name}' in ${p.model} now.`);
      main.innerHTML = head(c.kind === "link" ? "⇄" : "▦", c.name, c.kind === "link" ? `Linked from ${c.of} (read only).` : c.dimensions.join(" × "), c.kind === "link" ? "read-only link" : "");
      return ({Overview: drawCubeOverview, Rules: drawRules, Data: drawData, Activity: (d, p, c) => drawActivity(d, p, c, "cube")})[tab](d, p, c);
    }
    const dim = d.dimensions.find((x) => x.name === p.name);
    if (!dim) throw new Error(`There is no dimension '${p.name}' in ${p.model} now.`);
    main.innerHTML = head(DIM_ICON, dim.name, `${plural(dim.elements, "element")}, ${plural(dim.leaves, "leaf", "leaves")}${dim.default ? `, default ${dim.default}` : ""}. Dimension of ${p.model}.`);
    return ({Overview: drawDimOverview, Elements: drawElements, Attributes: drawAttributes, Subsets: drawSubsets, Activity: (d, p, x) => drawActivity(d, p, x, "dim")})[tab](d, p, dim);
  } catch (e) {
    if (ticket === drawn) ($("#pane") || main).innerHTML = fail(e);
  }
}
$("#main").addEventListener("click", (ev) => {
  const t = ev.target.closest("[data-tab]");
  if (t && t.closest(".tabs")) { state.tab[parse(state.node).kind] = t.dataset.tab; writeHash(); return renderMain(); }
  const again = ev.target.closest("[data-reopen]");
  if (again) {
    const srv = serverById(parse(state.node).sid);
    again.disabled = true;
    return rpc(srv, "open_model", {model: again.dataset.reopen}).then(() => refresh(srv.id), (e) => { again.disabled = false; toast(esc(e.message), true); });
  }
  const g = ev.target.closest("[data-go]");
  if (g && g.dataset.tabto) return go(g.dataset.go, g.dataset.tabto);
  if (g && g.dataset.go !== state.node) return go(g.dataset.go);
  if (ev.target.closest("#back")) back();
});

// ----- server ---------------------------------------------------------------------------------
const bytes = (n) => n < 1024 ? `${n} B` : n < 1 << 20 ? `${(n / 1024).toFixed(1)} KB` : n < 1 << 30 ? `${(n / (1 << 20)).toFixed(1)} MB` : `${(n / (1 << 30)).toFixed(2)} GB`;
const when = (secs) => { const d = new Date(secs * 1000), ago = Math.max(0, Date.now() / 1000 - secs);
  const rel = ago < 90 ? "just now" : ago < 5400 ? `${Math.round(ago / 60)} min ago` : ago < 129600 ? `${Math.round(ago / 3600)} h ago` : `${Math.round(ago / 86400)} days ago`;
  return `${d.toLocaleString(timeLocale())} (${rel})`; };
// The server itself: which build runs, how it saves, where its models live, memory against its limit.
function serverCard(info) {
  const x = info.details;
  if (!x) return "";
  const row = (k, v) => v === undefined || v === null || v === "" ? "" : `<tr><th>${k}</th><td>${v}</td></tr>`;
  return `<div class="card"><h3>Server</h3><table class="props">
    ${row("Engine", esc(info.engine))}
    ${row("Binary", x.binary ? `<span class="code" style="font-size:12px">${esc(x.binary)}</span>${x.built ? `<div class="muted" style="font-size:12px">built ${esc(when(x.built))}</div>` : ""}` : "")}
    ${row("Saves", esc(x.saves))}
    ${row("Models folder", x.folder ? `<span class="code" style="font-size:12px">${esc(x.folder)}</span>` : "")}
    ${row("Memory", `${fmtNum(info.memory_mb)} MB in use <span class="muted">· limit ${fmtNum(x.memory_limit_mb)} MB (${esc(x.memory_limit_from)}) · machine ${fmtNum(x.memory_machine_mb)} MB</span>`)}
    ${row("Process", `pid ${esc(x.pid)}`)}
  </table></div>`;
}
// The last hour (a sample per 10 s) as sparklines, and the agent sessions connected now.
function spark(values, unit, color) {
  if (values.length < 2) return `<span class="muted">collecting…</span>`;
  const w = 220, h = 38, max = Math.max(...values, 1e-9), min = Math.min(...values, 0);
  const pts = values.map((v, i) => `${(i / (values.length - 1) * w).toFixed(1)},${(h - 2 - (v - min) / (max - min || 1) * (h - 4)).toFixed(1)}`).join(" ");
  const last = values[values.length - 1];
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="last hour"><polyline fill="none" style="stroke: ${color}" stroke-width="1.5" points="${pts}"/></svg>`
    + ` <b>${fmtNum(Math.round(last * 10) / 10)}${unit}</b> <span class="muted" style="font-size:12px">now · max ${fmtNum(Math.round(max * 10) / 10)}${unit}</span>`;
}
function activityCard(info) {
  const ser = info.series || [], ses = info.sessions || [];
  const col = (k) => ser.map((x) => x[k] || 0);
  const calls = ser.map((x) => (x.agent_calls || 0) + (x.ui_calls || 0));
  const slow = ser.reduce((n, x) => n + (x.slow_calls || 0), 0);
  const row = (k, v) => `<tr><th>${k}</th><td>${v}</td></tr>`;
  return `<div class="card"><h3>Last hour <span class="muted" style="font-size:12px;font-weight:normal">a sample every 10 seconds, kept in memory</span></h3><table class="props">
      ${row("Memory", spark(col("memory_mb"), " MB", "#60a5fa"))}
      ${row("CPU", spark(col("cpu"), "%", "#f59e0b"))}
      ${row("Calls / 10 s", spark(calls, "", "var(--logo)") + ` <span class="muted" style="font-size:12px">agents and Explorer · ${fmtNum(slow)} slower than 1 s</span>`)}
    </table></div>
    <div class="card"><h3>Agent sessions now</h3>${ses.length ? `<table class="list"><tr><th>Session</th><th>Agent</th><th>Connected</th><th>Calls</th><th>Last call</th><th>Open sandboxes it made</th></tr>
      ${ses.map((x) => `<tr><td>${esc(x.kind)} #${x.id}</td><td>${agentName(x)}</td><td class="muted">${esc(when(x.connected))}</td><td>${fmtNum(x.calls)}</td>`
        + `<td class="muted">${x.last_call ? `${esc(x.last_tool || "")}${x.last_model ? ` on ${esc(x.last_model)}` : ""}, ${esc(when(x.last_call))}` : "none yet"}</td>`
        + `<td>${x.sandboxes.length ? x.sandboxes.map((b) => esc((b.model ? b.model + ": " : "") + b.sandbox)).join(", ") : `<span class="muted">none</span>`}</td></tr>`).join("")}</table>`
      : `<p class="muted" style="margin:0">No agent is connected.</p>`}</div>`;
}
// The Engine view: what runs and waits now, and how long calls took. The server answers it without
// the model's lock, so it keeps moving while a call runs (server_info waits for that call).
const msText = (v) => v === null || v === undefined ? "–" : v < 10 ? `${v.toFixed(1)} ms` : v < 1000 ? `${Math.round(v)} ms` : `${(v / 1000).toFixed(1)} s`;
const agentName = (s) => (s.principal ? `<b>${esc(s.principal)}</b> <span class="muted" style="font-size:12px">${esc(s.client || "(not introduced)")}${s.version ? ` v${esc(s.version)}` : ""}</span>`
  : `${esc(s.client || "(not introduced)")}${s.version ? ` <span class="muted" style="font-size:12px">v${esc(s.version)}</span>` : ""}`);
function engineCard(x) {
  const s = x.sessions, spr = (d) => `${msText(d.p50)} <span class="muted">/ ${msText(d.p99)} / ${msText(d.max)}</span>`;
  const who = (c, id) => esc(c || (id ? `session #${id}` : "Explorer"));
  const age = (q) => q < 60 ? `${q} s` : q < 7200 ? `${Math.round(q / 60)} min` : `${Math.round(q / 3600)} h`;
  const now = x.running
    ? `<b>${esc(x.running.tool)}</b>${x.running.model ? ` on ${esc(x.running.model)}` : ""} for ${who(x.running.client, x.running.session)}, ${msText(x.running.ms)} so far`
    : `<span class="muted">nothing</span>`;
  return `<div class="card"><h3>Engine <span class="muted" style="font-size:12px;font-weight:normal">last ${age(x.window_s)}, at most 5 minutes; updated every 2 seconds</span></h3>
    <div class="stats"><div class="stat"><b>${fmtNum(x.calls_per_s)}</b>calls a second</div><div class="stat"><b>${x.busy_percent}%</b>busy</div>
      <div class="stat"><b${x.waiting ? ` class="error"` : ""}>${x.waiting}</b>waiting${x.longest_wait_ms ? `, longest ${msText(x.longest_wait_ms)}` : ""}</div>
      <div class="stat"><b>${fmtNum(s.total)}</b>agents connected<span class="muted">, most ${fmtNum(s.most)}</span></div>
      <div class="stat"><b>${fmtNum(s.active)}</b>active in the last 30 s${s.silent ? `<span class="muted">, ${fmtNum(s.silent)} silent over 10 min</span>` : ""}</div></div>
    <table class="props"><tr><th>Running now</th><td>${now}</td></tr>
      <tr><th>Waiting</th><td>${spr(x.wait_ms)} <span class="muted" style="font-size:12px">half / slowest 1% / slowest</span></td></tr>
      <tr><th>Working</th><td>${spr(x.work_ms)}</td></tr>
      <tr><th>Longest wait</th><td>${spark((x.series || []).map((y) => y.wait_max_ms || 0), " ms", "#f87171")}</td></tr>
      <tr><th>Agents</th><td>${spark((x.series || []).map((y) => y.agents || 0), "", "#60a5fa")}</td></tr></table>
    ${s.total ? "" : `<p class="muted">No agents connected${s.last_left_s != null ? `: the last one left ${age(s.last_left_s)} ago (${fmtNum(s.since_start)} since the server started)` : " since the server started"}.</p>`}
    ${x.tools.length ? `<table class="list"><tr><th>Tool</th><th>Calls</th><th>Time in all</th><th>Waiting</th><th>Working</th></tr>${x.tools.map((t) =>
      `<tr><td>${esc(t.tool)}</td><td>${fmtNum(t.calls)}</td><td>${t.total_s} s</td><td>${spr(t.wait_ms)}</td><td>${spr(t.work_ms)}</td></tr>`).join("")}</table>` : `<p class="muted">No calls in the last 5 minutes.</p>`}
    ${x.slow.length ? `<details><summary>Calls slower than 1 s (last ${x.slow.length})</summary><table class="list"><tr><th>When</th><th>Agent</th><th>Tool</th><th>Waited</th><th>Worked</th></tr>${x.slow.map((c) =>
      `<tr><td class="muted">${esc(when(c.t))}</td><td>${who(c.client, c.session)}</td><td>${esc(c.tool)}${c.model ? ` on ${esc(c.model)}` : ""}</td><td>${msText(c.wait_ms)}</td><td>${msText(c.work_ms)}</td></tr>`).join("")}</table></details>` : ""}
    ${s.shown.length ? `<details${s.total <= 20 ? " open" : ""}><summary>Agents, latest first${s.total > s.shown.length ? ` (${s.shown.length} of ${s.total})` : ""}</summary><table class="list"><tr><th>Session</th><th>Agent</th><th>Now</th><th>Calls</th><th>Quiet for</th><th>Last call</th></tr>${s.shown.map((y) =>
      `<tr><td>${esc(y.kind)} #${y.id}</td><td>${agentName(y)}</td><td>${y.now_tool ? `<b>${esc(y.now_tool)}</b>${y.now_model ? ` on ${esc(y.now_model)}` : ""}, ${msText(y.now_ms)}` : `<span class="muted">–</span>`}</td><td>${fmtNum(y.calls)}</td><td>${age(y.quiet_s)}</td><td class="muted">${esc(y.last_tool || "none yet")}${y.last_model ? ` on ${esc(y.last_model)}` : ""}</td></tr>`).join("")}</table></details>` : ""}</div>`;
}
function watchEngine(srv) {
  clearInterval(engineTimer);
  let asking = false;
  const ask = () => {
    const el = $("#engine");
    if (!el || state.node !== "server|" + srv.id) { clearInterval(engineTimer); return; }
    if (asking || document.hidden) return;
    asking = true;
    rpc(srv, "engine_info").then((x) => {
      const key = (d) => d.querySelector("summary").textContent.split(" ")[0]; // what the reader opened or closed stays so
      const was = Object.fromEntries([...el.querySelectorAll("details")].map((d) => [key(d), d.open]));
      el.innerHTML = engineCard(x);
      for (const d of el.querySelectorAll("details")) if (key(d) in was) d.open = was[key(d)];
    }, () => {}).finally(() => { asking = false; });
  };
  ask();
  engineTimer = setInterval(ask, 2000);
}
let engineTimer = null, activityTimer = null, logsTimer = null;
// The Logs tab: the server's log (server_log, the agents' tool too), newest first, without call
// arguments. Presets pick what to show; "Startup" lists this run's start step by step.
const LOG_PRESETS = {Problems: {level: "warn"}, Startup: {startup: true}, Commits: {kind: "commit"}, "Slow calls": {kind: "slow_call"},
                     Refused: {kind: "refused"}, Everything: {}};
const LOG_SHOWN = ["ts", "level", "kind", "run", "model"];
function logSummary(e) {
  const rest = Object.entries(e).filter(([k]) => !LOG_SHOWN.includes(k));
  // Seconds and megabytes to two places; lists of models by name.
  const text = (v) => typeof v === "number" ? String(Number.isInteger(v) ? v : Math.round(v * 100) / 100)
    : Array.isArray(v) ? (v.every((x) => x && typeof x === "object" && "name" in x) ? v.map((x) => x.name).join(", ") || "none" : v.join(", ") || "none")
    : typeof v === "object" && v !== null ? JSON.stringify(v) : String(v);
  return rest.map(([k, v]) => `${k.replace(/_/g, " ")}: ${text(v)}`).join(" · ");
}
function drawLogs(srv) {
  clearInterval(logsTimer);
  const f = state.logs = {preset: "Problems", model: "", limit: 200, auto: false, ...(state.logs || {})};
  const models = [...((srv.info || {}).models || []).map((m) => m.name), ...(((srv.info || {}).unavailable) || []).map((u) => u.name)];
  $("#pane").innerHTML = `<div class="card"><div class="row" style="gap:8px;flex-wrap:wrap">
      ${Object.keys(LOG_PRESETS).map((k) => `<button class="${k === f.preset ? "btn" : "btn2"}" data-preset="${esc(k)}">${esc(k)}</button>`).join("")}
      <select id="lg-model" class="tsearch" style="width:auto;margin:0" aria-label="Model"><option value="">every model</option>${models.map((m) => `<option${m === f.model ? " selected" : ""}>${esc(m)}</option>`).join("")}</select>
      <input id="lg-text" class="tsearch" style="max-width:220px;margin:0" placeholder="Search: words in the event" aria-label="Search the log" value="${esc(f.text || "")}">
      <label class="row" style="gap:4px;font-size:13px"><input type="checkbox" id="lg-auto"${f.auto ? " checked" : ""}> update every 5 s</label>
      <button class="btn2" id="lg-again">↻</button></div>
      <p class="muted" style="font-size:12px;margin:8px 0 0">Newest first${f.preset === "Startup" ? " (the start oldest first)" : ""}. Call arguments are never shown: they may hold other agents' data.
        Agents read the same log with the server_log tool.</p>
      <div id="lg-out" style="margin-top:10px"><p class="muted">Loading…</p></div></div>`;
  const load = async () => {
    const out = $("#lg-out");
    if (!out || state.node !== "server|" + srv.id || state.tab.server !== "Logs") { clearInterval(logsTimer); return; }
    try {
      const r = await rpc(srv, "server_log", {...LOG_PRESETS[f.preset], ...(f.model ? {model: f.model} : {}), ...(f.text ? {text: f.text} : {}), limit: f.limit});
      const lvl = (l) => `<span class="${l === "error" ? "error" : l === "warn" ? "warnword" : "muted"}">${esc(l)}</span>`;
      const at = (ts) => { const d = new Date(ts); return `${d.toLocaleDateString(timeLocale())} <b>${d.toLocaleTimeString(timeLocale())}</b>`; };
      const start = f.preset === "Startup" && r.events.length ? Date.parse(r.events[0].ts) : null;
      out.innerHTML = r.events.length ? `<table class="list logs"><tr><th>When</th>${start !== null ? "<th>After</th>" : ""}<th>Level</th><th>What</th><th>Model</th><th>Details</th></tr>${r.events.map((e) =>
        `<tr><td class="tsmall" style="white-space:nowrap">${at(e.ts)}</td>${start !== null ? `<td class="tsmall">${((Date.parse(e.ts) - start) / 1000).toFixed(1)} s</td>` : ""}`
        + `<td>${lvl(e.level)}</td><td>${esc(e.kind.replace(/_/g, " "))}</td><td>${esc(e.model || "")}</td>`
        + `<td class="logdetail" title="${esc(JSON.stringify(e, null, 1))}">${esc(logSummary(e).slice(0, 400))}</td></tr>`).join("")}</table>`
        + `<p class="muted" style="font-size:12px">${fmtNum(r.shown)} shown, from the last ${fmtNum(r.lines_read)} lines of ${esc(r.file)}.</p>`
        : `<p class="muted">Nothing ${f.preset === "Problems" ? "worse than info" : "of that kind"} in the log${f.model ? ` for ${esc(f.model)}` : ""}.</p>`;
    } catch (e) { out.innerHTML = fail(e); }
  };
  for (const b of $("#pane").querySelectorAll("[data-preset]")) b.onclick = () => { f.preset = b.dataset.preset; drawLogs(srv); };
  $("#lg-model").onchange = (ev) => { f.model = ev.target.value; load(); };
  let typing = null;
  $("#lg-text").oninput = (ev) => { clearTimeout(typing); typing = setTimeout(() => { f.text = ev.target.value.trim(); load(); }, 300); };
  $("#lg-again").onclick = load;
  $("#lg-auto").onchange = (ev) => { f.auto = ev.target.checked; clearInterval(logsTimer); if (f.auto) logsTimer = setInterval(load, 5000); };
  if (f.auto) logsTimer = setInterval(load, 5000);
  load();
}
// ----- Resources (docs/resources-design.md, step 1): memory by object -------------------------
// Cells and aggregates are measured (their stores' allocation sizes); the rest is estimated from
// lengths. The server's figure puts what the operating system counts beside the models' and
// calls the rest unassigned, never spread over objects.
const MEM_HEAD = `<h3>Resources: memory</h3>`;
const est = (measured) => measured === false ? ` <span class="tsmall" title="Estimated from lengths and capacities">est.</span>` : "";
const share = (b, total) => { const pc = total > 0 ? Math.max(0, Math.min(100, 100 * b / total)) : 0;
  return `<span class="membar" title="${pc.toFixed(1)}%"><span style="width:${pc.toFixed(1)}%"></span></span>`; };
const memNote = (r) => `<p class="muted" style="font-size:12px;margin:8px 0 0">Cells and aggregates are measured from their stores; parts marked est. are estimated.
  Counted ${r.age_seconds ? `${r.age_seconds} s ago` : "just now"}, in ${r.took_ms} ms. Not kept: a restart counts again.</p>`;
function memRows(rows, total) {
  return `<table class="list"><tr><th>Part</th><th style="text-align:right">Memory</th><th style="width:30%"></th></tr>${rows.filter((x) => x[1] > 0).sort((a, b) => b[1] - a[1])
    .map(([label, b, measured, go]) => `<tr><td>${go ? `<button class="crumb" data-go="${esc(go)}">${esc(label)}</button>` : esc(label)}</td><td style="text-align:right;white-space:nowrap">${esc(bytes(b))}${est(measured)}</td><td>${share(b, total)}</td></tr>`).join("")}</table>`;
}
function fillMemory(p, draw) {
  const ticket = drawn;
  rpc(serverById(p.sid), "memory_info", {model: p.model}).then((r) => {
    const el = $("#memory"); if (el && ticket === drawn) el.innerHTML = MEM_HEAD + draw(r) + memNote(r);
  }, (e) => { const el = $("#memory"); if (el && ticket === drawn) el.innerHTML = MEM_HEAD + fail(e); });
}
const memCard = `<div class="card" id="memory">${MEM_HEAD}<p class="muted" style="margin:0">Counting…</p></div>`;
function modelMemory(p, r) {
  const sum = (xs) => xs.reduce((a, x) => a + x.total_bytes, 0);
  const b = (x) => (x || {}).bytes || 0;
  const parts = [["Cubes: cells, aggregates, text, rules", sum(r.cubes), r.cubes.every((c) => c.text.bytes === 0 && c.rules.bytes === 0)],
    ["Dimensions: elements and attribute values", sum(r.dimensions), false], ["Change history (for reverts and drill-through)", b(r.history), false],
    ["Structure history and model document", b(r.structure_history) + b(r.document), false], ["Open sandboxes", sum(r.sandboxes), false],
    ["Spread patterns", b(r.spread_patterns), false], ["Results kept for safe retries", b(r.write_results), false], ["Cache of totals read", b(r.read_cache), false],
    ["Tool descriptions", b(r.tool_descriptions), false], ["Earlier model kept for open sandboxes", b(r.earlier_model_for_sandboxes), false],
    ["Deleted objects, kept for a revert", b(r.deleted_kept), r.deleted_kept && r.deleted_kept.measured]];
  const objects = [...r.cubes.map((c) => [`cube ${c.cube}`, c.total_bytes, c.text.bytes === 0 && c.rules.bytes === 0, `cube|${p.sid}|${p.model}|${c.cube}`]),
    ...r.dimensions.map((d) => [`dimension ${d.dimension}`, d.total_bytes, false, `dim|${p.sid}|${p.model}|${d.dimension}`]),
    ...r.sandboxes.map((s) => [`sandbox ${s.sandbox}`, s.total_bytes, false])].sort((x, y) => y[1] - x[1]).slice(0, 10);
  return `<div class="stats"><div class="stat"><b>${esc(bytes(r.total_bytes))}</b>this model</div><div class="stat"><b>${esc(bytes(r.measured_bytes))}</b>measured</div><div class="stat"><b>${esc(bytes(r.estimated_bytes))}</b>estimated</div></div>`
    + memRows(parts, r.total_bytes)
    + (objects.length ? `<p style="margin:12px 0 4px"><b>Largest objects</b></p>` + memRows(objects, r.total_bytes) : "");
}
function cubeMemory(c, r) {
  const x = r.cubes.find((y) => y.cube === c.name);
  if (!x) return `<p class="muted" style="margin:0">${c.kind === "attribute" ? "Attribute values count with their dimension." : "Not counted (a link or a deleted cube)."}</p>`;
  const per = x.leaf_cells ? x.cells.bytes / x.leaf_cells : 0;
  return memRows([[`Leaf cells: ${fmtNum(x.leaf_cells)}, inputs and rule results`, x.cells.bytes, true],
      [`Aggregates (${plural(x.aggregates, "kept total view")})`, x.aggregate_cells.bytes, true], [`Text cells (${fmtNum(x.text_cells)})`, x.text.bytes, false], ["Rules", x.rules.bytes, false]], x.total_bytes)
    + `<p class="muted" style="font-size:12px;margin:6px 0 0">${esc(bytes(x.total_bytes))} in all, ${(100 * x.total_bytes / Math.max(1, r.total_bytes)).toFixed(1)}% of the model${per ? `; ${per.toFixed(1)} bytes per leaf cell` : ""}.</p>`;
}
function dimMemory(dim, r) {
  const x = r.dimensions.find((y) => y.dimension === dim.name);
  if (!x) return `<p class="muted" style="margin:0">Not counted.</p>`;
  return memRows([["Elements: names, outlines, weights, indexes", x.structure.bytes, false], ["Attribute values", x.attribute_values.bytes, x.attribute_values.measured]], x.total_bytes)
    + `<p class="muted" style="font-size:12px;margin:6px 0 0">${esc(bytes(x.total_bytes))} in all, ${(100 * x.total_bytes / Math.max(1, r.total_bytes)).toFixed(1)}% of the model; about ${fmtNum(Math.round(x.total_bytes / Math.max(1, x.elements)))} bytes per element.</p>`;
}
function serverMemory(srv) {
  rpc(srv, "memory_info", {}).then((r) => {
    const el = $("#srv-memory"); if (!el) return;
    const rows = [...r.models.map((m) => [`model ${m.model}`, m.total_bytes, false, `model|${srv.id}|${m.model}`]),
      ["Text shared by all models", r.text_pool_bytes, false], ["Models deleted, kept open", r.deleted_models_bytes, false]];
    const un = r.unassigned_bytes;
    el.innerHTML = `<h3>Memory by model</h3><div class="stats"><div class="stat"><b>${esc(bytes(r.process_bytes))}</b>the server process</div><div class="stat"><b>${esc(bytes(r.accounted_bytes))}</b>accounted for</div>
        <div class="stat" title="What the process holds beyond the objects counted: memory freed but kept, working memory, the program itself"><b>${un < 0 ? "−" + esc(bytes(-un)) : esc(bytes(un))}</b>unassigned</div></div>`
      + memRows(rows, Math.max(r.process_bytes, r.accounted_bytes))
      + `<p class="muted" style="font-size:12px;margin:8px 0 0">The process figure is ${esc(r.process_counted_as)}. Unassigned is the process less what is accounted for, never spread over the objects; it is below zero when memory the system has compressed or swapped out is counted in the objects but not in the process.</p>`;
  }, (e) => { const el = $("#srv-memory"); if (el) el.innerHTML = `<h3>Memory by model</h3>` + fail(e); });
}
function drawServer(srv) {
  const info = srv.info, pane = $("#pane");
  const uptime = (s) => s < 120 ? `${s} s` : s < 7200 ? `${Math.round(s / 60)} min` : s < 172800 ? `${Math.round(s / 3600)} h` : `${Math.round(s / 86400)} days`;
  const unavailable = (info && info.unavailable) || [];
  pane.innerHTML = (info && info.safe ? `<div class="card safe-banner" role="status"><h3>Safe mode</h3><p style="margin:4px 0 10px">This server was started with <code>--safe</code>: every model is
      read only, nothing is written to the model folders, and links between models are not filled (link cubes show their last filled values, which may be older than their sources). Agents are told so; their writes are refused.
      Use it to look at models after a crash or a bad change.</p><button class="btn" id="restart-normal">Restart normally…</button></div>` : "")
    + (unavailable.length ? `<div class="card"><h3>Models not served <span class="muted" style="font-size:12px;font-weight:normal">${unavailable.some((u) => !u.left_out)
        ? "the other models are served as usual" : "left out when the server started"}</span></h3>
      <table class="list"><tr><th>Model</th><th>State</th><th>Why</th></tr>${unavailable.map((u) => `<tr><td><b>${esc(u.name)}</b><div class="tsmall">${esc(u.folder.replace(/^.*\/([^/]+\/[^/]+)$/, "…/$1"))}</div></td>`
        + `<td><span class="dot ${u.state === "opening" ? "opening" : u.left_out ? "" : "down"}" style="display:inline-block;margin-right:6px"></span>${awayText(u)}</td><td class="${u.state === "down" ? "error" : "muted"}">${esc(u.problem)}${u.state === "down" ? `<div><button class="btn2" data-reopen="${esc(u.name)}">Try again</button></div>` : ""}</td></tr>`).join("")}</table>
      ${unavailable.some((u) => u.state === "down") ? `<p class="muted" style="font-size:12px;margin-bottom:0">The <button class="crumb" id="see-log">Logs</button> tab has the details. Starting the server with <code>--safe</code> lets you look at the other models without changing anything; <code>niisa check</code> on the models folder says what is wrong, changing nothing.</p>` : ""}</div>` : "")
    + `<div class="card"><h3>Connection</h3><table class="props">
      <tr><th>Display name</th><td><b>${esc(serverName(srv))}</b> <button class="btn2" id="rename" style="min-height:28px;padding:2px 10px;margin-left:6px">Rename…</button>
        <div class="muted" style="font-size:12px">${info ? `The server calls itself “${esc(info.name)}” (niisa serve --name).` : ""} A name you give here is kept in this browser.</div>
        <div id="rename-box" class="row hidden" style="margin-top:6px"><input id="rename-input" class="tsearch" style="max-width:260px;margin:0" value="${esc(srv.alias || "")}" placeholder="${esc(info ? info.name : "")}" aria-label="Display name"><button class="btn" id="rename-save">Save</button></div></td></tr>
      <tr><th>Address</th><td>${esc(srv.url || location.origin)}</td></tr>
      <tr><th>Status</th><td><span class="dot ${srv.status}" style="display:inline-block;margin-right:6px"></span>${esc(srv.status)}${srv.error ? ` <span class="error">${esc(srv.error)}</span>` : ""}</td></tr>
      <tr><th>Token</th><td>${srv.token ? (srv.remember ? "remembered on this computer" : "kept for this visit only") : "none yet"}
        <div id="token-box" class="row" style="margin-top:6px"><input id="token-input" class="tsearch" type="password" style="max-width:320px;margin:0" placeholder="Paste a token, or the whole printed link" aria-label="Token"><button class="btn2" id="token-save">Use this token</button></div></td></tr>
    </table>
    <div class="row" style="margin-top:10px">${srv.status === "connected" ? `<button class="btn2" id="disconnect">Disconnect</button>` : `<button class="btn" id="connect">Connect</button>`}
      <button class="btn2" id="reconnect">Reconnect</button>${srv.id === "here" ? "" : `<button class="btn2" id="remove">Remove from this Explorer</button>`}</div></div>`
    + (info && srv.status === "connected" ? `<div class="stats"><div class="stat"><b>${info.models.length}</b>models</div><div class="stat"><b>${info.open_sandboxes}</b>open sandboxes</div>
        <div class="stat"><b>${uptime(info.uptime_seconds)}</b>uptime</div><div class="stat" title="Everything the server process uses (on macOS its physical footprint, as Activity Monitor shows it): every model, plus working memory and memory freed but kept, so more than the models' own figures add up to. Memory by model below splits it."><b>${fmtNum(info.memory_mb)} MB</b>memory</div></div>
      ${serverCard(info)}
      <div class="card" id="srv-sandboxes"><h3>Open sandboxes</h3><p class="muted" style="margin:0">Reading…</p></div>
      <div class="card" id="srv-memory"><h3>Memory by model</h3><p class="muted" style="margin:0">Counting…</p></div>
      <div id="engine"></div>
      <div id="activity">${activityCard(info)}</div>
      <div class="card" id="srv-models"><h3>Models</h3><table class="list"><tr><th>Model</th><th>Version</th><th>Cubes</th><th>Open sandboxes</th><th>Last commit</th><th>Commit log</th><th>Description</th><th></th></tr>
        ${info.models.map((m) => { const x = ((info.details || {}).models || []).find((y) => y.name === m.name) || {};
          return `<tr><td><button class="crumb" data-go="${esc(`model|${srv.id}|${m.name}`)}">${esc(m.name)}</button>${x.folder ? `<div class="tsmall" title="${esc(x.folder)}">${esc(x.folder.replace(/^.*\/([^/]+\/[^/]+)$/, "…/$1"))}</div>` : ""}</td><td>${versionLink(srv.id, m.name, m.version, esc(m.version))}</td><td>${m.cubes}</td>`
            + `<td>${m.open_sandboxes}${x.sandboxes && x.sandboxes.length ? ` <span class="tsmall">${esc(x.sandboxes.join(", "))}</span>` : ""}</td>`
            + `<td class="muted">${x.last_commit ? esc(when(x.last_commit)) : "none"}</td><td class="muted">${x.log_bytes !== undefined ? esc(bytes(x.log_bytes)) : ""}</td>`
            + `<td class="muted">${esc(m.description || "")}</td><td><button class="btn2" data-pkg="${esc(m.name)}" title="Download this model as one file to give to someone">⤓ Package…</button></td></tr>`; }).join("")}</table>
        <div class="row" style="margin-top:8px"><button class="btn2" id="reload">↻ Reload from disk…</button><button class="btn2" id="restart">⟳ Restart server…</button><button class="btn2" id="import-package">⤒ Import package…</button><span class="muted" style="font-size:12px">${esc(info.engine)}. Right-click a cube or dimension in the tree to export or import.</span></div></div>` : "");
  const on = (id, f) => { const el = $("#" + id); if (el) el.onclick = f; };
  clearInterval(activityTimer);
  if (info && srv.status === "connected") {
    watchEngine(srv);
    serverSandboxes(srv);
    serverMemory(srv);
    let asking = false; // a busy server may take longer than this to answer, and a browser asks few things at once
    activityTimer = setInterval(() => {
    if (!$("#activity") || state.node !== "server|" + srv.id) { clearInterval(activityTimer); return; }
    if (asking) return;
    asking = true;
    rpc(srv, "server_info", {}).then((fresh) => { srv.info = fresh; const el = $("#activity"); if (el) el.innerHTML = activityCard(fresh); }, () => {}).finally(() => { asking = false; });
    }, 10000);
  }
  // Connecting waits for the model's lock; the Engine view does not, so a busy server still shows.
  else if (srv.token && !srv.off) {
    pane.insertAdjacentHTML("beforeend", `<div id="engine"></div>`);
    watchEngine(srv);
  }
  on("rename", () => $("#rename-box").classList.toggle("hidden"));
  on("rename-save", () => { srv.alias = $("#rename-input").value.trim(); saveServers(); renderTree(); renderMain(); });
  on("token-save", () => { const t = tokenFrom($("#token-input").value); if (!t) return; srv.token = t; if (srv.id === "here") { visit.set("token.here", t); if (srv.remember) store.set("token.here", t); } saveServers(); connect(srv); });
  on("connect", () => connect(srv));
  on("reload", () => reloadDialog(srv));
  on("import-package", () => packageImportDialog(srv));
  const models = $("#srv-models");
  if (models) models.addEventListener("click", (ev) => { const b = ev.target.closest("[data-pkg]"); if (b) packageDialog(srv, b.dataset.pkg); });
  on("restart", () => restartDialog(srv));
  on("restart-normal", () => restartDialog(srv, true));
  on("see-log", () => { state.tab.server = "Logs"; state.logs = {...(state.logs || {}), preset: "Problems"}; renderMain(); });
  on("reconnect", () => { srv.tries = 0; connect(srv); });
  on("disconnect", () => disconnect(srv));
  on("remove", () => {
    const b = $("#remove");
    if (b.dataset.sure) { servers = servers.filter((s) => s !== srv); saveServers(); go("server|here"); return; }
    b.dataset.sure = "1"; b.textContent = "Click again to remove";
  });
}
const tokenFrom = (text) => { const t = text.trim(); const m = t.match(/[?&]token=([^&#\s]+)/); return m ? m[1] : t; };

function addServerDialog() {
  const box = modal(`<h2>Add a server</h2><p class="muted" style="margin:0 0 14px">A Niisa server on this computer or a remote one. The server prints its address and token when it starts.</p>
    <div class="field"><label for="as-name">Display name</label><input id="as-name" placeholder="Production"></div>
    <div class="field"><label for="as-addr">Address</label><input id="as-addr" placeholder="https://host:8765 or 127.0.0.1:8766"></div>
    <div class="field"><label for="as-token">Token</label><input id="as-token" type="password" placeholder="Paste the token, or the whole printed link"></div>
    <label class="row" style="margin:4px 0 14px;font-size:13px"><input type="checkbox" id="as-remember" checked> Remember on this computer</label>
    <div id="as-error"></div><div class="row"><button class="btn" id="as-go">Connect</button><button class="btn2" id="as-cancel">Cancel</button></div>
    <p class="muted" style="font-size:12px;margin:14px 0 0">The server must allow this Explorer: start it with --ui-allow-origin ${esc(location.origin)}. A remote server should use https.</p>`);
  $("#as-cancel", box).onclick = closeModal;
  $("#as-addr", box).oninput = (ev) => { const m = ev.target.value.match(/[?&]token=([^&#\s]+)/); if (m) $("#as-token", box).value = m[1]; };
  $("#as-go", box).onclick = async () => {
    let addr = $("#as-addr", box).value.trim().replace(/[?#].*$/, "").replace(/\/+$/, "");
    if (!addr) return;
    if (!/^https?:\/\//.test(addr)) addr = "http://" + addr;
    const srv = {id: "s" + Date.now().toString(36), url: addr, alias: $("#as-name", box).value.trim(), token: tokenFrom($("#as-token", box).value),
                 remember: $("#as-remember", box).checked, status: "disconnected"};
    $("#as-error", box).innerHTML = `<p class="muted">Connecting…</p>`;
    try {
      srv.info = await rpc(srv, "server_info");
      srv.status = "connected";
      servers.push(srv); saveServers(); closeModal();
      state.open["server|" + srv.id] = true;
      go("server|" + srv.id);
    } catch (e) { $("#as-error", box).innerHTML = fail(e); }
  };
}

// ----- model ----------------------------------------------------------------------------------
const versionOf = (srv, model) => ((srv.info && srv.info.models.find((m) => m.name === model)) || {}).version ?? "?";
// The version is the model's count of commits; everywhere it shows, it opens the Activity tab, which lists them.
const VERSION_TIP = "Every commit adds one to the model's version: a write, a load, a structure change or an undo. Activity lists each commit by its version; a commit can be undone from there.";
const versionLink = (sid, model, v, label) => `<button class="crumb vlink" data-go="${esc(`model|${sid}|${model}`)}" data-tabto="Activity" title="${esc(VERSION_TIP)}">${label || `version ${esc(v)}`} ›</button>`;
const cubeRefs = (text) => [...new Set([...text.matchAll(/(#?[A-Za-z_][\w .-]*?)\s*!\s*\[/g)].map((m) => m[1].trim()))];
// Every cell reference in a rule's expression, spelt out: which cube it reads, the element named
// for each dimension, and the dimensions it leaves to the cell being calculated (or the cube's
// default), plus, for a link, the other model's cube and the elements its pins fix.
function refDetails(rule, d, c) {
  const skipQuoted = (t, i) => { if (t[i] !== '"') return i; const j = t.indexOf('"', i + 1); return j < 0 ? t.length : j; };
  const close = (t, i) => { // index of the ] that closes the [ at i
    let depth = 0;
    for (let k = i; k < t.length; k++) {
      k = skipQuoted(t, k);
      if (t[k] === "[" || t[k] === "(") depth++;
      else if ((t[k] === "]" || t[k] === ")") && --depth === 0) return k;
    }
    return t.length;
  };
  const split = (t) => { // top-level commas
    const out = []; let depth = 0, from = 0;
    for (let k = 0; k < t.length; k++) {
      k = skipQuoted(t, k);
      if (t[k] === "(" || t[k] === "[" || t[k] === "{") depth++;
      else if (t[k] === ")" || t[k] === "]" || t[k] === "}") depth--;
      else if (t[k] === "," && !depth) { out.push(t.slice(from, k).trim()); from = k + 1; }
    }
    out.push(t.slice(from).trim());
    return out.filter(Boolean);
  };
  const t0 = rule.indexOf("[");
  if (t0 < 0) return [];
  const eq = rule.indexOf("=", close(rule, t0));
  if (eq < 0) return [];
  const expr = rule.slice(eq + 1), out = [];
  for (let k = 0; k < expr.length; k++) {
    k = skipQuoted(expr, k);
    if (expr[k] !== "[") continue;
    const end = close(expr, k);
    const m = expr.slice(0, k).match(/(#?[A-Za-z_][\w .-]*?)\s*!\s*$/);
    const name = m ? m[1].trim() : c.name, cube = d.cubes.find((x) => x.name === name);
    const named = {}, bare = [];
    for (const part of split(expr.slice(k + 1, end))) {
      const at = part.search(/:(?![^(]*\))/);
      const dim = at > 0 ? part.slice(0, at).trim().replace(/^"|"$/g, "") : null;
      if (dim && cube && cube.dimensions.includes(dim)) named[dim] = part.slice(at + 1).trim(); else bare.push(part);
    }
    const dims = cube ? cube.dimensions : [];
    const rest = dims.filter((x) => !(x in named) && !bare.length);
    const fromCell = rest.filter((x) => c.dimensions.includes(x)), deflt = rest.filter((x) => !c.dimensions.includes(x));
    const parts = [...Object.entries(named).map(([x, e]) => `${x}: ${e}`), ...bare];
    let text = `${m ? name : "this cube"}${parts.length ? " at " + parts.join(", ") : ""}`;
    if (fromCell.length) text += `; ${fromCell.join(", ")} from the cell`;
    if (deflt.length) text += `; ${deflt.join(", ")} at ${deflt.length > 1 ? "their" : "its"} default`;
    if (bare.length) text += "; the other dimensions from the cell";
    if (cube && cube.kind === "link" && cube.link) {
      const pins = Object.entries(cube.link.pins || {}).map(([x, e]) => `${x}: ${e}`);
      text += ` · a link from ${cube.of.replace("::", " › ")}${pins.length ? " at " + pins.join(", ") : ""}`;
    }
    out.push({ref: (m ? m[0].replace(/\s*$/, "") : "") + expr.slice(k, end + 1), text});
    k = end;
  }
  const seen = new Set();
  return out.filter((x) => !seen.has(x.ref) && seen.add(x.ref));
}
function drawModelOverview(d, p) {
  const cubes = userCubes(d), links = cubes.filter((c) => c.kind === "link");
  const feeds = [];
  for (const c of d.cubes) for (const r of c.rules) for (const ref of cubeRefs(r)) if (!ref.startsWith("#_")) feeds.push([ref, c.name, (r.match(/^\s*rule\s+(\S+)/) || [])[1] || "rule"]);
  for (const l of links) feeds.push([l.of, l.name, "link"]);
  $("#pane").innerHTML = `<div class="stats"><button class="stat statlink" data-go="${esc(`model|${p.sid}|${p.model}`)}" data-tabto="Activity" title="${esc(VERSION_TIP)}"><b>${versionOf(serverById(p.sid), p.model)}</b>version: see its commits ›</button><div class="stat"><b>${cubes.length}</b>cubes</div>
      <div class="stat"><b>${userDims(d).length}</b>dimensions</div><div class="stat"><b>${links.length}</b>links</div></div>
    <div class="card"><h3>Properties</h3><table class="props"><tr class="desc"><th>Description</th><td id="desc-edit"></td></tr>
      <tr><th>Settings</th><td>${esc(Object.entries(d.settings || {}).map(([k, v]) => `${k} ${v}`).join(" · "))}</td></tr></table></div>${memCard}
    <div class="card"><h3>How the cubes feed each other</h3>${feeds.length ? `<table class="list"><tr><th>From</th><th>Into</th><th>By</th></tr>${feeds.map(([a, b, by]) =>
      `<tr><td>${esc(a)}</td><td><button class="crumb" data-go="${esc(`cube|${p.sid}|${p.model}|${b}`)}">${esc(b)}</button></td><td class="muted">${esc(by)}</td></tr>`).join("")}</table>` : `<p class="muted">No rule reads another cube.</p>`}</div>`;
  editDescription(p, {}, "this model", d.description || "");
  fillMemory(p, (r) => modelMemory(p, r));
}
function drawLinks(d, p) {
  const links = d.cubes.filter((c) => c.kind === "link" && c.link);
  if (!links.length) { $("#pane").innerHTML = `<div class="card"><p class="muted" style="margin:0">This model has no links to other models.</p></div>`; return; }
  $("#pane").innerHTML = links.map((l) => {
    const readers = [];
    for (const c of d.cubes) c.rules.forEach((r, i) => { if (cubeRefs(r).includes(l.name)) readers.push([c.name, i + 1, r]); });
    return `<div class="card"><h3><button class="crumb" data-go="${esc(`cube|${p.sid}|${p.model}|${l.name}`)}" style="font-weight:700">${esc(l.name)}</button> holds ${esc(l.of)}${Object.keys(l.link.pins).length ? ` at ${esc(Object.entries(l.link.pins).map(([k, v]) => `${k}: ${v}`).join(", "))}` : ""}</h3>
      <table class="list"><tr><th>This model's dimension</th><th>takes its element from</th></tr>${Object.entries(l.link.map).map(([t, m]) => `<tr><td>${esc(t)}</td><td>${esc(m.dimension)}${m.attribute ? `, attribute ${esc(m.attribute)}` : " (same names)"}</td></tr>`).join("")}</table>
      <p class="muted" style="font-size:12px">Source dimensions neither mapped nor pinned are summed. Filled from the source's commits; open sandboxes keep their values until refreshed. <button class="crumb" data-go="${esc(`cube|${p.sid}|${p.model}|${l.name}`)}">See the map of every cell →</button></p>
      <p style="margin:10px 0 4px"><b>Rules that read it</b></p>${readers.length ? readers.map(([cn, n, r]) => `<div class="rule" style="border-top:0"><span class="rnum">${n}</span><div style="min-width:0;flex:1"><div class="code">${highlight(r)}</div><div class="rreads">${esc(cn)}, rule ${n} · <button class="crumb" data-go="${esc(`cube|${p.sid}|${p.model}|${cn}`)}">open ${esc(cn)}</button></div></div></div>`).join("") : `<p class="muted">No rule reads it yet.</p>`}</div>`;
  }).join("");
}
// ----- Security (docs/security-model.md): who may read and write what in this model -------------
// Read only, like the rest of the Explorer: grants and rights rules are given by agents
// (save_grant, save_rights, in a sandbox) and the command line. The view as a role is check_rights.
async function drawSecurity(d, p) {
  const srv = serverById(p.sid), pane = $("#pane");
  pane.innerHTML = `<p class="muted">Reading…</p>`;
  let doc, access;
  try {
    [doc, access] = await Promise.all([rpc(srv, "describe_model", {model: p.model, document: true}).then((r) => r.document || {}), rpc(srv, "access_info").catch(() => null)]);
  } catch (e) { if ($("#pane") === pane) pane.innerHTML = `<div class="card">${fail(e)}</div>`; return; }
  if ($("#pane") !== pane) return;
  const right = (r) => `<span class="rightbadge r-${esc(r)}">${esc(r)}</span>`;
  const dims = (doc.dimensions || []).filter((x) => !String(x.name).startsWith("#"));
  const rules = d.rights || [];
  const deciders = (r) => ((doc.rights || []).find((x) => x.role === r.role && x.cube === r.cube && JSON.stringify(x.slice || {}) === JSON.stringify(r.slice || {})) || {}).deciders || [];
  const target = (g) => g.element ? esc(g.element) : g.subset ? `subset ${esc(g.subset)}` : g.attribute ? `attribute ${esc(g.attribute)}` : `<i>the dimension itself</i>`;
  const store = access && access.access && access.access.roles ? Object.keys(access.access.roles) : [];
  const named = new Set([...dims.flatMap((x) => (x.grants || []).map((g) => g.role)), ...rules.map((r) => r.role)]);
  const roles = [...new Set([...named, ...store.filter((r) => r !== "server-admin")])].sort((a, b) => a.localeCompare(b, undefined, {sensitivity: "base"}));
  const granted = dims.filter((x) => (x.grants || []).length);
  const how = `<p class="muted" style="font-size:12px;margin:8px 0 0">Read only. Agents change grants with <code>save_grant</code> and rights rules with <code>save_rights</code>, in a sandbox; model admins and server admins see everything. How rights combine: a cell's right is each role's lowest over the dimensions (and its rights rules), then the highest across the caller's roles.</p>`;
  const grantsCard = `<div class="card"><h3>Grants</h3>${granted.length ? granted.map((x) => `<p style="margin:10px 0 4px"><button class="crumb" data-go="${esc(`dim|${p.sid}|${p.model}|${x.name}`)}" style="font-weight:700">${esc(x.name)}</button> <span class="muted">${plural(x.grants.length, "grant")}</span></p>
      <table class="list"><tr><th>Role</th><th>On</th><th>Right</th></tr>${x.grants.slice().sort((a, b) => a.role.localeCompare(b.role)).map((g) => `<tr><td><b>${esc(g.role)}</b></td><td>${target(g)}</td><td>${right(g.right)}</td></tr>`).join("")}</table>`).join("")
    : `<p class="muted" style="margin:0">No dimension of this model has grants, so every role with read on the model reads all its elements.</p>`}
    <p class="muted" style="font-size:12px;margin:8px 0 0">A role with no grant in a dimension is not limited by it. Once it has one, an element no grant reaches is hidden from it; a grant on a total covers what is under it.</p></div>`;
  const rulesCard = `<div class="card"><h3>Rights rules</h3>${rules.length ? `<table class="list"><tr><th>Role</th><th>Cube</th><th>Slice</th><th>Rule</th><th>Varies over</th><th>Deciders</th></tr>${rules.map((r) => `<tr><td><b>${esc(r.role)}</b></td><td><button class="crumb" data-go="${esc(`cube|${p.sid}|${p.model}|${r.cube}`)}">${esc(r.cube)}</button></td>
      <td>${r.slice && Object.keys(r.slice).length ? esc(Object.entries(r.slice).map(([k, v]) => `${k}: ${v}`).join(", ")) : `<span class="muted">whole cube</span>`}</td><td><div class="code">${highlight(r.rule)}</div></td>
      <td>${(r.varies_over || []).length ? esc(r.varies_over.join(", ")) : `<span class="muted">nothing</span>`}</td><td>${deciders(r).length ? esc(deciders(r).join(", ")) : `<span class="muted">model admins</span>`}</td></tr>`).join("")}</table>
      <p class="muted" style="font-size:12px;margin:8px 0 0">A rights rule only lowers a role's right, worked out from committed values. Only its deciders and model admins may write the cells it reads.</p>`
    : `<p class="muted" style="margin:0">This model has no rights rules.</p>`}</div>`;
  const viewCard = `<div class="card"><h3>View as a role</h3>${roles.length && dims.length ? `<div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
      <label>Role <select id="sec-role">${roles.map((r) => `<option>${esc(r)}</option>`).join("")}</select></label>
      <label>Dimension <select id="sec-dim">${dims.map((x) => `<option${(x.grants || []).length ? "" : ` class="muted"`}>${esc(x.name)}</option>`).join("")}</select></label></div><div id="sec-view" style="margin-top:10px"></div>`
    : `<p class="muted" style="margin:0">${roles.length ? "This model has no dimensions." : "No role is named in this model's grants or rights rules, and the server's access store has none."}</p>`}</div>`;
  const off = access && access.folder && !access.store
    ? `<div class="card offbanner"><h3>Access control is off</h3><p style="margin:0">This server has no access store, so none of the grants and rights rules below are applied: every session has every right. Turn it on in the server's Access tab.</p></div>` : "";
  pane.innerHTML = off + grantsCard + rulesCard + viewCard + how;
  const sel = (id) => pane.querySelector("#" + id);
  if (!sel("sec-role")) return;
  const first = granted.length ? granted[0].name : dims[0].name;
  sel("sec-dim").value = first;
  const firstRole = roles.find((r) => named.has(r));
  if (firstRole) sel("sec-role").value = firstRole; // a role this model's grants or rights rules name
  const view = async () => {
    const role = sel("sec-role").value, dim = sel("sec-dim").value, out = sel("sec-view");
    out.innerHTML = `<p class="muted">Working it out…</p>`;
    try {
      // The top level and, while there is room, the level under each total: up to 200 elements.
      const top = (await rpc(srv, "dimension_children", {model: p.model, dimension: dim, limit: 200})).elements || [];
      const rows = [];
      for (const e of top) {
        rows.push({name: e.name, depth: 0});
        if (e.children && rows.length + e.children <= 200) {
          for (const k of (await rpc(srv, "dimension_children", {model: p.model, dimension: dim, parent: e.name, limit: 200})).elements || []) rows.push({name: k.name, depth: 1});
        }
        if (rows.length >= 200) break;
      }
      const names = [...new Set(rows.map((x) => x.name))];
      const depth = Object.fromEntries(rows.map((x) => [x.name, x.depth]));
      const r = await rpc(srv, "check_rights", {model: p.model, dimension: dim, roles: [role], ...(names.length ? {elements: names} : {})});
      if (sel("sec-view") !== out) return;
      const one = (r.roles || [])[0] || {};
      const rules = (d.rights || []).filter((x) => x.role.toLowerCase() === role.toLowerCase());
      const ruleNote = rules.length ? `<p class="muted" style="font-size:12px">${esc(role)} also has ${plural(rules.length, "rights rule")} (${esc(rules.map((x) => x.cube).join(", "))}), which can lower its right on single cells; they are not shown here.</p>` : "";
      if (!one.limited) { out.innerHTML = `<p style="margin:0"><b>${esc(role)}</b> has no grant in ${esc(dim)}, so ${esc(dim)} does not limit it: it reads and writes every element, as far as its model and cube rights allow.</p>${ruleNote}`; return; }
      const c = one.counts || {};
      out.innerHTML = `<p style="margin:0 0 8px"><b>${esc(role)}</b> in ${esc(dim)}: ${["write", "read", "none"].map((k) => `${right(k)} ${(c[k] || 0).toLocaleString()}`).join(" · ")} ${["write", "read", "none"].some((k) => k in c) ? "elements" : ""}</p>
        <table class="list"><tr><th>Element</th><th>Right</th><th>Decided by</th></tr>${(one.elements || []).map((e) => `<tr class="r-row-${esc(e.right)}"><td style="padding-left:${8 + 16 * (depth[e.element] || 0)}px">${esc(e.element)}</td><td>${right(e.right)}</td><td>${e.grant ? (e.grant.element ? `grant on ${esc(e.grant.element)}` : e.grant.subset ? `grant on subset ${esc(e.grant.subset)}` : "grant on the dimension") + (e.inherited_from ? `, through ${esc(e.inherited_from)}` : "") : `<span class="muted">no grant reaches it</span>`}</td></tr>`).join("")}</table>
        <p class="muted" style="font-size:12px">${names.length >= 200 ? "The first 200 elements from the top" : "The top level and the level under it"}; an element further down takes the right of its nearest granted total unless a grant names it. <code>check_rights</code> gives any element.</p>${ruleNote}`;
    } catch (e) { if (sel("sec-view") === out) out.innerHTML = fail(e); }
  };
  // The grid shaded by the role's right on each cell of a cube (rights_grid): its grants, its
  // rights rules and its right on the cube, as the engine applies them to that role's calls.
  const cubes = (doc.cubes || []).filter((c) => !String(c.name).startsWith("#"));
  const gridCard = document.createElement("div");
  gridCard.className = "card";
  gridCard.innerHTML = `<h3>Grid as a role</h3>${cubes.length ? `<div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
      <label>Cube <select id="sec-cube">${cubes.map((c) => `<option>${esc(c.name)}</option>`).join("")}</select></label>
      <label>Rows <select id="sec-rows"></select></label><label>Columns <select id="sec-cols"></select></label></div><div id="sec-grid" style="margin-top:10px;overflow:auto"></div>`
    : `<p class="muted" style="margin:0">This model has no cubes.</p>`}`;
  pane.insertBefore(gridCard, pane.lastElementChild);
  const levelName = ["no access", "read only", "write"];
  // An axis: the top level and, while there is room, the level under each total.
  const axisOf = async (dim, room) => {
    const out = [];
    for (const e of (await rpc(srv, "dimension_children", {model: p.model, dimension: dim, limit: room})).elements || []) {
      out.push({name: e.name, depth: 0});
      if (e.children && out.length + e.children <= room) {
        for (const k of (await rpc(srv, "dimension_children", {model: p.model, dimension: dim, parent: e.name, limit: room})).elements || []) out.push({name: k.name, depth: 1});
      }
      if (out.length >= room) break;
    }
    return out.slice(0, room);
  };
  const dimsOf = () => ((cubes.find((c) => c.name === sel("sec-cube").value) || {}).dimensions || []).map((x) => typeof x === "string" ? x : x.name);
  const pickAxes = () => {
    const ds = dimsOf(), cur = sel("sec-dim").value;
    const rows = ds.includes(cur) ? cur : ds[0], cols = ds.find((x) => x !== rows) || "";
    sel("sec-rows").innerHTML = ds.map((x) => `<option${x === rows ? " selected" : ""}>${esc(x)}</option>`).join("");
    sel("sec-cols").innerHTML = ds.map((x) => `<option${x === cols ? " selected" : ""}>${esc(x)}</option>`).join("");
  };
  const grid = async () => {
    const out = sel("sec-grid"), role = sel("sec-role").value, cube = sel("sec-cube").value, rd = sel("sec-rows").value, cd = sel("sec-cols").value;
    if (!out) return;
    if (!rd || !cd || rd === cd) { out.innerHTML = `<p class="muted" style="margin:0">Pick two different dimensions for the rows and columns.</p>`; return; }
    out.innerHTML = `<p class="muted">Working it out…</p>`;
    try {
      const [rows, cols] = await Promise.all([axisOf(rd, 60), axisOf(cd, 24)]);
      const g = await rpc(srv, "rights_grid", {model: p.model, cube, role, rows: {dimension: rd, elements: rows.map((x) => x.name)}, columns: {dimension: cd, elements: cols.map((x) => x.name)}});
      if (sel("sec-grid") !== out) return;
      const depth = Object.fromEntries(rows.map((x) => [x.name, x.depth])), cdepth = Object.fromEntries(cols.map((x) => [x.name, x.depth]));
      const fixed = Object.entries(g.slice || {});
      out.innerHTML = `<p class="muted" style="font-size:12px;margin:0 0 6px"><span class="rkey" style="margin-left:0;background:color-mix(in srgb, var(--accent) 45%, var(--card))"></span>write
          <span class="rkey" style="background:color-mix(in srgb, var(--muted) 30%, var(--card))"></span>read only
          <span class="rkey" style="background:color-mix(in srgb, var(--error) 22%, var(--card))"></span>no access${fixed.length ? ` · at ${esc(fixed.map(([k, v]) => `${k}: ${v}`).join(", "))}` : ""}</p>
        <table class="rgrid"><tr><th></th>${g.columns.elements.map((c) => `<th style="${cdepth[c] ? "font-weight:400" : ""}">${esc(c)}</th>`).join("")}</tr>${g.rows.elements.map((r, i) =>
          `<tr><th style="padding-left:${8 + 14 * (depth[r] || 0)}px;${depth[r] ? "font-weight:400" : ""}">${esc(r)}</th>${g.levels[i].map((lv, j) =>
            `<td class="c l${lv}" title="${esc(role)}: ${levelName[lv]} on ${esc(r)}, ${esc(g.columns.elements[j])}"></td>`).join("")}</tr>`).join("")}</table>
        <p class="muted" style="font-size:12px">${esc(role)}'s right on each cell, as the server gives it to that role's calls: its grants in every dimension, its rights rules and its right on the cube. The top level of each dimension and the level under it (up to 60 rows and 24 columns); the other dimensions at the element named above.</p>`;
    } catch (e) { if (sel("sec-grid") === out) out.innerHTML = fail(e); }
  };
  if (sel("sec-cube")) {
    pickAxes();
    sel("sec-cube").onchange = () => { pickAxes(); grid(); };
    sel("sec-rows").onchange = grid; sel("sec-cols").onchange = grid;
  }
  sel("sec-role").onchange = () => { view(); grid(); }; sel("sec-dim").onchange = view;
  view();
  grid();
}
// ----- Map (roadmap 0.2 item 6): every model on this server, and how the numbers flow between them --
// Read only, drawn from the live models each time: a model is an island, its cubes are blocks on it
// (a block's height is its number of rules), a link is a track running the way the numbers flow. A
// model's square grows with the memory it holds, on a compressed scale. Only what the describe
// calls return is drawn, so a caller sees only the models and links it may read.
// A colour per model, the same in every light theme: none in the green family the themes recolour.
const MAP_HUES = {dark: ["#6ea8ff", "#ff8f70", "#f2c14e", "#b79cff", "#3fd0d4", "#f58ac0", "#d1a77c", "#d8dbe0"], light: ["#2f6fe0", "#d9532c", "#c08a00", "#7a55d6", "#0f8f96", "#c93d86", "#8a5a2b", "#6b6f75"], grey: ["#3a3a3a", "#6c6c6c", "#8a8a8a", "#555555", "#7b7b7b", "#999999", "#616161", "#a6a6a6"]};
const mapState = {sel: null, scene: null, key: "", side: store.get("mapSide", true)}; // side: the details panel shown
const mapMix = (a, b, t) => "#" + [1, 3, 5].map((i) => Math.round(parseInt(a.slice(i, i + 2), 16) * (1 - t) + parseInt(b.slice(i, i + 2), 16) * t).toString(16).padStart(2, "0")).join("");
const mapBytes = (b) => b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : b >= 1e6 ? (b >= 1e7 ? Math.round(b / 1e6) : (b / 1e6).toFixed(1)) + " MB" : Math.round(b / 1e3) + " KB";
function mapTheme() {
  const css = getComputedStyle(document.documentElement), v = (n, d) => { const x = css.getPropertyValue(n).trim(); return /^#[0-9a-f]{6}$/i.test(x) ? x : d; };
  const name = document.documentElement.dataset.theme || "green", dark = name === "dark";
  // The page's own theme colours (ui.css); the fallbacks are greys, only for a variable not set.
  return {name, dark, grey: name === "monochrome", ground: v("--ground", "#f8f8f8"), card: v("--card", "#ffffff"), ink: v("--ink", "#212121"), muted: v("--muted", "#5e5e5e"), line: v("--line", "#e4e4e4"),
          soft: v("--soft", "#f3f3f3"), deep: v("--deep", "#484848"), accent: v("--accent", "#8e8e8e"), pale: v("--pale", "#f4f4f4"), cut: dark ? v("--bar", "#111111") : "#ffffff",
          onAccent: v("--on-accent", "#111111"), ribop: dark ? 0.24 : 0.3, gridop: dark ? 0.09 : 0.1};
}
// What each model holds, from describe_model and memory_info.
async function mapData(srv) {
  const info = await rpc(srv, "server_info");
  const listed = (info.models || []).filter((m) => !m.status || m.status === "ready" || m.status === "open");
  const [ds, mem] = await Promise.all([Promise.all(listed.map((m) => described(srv.id, m.name).catch(() => null))), rpc(srv, "memory_info", {}).catch(() => null)]);
  const bytes = {}, D = {};
  ((mem || {}).models || []).forEach((m) => { bytes[m.model] = m.total_bytes; });
  listed.forEach((m, i) => {
    const d = ds[i];
    if (!d) return;
    const cubes = d.cubes.filter((c) => c.kind === "model").map((c) => ({n: c.name, d: c.description || "", rules: (c.rules || []).map((r) => {
      const n = (r.match(/^\s*rule\s+(\S+)/) || [])[1] || "";
      return {n, d: (c.rule_descriptions || {})[n] || "", t: r, r: cubeRefs(r)};
    })}));
    const links = d.cubes.filter((c) => c.kind === "link" && c.of).map((c) => { const [from, cube] = String(c.of).split("::"); return {n: c.name, m: from, c: cube || ""}; });
    D[m.name] = {d: (m.description || d.description || "").trim(), cubes, links};
  });
  return {D, bytes, ids: Object.keys(D)};
}
const mapMany = (n, w) => fmtNum(n) + " " + w + (n === 1 ? "" : "s");
const mapRuleCount = (D, m) => D[m].cubes.reduce((a, c) => a + c.rules.length, 0);
const mapLinkRules = (D, m, names) => D[m].cubes.flatMap((c) => c.rules.filter((r) => r.r.some((x) => names.includes(x))));
// Inside one model (roadmap 0.2 item 8): its cubes as the islands, each a single block, with the
// models it reads and feeds around them. A track is a rule reading another cube, a link bringing a
// model's numbers in, or another model's link reading a cube out. kind says what each island is.
function mapInside({D}, model) {
  const M = D[model], out = {}, kind = {}, ids = [], open = {};
  if (!M) return {D: out, bytes: {}, ids, inside: {model, kind, open}};
  const cubes = new Set(M.cubes.map((c) => c.n)), linkOf = Object.fromEntries(M.links.map((l) => [l.n, l]));
  const add = (id, v, k, to) => { if (!out[id]) { out[id] = v; kind[id] = k; open[id] = to; ids.push(id); } return out[id]; };
  const other = (m) => { const id = cubes.has(m) ? m + " (model)" : m; return D[m] ? add(id, {d: D[m].d, cubes: D[m].cubes, links: []}, "model", `model|@|${m}`) && id : null; };
  M.cubes.forEach((c) => add(c.n, {d: c.d, cubes: [c], links: []}, "cube", `cube|@|${model}|${c.n}`));
  M.cubes.forEach((c) => {
    const reads = [...new Set(c.rules.flatMap((r) => r.r))];
    reads.forEach((y) => {
      if (cubes.has(y) && y !== c.n) out[c.n].links.push({n: y, m: y, c: y, rule: true});
      else if (linkOf[y]) { const from = other(linkOf[y].m); out[c.n].links.push({n: y, m: from || linkOf[y].m, c: linkOf[y].c}); }
    });
  });
  Object.keys(D).filter((m) => m !== model).forEach((m) => D[m].links.filter((l) => l.m === model && cubes.has(l.c)).forEach((l) => {
    const id = other(m);
    out[id].links.push({n: l.n, m: l.c, c: l.c});
  }));
  return {D: out, bytes: {}, ids, inside: {model, kind, open}};
}
function mapGraph({D, bytes, ids}) {
  const nodes = {}, edges = [], least = Math.min(...ids.map((m) => bytes[m] || Infinity));
  ids.forEach((m) => {
    const b = bytes[m];
    nodes[m] = {name: m, m, layers: D[m].cubes.length ? D[m].cubes.map((c) => Math.min(c.rules.length, 60)) : [0], unit: 4.2, bytes: b,
                w: b && isFinite(least) ? 96 + 30 * Math.log10(b / least) : 96, sub: mapMany(mapRuleCount(D, m), "rule") + (b ? ", " + mapBytes(b) : "")};
  });
  ids.forEach((b) => [...new Set(D[b].links.map((l) => l.m))].filter((a) => D[a] && a !== b).forEach((a) => {
    const ls = D[b].links.filter((l) => l.m === a);
    const rules = mapLinkRules(D, b, ls.map((l) => l.n)), rule = ls.every((l) => l.rule); // rule: cube to cube, inside a model
    edges.push({a, b, n: rule ? rules.length : ls.length, name: rule ? mapMany(rules.length, "rule") : mapMany(ls.length, "link"), links: ls, rules, rule});
  }));
  return {nodes, edges};
}
// Places everything from the links alone. Loops are allowed: the lightest links run backwards.
function mapLayout({nodes, edges}) {
  const ids = Object.keys(nodes), linked = ids.filter((i) => edges.some((e) => e.a === i || e.b === i)), alone = ids.filter((i) => !linked.includes(i));
  const bal = (i) => edges.reduce((s, e) => s + (e.a === i ? e.n : 0) - (e.b === i ? e.n : 0), 0);
  let order = [...linked].sort((a, b) => bal(b) - bal(a));
  const cost = (o) => edges.reduce((s, e) => s + (o.indexOf(e.a) > o.indexOf(e.b) ? e.n : 0), 0);
  for (let pass = 0; pass < 6; pass++) linked.forEach((i) => { const rest = order.filter((x) => x !== i); let best = order, c = cost(order); for (let k = 0; k <= rest.length; k++) { const t = [...rest.slice(0, k), i, ...rest.slice(k)], q = cost(t); if (q < c) { c = q; best = t; } } order = best; });
  const fwd = edges.filter((e) => order.indexOf(e.a) < order.indexOf(e.b)), rank = {}, row = {};
  order.forEach((i) => { rank[i] = Math.max(-1, ...fwd.filter((e) => e.b === i).map((e) => rank[e.a])) + 1; });
  order.forEach((i) => { const o = fwd.filter((e) => e.a === i); if (o.length && !fwd.some((e) => e.b === i)) rank[i] = Math.min(...o.map((e) => rank[e.b])) - 1; });
  const ranks = []; linked.forEach((i) => (ranks[rank[i]] = ranks[rank[i]] || []).push(i));
  for (let r = 0; r < ranks.length; r++) ranks[r] = ranks[r] || [];
  let cols = ranks.length, rows = Math.max(0, ...ranks.map((r) => r.length));
  ranks.forEach((r) => r.forEach((i, k) => { row[i] = k + (rows - r.length) / 2; }));
  const sets = (n, from = 0) => n === 0 ? [[]] : Array.from({length: Math.max(0, rows - from - n + 1)}, (_, k) => from + k).flatMap((k) => sets(n - 1, k + 1).map((t) => [k, ...t]));
  for (let s = 0; s < 12; s++) (s % 2 ? [...ranks].reverse() : ranks).forEach((r) => {
    if (!r.length || r.length > 8) return; // past eight a column keeps its order (the sets grow fast)
    const w = Object.fromEntries(r.map((i) => { const n = edges.flatMap((e) => e.a === i ? [row[e.b]] : e.b === i ? [row[e.a]] : []); return [i, n.reduce((a, b) => a + b, 0) / n.length]; }));
    const o = [...r].sort((a, b) => w[a] - w[b]); let best = null, c = Infinity;
    sets(o.length).forEach((t) => { const q = t.reduce((a, k, j) => a + (k - w[o[j]]) ** 2, 0); if (q < c) { c = q; best = t; } });
    if (best) o.forEach((i, j) => { row[i] = best[j]; });
  });
  if (!cols) cols = Math.ceil(Math.sqrt(alone.length));
  const free = () => { const f = []; for (let k = rows - 1; k >= 0; k--) for (let r = cols - 1; r >= 0; r--) if (!linked.some((i) => rank[i] === r && row[i] === k)) f.push([r, k]); return f; };
  while (free().length < alone.length) { if (rows > cols + 1) cols++; else rows++; }
  const spots = free(); alone.forEach((i, k) => { [rank[i], row[i]] = spots[k]; });
  ids.forEach((i) => { nodes[i].side = Math.ceil(Math.sqrt(nodes[i].layers.length)); });
  const ws = ids.map((i) => nodes[i].w).sort((a, b) => b - a), wide = (ws[0] + (ws[1] || ws[0])) / 2, PX = wide + 210, PY = wide + 280, X = (r) => (r - (cols - 1) / 2) * PX, Y = (k) => (k - (rows - 1) / 2) * PY;
  ids.forEach((i) => { nodes[i].x = X(rank[i]); nodes[i].y = Y(row[i]); });
  const track = {}, slot = (g, id) => { const t = track[g] = track[g] || []; if (!t.includes(id)) t.push(id); };
  const plan = edges.map((e, n) => {
    const l = {...e, id: "e" + n, back: rank[e.b] <= rank[e.a], skip: rank[e.b] - rank[e.a] > 1};
    if (l.back) { l.k1 = row[e.a] + 0.5; l.k2 = row[e.b] + 0.5; slot("y" + l.k1, "b" + e.a); if (l.k1 !== l.k2) { slot("x" + rank[e.b], "b" + e.a); slot("y" + l.k2, "b" + e.a); } }
    else { slot("x" + rank[e.a], e.a); if (l.skip) { l.k1 = Array.from({length: rows + 1}, (_, k) => k - 0.5).sort((p, q) => Math.abs(p - row[e.a]) + Math.abs(p - row[e.b]) - Math.abs(q - row[e.a]) - Math.abs(q - row[e.b]))[0]; slot("y" + l.k1, e.a); slot("x" + (rank[e.b] - 1), e.a); } }
    return l;
  });
  const at = (g, id, base, span) => { const t = track[g]; return base + (t.length > 1 ? (t.indexOf(id) / (t.length - 1) - 0.5) * span : 0); };
  const gx = (r, id) => at("x" + r, id, X(r) + PX / 2 - 12, 46), gy = (k, id) => at("y" + k, id, Y(k), 40);
  plan.forEach((l) => {
    const A = nodes[l.a], B = nodes[l.b]; let pts;
    if (l.back) {
      const id = "b" + l.a, ax = A.x - A.w * 0.2, bx = B.x + B.w * 0.2, y1 = gy(l.k1, id);
      pts = [[ax, A.y + A.w / 2], [ax, y1]];
      if (l.k1 !== l.k2) { const g = gx(rank[l.b], id), y2 = gy(l.k2, id); pts.push([g, y1], [g, y2], [bx, y2]); } else pts.push([bx, y1]);
      pts.push([bx, B.y + B.w / 2]);
    } else {
      const into = plan.filter((q) => q.b === l.b && !q.back).sort((p, q) => row[p.a] - row[q.a]), py = B.y + (into.indexOf(l) - (into.length - 1) / 2) * Math.min(30, B.w * 0.8 / into.length), g = gx(rank[l.a], l.a);
      pts = [[A.x + A.w / 2, A.y], [g, A.y]];
      if (l.skip) { const y = gy(l.k1, l.a), h = gx(rank[l.b] - 1, l.a); pts.push([g, y], [h, y], [h, py]); } else pts.push([g, py]);
      pts.push([B.x - B.w / 2, py]);
    }
    l.pts = pts.filter((q, i) => !i || Math.hypot(q[0] - pts[i - 1][0], q[1] - pts[i - 1][1]) > 1);
  });
  // Each label takes the first free spot along its own track, clear of names, islands and other labels.
  // Sizes in layout units: K is units per pixel, as mapView scales the map; a name's box follows its text.
  const flat = (x, y) => [(x - y) * 0.866, (x + y) * 0.5], fl = ids.flatMap((i) => { const n = nodes[i], r = n.w / 2; return [flat(n.x - r, n.y + r), flat(n.x + r, n.y - r), flat(n.x - r, n.y - r), flat(n.x + r, n.y + r)]; });
  const K = Math.max(0.85, (Math.max(...fl.map((q) => q[0])) - Math.min(...fl.map((q) => q[0]))) / 1010, (Math.max(...fl.map((q) => q[1])) - Math.min(...fl.map((q) => q[1]))) / 690);
  const names = ids.map((i) => { const n = nodes[i], q = flat(n.x + n.w / 2, n.y + n.w / 2); return [q[0], q[1] + 14 + 24 * K, (Math.max(String(n.name).length * 4.6, 52) + 14) * K, 23 * K]; }), taken = [];
  const towers = ids.map((i) => { const n = nodes[i], q = flat(n.x, n.y), h = 14 + (Math.max(...n.layers) + 1) * n.unit; return [q[0], q[1] - h / 2, n.w * 0.5, n.w * 0.3 + h / 2]; });
  plan.forEach((l) => {
    const one = plan.filter((q) => q.a === l.a && !!q.back === !!l.back).length === 1, segs = l.pts.slice(1).map((v, i) => [l.pts[i], v]), use = one ? segs : [...segs].reverse();
    let best = l.pts[0], low = Infinity;
    use.forEach(([u, v], i) => [0.5, 0.4, 0.6, 0.3, 0.7, 0.2, 0.8, 0.12, 0.88].forEach((f, j) => {
      const p = [u[0] + (v[0] - u[0]) * f, u[1] + (v[1] - u[1]) * f], q = flat(...p), over = (o) => Math.max(0, o[2] + 40 * K - Math.abs(q[0] - o[0])) * Math.max(0, o[3] + 17 * K - Math.abs(q[1] - o[1]));
      const c = names.reduce((a, o) => a + over(o), 0) * 30 + taken.reduce((a, o) => a + over(o), 0) * 6 + towers.reduce((a, o) => a + over(o), 0) + i * 120 + j * 12;
      if (c < low) { low = c; best = p; }
    }));
    l.at = best; taken.push([...flat(...best), 40 * K, 17 * K]);
  });
  return {nodes, links: plan};
}
async function drawMap(srv, inside) { // inside: a model's name, for the map inside it
  const pane = $("#pane");
  pane.innerHTML = `<p class="muted">Reading the models…</p>`;
  let data;
  try { data = await mapData(srv); if (inside) data = mapInside(data, inside); } catch (e) { if ($("#pane") === pane) pane.innerHTML = `<div class="card">${fail(e)}</div>`; return; }
  if ($("#pane") !== pane) return;
  if (!data.ids.length) { pane.innerHTML = `<div class="card"><p class="muted" style="margin:0">${inside ? "This model has no cubes yet." : "This server holds no models yet."}</p></div>`; return; }
  const key = JSON.stringify([inside || "", data.ids, data.ids.map((m) => [data.D[m].cubes.map((c) => c.rules.length), data.D[m].links.map((l) => l.m + l.n)]), data.ids.map((m) => Math.round(Math.log10(data.bytes[m] || 1) * 4))]);
  if (mapState.key !== key) { mapState.key = key; mapState.scene = mapLayout(mapGraph(data)); if (mapState.sel && !mapState.scene.nodes[mapState.sel] && !mapState.scene.links.some((l) => l.id === mapState.sel)) mapState.sel = null; }
  const paint = () => { if ($("#pane") === pane) pane.innerHTML = mapView(srv, data, mapState.scene, mapState.sel, mapTheme()); };
  // The colours are read from the theme when drawn: draw again when the theme changes, here, in
  // another window, or with the system's light or dark setting; stop once the map is gone.
  mapState.watch?.();
  const dark = matchMedia("(prefers-color-scheme: dark)"), again = () => { if ($("#pane") === pane && pane.querySelector(".mapstage")) paint(); else mapState.watch?.(); };
  const seen = new MutationObserver(again); seen.observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme", "class"]});
  dark.addEventListener("change", again);
  mapState.watch = () => { seen.disconnect(); dark.removeEventListener("change", again); mapState.watch = null; };
  pane.onclick = (ev) => {
    const t = ev.target.closest("[data-pick]");
    if (t) { mapState.sel = t.dataset.pick || null; if (mapState.sel) mapState.side = true; paint(); return; } // a selection opens the details
    const side = ev.target.closest("[data-side]");
    if (side) { mapState.side = side.dataset.side === "show"; store.set("mapSide", mapState.side); paint(); return; }
    if (ev.target.closest("[data-mapmax]")) { state.maximised = !state.maximised; document.body.classList.toggle("maxed", state.maximised); showTreeButton(); paint(); return; } // as the data grid's Maximise
    const o = ev.target.closest("[data-open]");
    if (o) go(o.dataset.open.includes("|") ? o.dataset.open.replace("|@|", `|${srv.id}|`) : `model|${srv.id}|${o.dataset.open}`);
  };
  paint();
}
function mapView(srv, {D, bytes, ids, inside}, S, sel, T) {
  const hue = (m) => (T.grey ? MAP_HUES.grey : T.dark ? MAP_HUES.dark : MAP_HUES.light)[ids.indexOf(m) % 8], col = (id) => hue(S.nodes[id].m), BG = T.ground, ns = Object.values(S.nodes);
  const raw = (x, y, z = 0) => [(x - y) * 0.866, (x + y) * 0.5 - z], tall = (n) => 14 + (Math.max(...n.layers) + 1) * n.unit;
  const pt = [...ns.flatMap((n) => { const r = n.w / 2; return [raw(n.x - r, n.y + r), raw(n.x + r, n.y - r), raw(n.x - r, n.y - r, n.layers.length === 1 ? tall(n) - r * 0.6 : tall(n) * 0.7), [raw(n.x + r, n.y + r)[0], raw(n.x + r, n.y + r)[1] + 74]]; }), ...S.links.flatMap((l) => l.pts.map((q) => raw(q[0], q[1])))];
  const x0 = Math.min(...pt.map((q) => q[0])), x1 = Math.max(...pt.map((q) => q[0])), y0 = Math.min(...pt.map((q) => q[1])), y1 = Math.max(...pt.map((q) => q[1]));
  // The frame is the islands' own extent plus room for labels: no empty margin to shrink them into.
  // k: layout units per pixel at full size. Least width: 0.85 of full size, so labels keep clear of each other.
  const k = Math.max(0.85, (x1 - x0) / 1010, (y1 - y0) / 690), W = x1 - x0 + 150 * k, H = y1 - y0 + 130 * k, ox = 75 * k - x0, oy = 45 * k - y0, least = 0.85 * W / k;
  const P = (x, y, z = 0) => { const q = raw(x, y, z); return [q[0] + ox, q[1] + oy]; };
  const s2 = (a) => a.map((n) => n.toFixed(1)).join(" "), poly = (...p) => "M" + p.map(s2).join("L") + "Z", line = (a, b) => "M" + s2(a) + "L" + s2(b);
  const link = S.links.find((l) => l.id === sel), node = S.nodes[sel], near = new Set([sel]);
  if (link) { near.add(link.a); near.add(link.b); } else S.links.forEach((l) => { if (l.a === sel || l.b === sel) { near.add(l.id); near.add(l.a); near.add(l.b); } });
  const lit = (id) => !sel || near.has(id);
  const svg = [];
  const box = (cx, cy, z, w, h, c, id, slab, layers) => {
    const r = w / 2, a = cx - r, b = cx + r, d = cy - r, e = cy + r, t = z + h, ls = [], on = sel === id;
    if (!slab) {
      for (let i = 1; i < 3; i++) { const q = w * i / 3; ls.push(line(P(a + q, d, t), P(a + q, e, t)), line(P(a, d + q, t), P(b, d + q, t))); }
      for (let i = 1; i <= layers; i++) { const q = z + h * i / (layers + 1); ls.push("M" + s2(P(a, e, q)) + "L" + s2(P(b, e, q)) + "L" + s2(P(b, d, q))); }
    }
    let q = slab ? {ct: mapMix(BG, c, T.dark ? 0.2 : 0.14), cr: mapMix(BG, c, 0.42), cl: mapMix(BG, c, 0.3), ce: c, ew: (on ? 4 : 1.5) * k}
      : T.dark ? {ct: mapMix(c, "#ffffff", 0.12), cr: mapMix(BG, c, 0.66), cl: mapMix(BG, c, 0.42), ce: mapMix(c, "#ffffff", 0.55), ew: 1.2} : {ct: mapMix(c, "#ffffff", 0.34), cr: c, cl: mapMix(c, "#000000", 0.24), ce: mapMix(c, "#ffffff", 0.6), ew: 1.2};
    if (!lit(id)) q = {ct: mapMix(BG, q.ct, 0.22), cr: mapMix(BG, q.cr, 0.22), cl: mapMix(BG, q.cl, 0.22), ce: mapMix(BG, q.ce, 0.3), ew: q.ew};
    const pick = `data-pick="${esc(id)}" class="mapface"`;
    svg.push(`<g><path ${pick} d="${poly(P(a, e, z), P(b, e, z), P(b, e, t), P(a, e, t))}" fill="${q.cl}"/><path ${pick} d="${poly(P(b, e, z), P(b, d, z), P(b, d, t), P(b, e, t))}" fill="${q.cr}"/><path ${pick} d="${poly(P(a, d, t), P(b, d, t), P(b, e, t), P(a, e, t))}" fill="${q.ct}"/>`
      + (ls.length ? `<path d="${ls.join("")}" fill="none" stroke="${T.cut}" stroke-opacity="0.45" stroke-width="1.3" pointer-events="none"/>` : "")
      + `<path d="${poly(P(a, d, t), P(b, d, t), P(b, e, t), P(a, e, t))}" fill="none" stroke="${q.ce}" stroke-width="${q.ew}" stroke-linejoin="round" pointer-events="none"/></g>`);
  };
  let grid = ""; const G = 600 + Math.max(...ns.map((n) => Math.abs(n.x) + Math.abs(n.y) + n.w));
  for (let g = -G; g <= G; g += 60 * k) grid += line(P(g, -G), P(g, G)) + line(P(-G, g), P(G, g));
  svg.push(`<path d="${grid}" fill="none" stroke="${T.accent}" stroke-opacity="${T.gridop}" stroke-width="1"/>`);
  S.links.forEach((l) => {
    const p = l.pts, n = p.length, c = col(l.a), tip = p[n - 1], pre = p[n - 2], len = Math.hypot(tip[0] - pre[0], tip[1] - pre[1]) || 1, u = [(tip[0] - pre[0]) / len, (tip[1] - pre[1]) / len], v = [-u[1], u[0]], end = [tip[0] - u[0] * 22, tip[1] - u[1] * 22];
    let d = "M" + s2(P(...p[0]));
    for (let i = 1; i < n - 1; i++) {
      const m = p[i], q = p[i - 1], r = i === n - 2 ? end : p[i + 1], dq = Math.hypot(q[0] - m[0], q[1] - m[1]), dr = Math.hypot(r[0] - m[0], r[1] - m[1]), R = Math.min(24, dq / 2, dr / 2), to = (a, b) => P(m[0] + (a[0] - m[0]) / b * R, m[1] + (a[1] - m[1]) / b * R);
      d += "L" + s2(to(q, dq)) + "Q" + s2(P(...m)) + " " + s2(to(r, dr));
    }
    d += "L" + s2(P(...end));
    const w = (a, s) => P(tip[0] - u[0] * a + v[0] * s, tip[1] - u[1] * a + v[1] * s), g = Math.min(26, 11 + l.n * 1.6), hot = T.dark ? mapMix(c, "#ffffff", 0.3) : mapMix(c, "#000000", 0.15);
    svg.push(`<g opacity="${lit(l.id) ? 1 : 0.13}" pointer-events="none"><path d="${d}" fill="none" stroke="${c}" stroke-opacity="${T.ribop}" stroke-width="${g}" stroke-linejoin="round"/><path class="mapflow" d="${d}" fill="none" stroke="${hot}" stroke-width="5" stroke-linecap="round" stroke-dasharray="0.1 13.9"/><path d="${poly(w(2, 0), w(28, 15), w(28, -15))}" fill="${hot}"/></g>`);
  });
  Object.entries(S.nodes).sort((a, b) => a[1].x + a[1].y - b[1].x - b[1].y).forEach(([id, n]) => {
    // A model stands on a stepped base, a cube (inside a model) on a flat one, so the two read apart at a glance.
    const model = !inside || inside.kind[id] === "model", top = model ? 0.8 * n.w : n.w, z0 = model ? 18 : 14;
    if (model) { box(n.x, n.y, 0, n.w, 9, col(id), id, true, 0); box(n.x, n.y, 9, top, 9, col(id), id, true, 0); }
    else box(n.x, n.y, 0, n.w, 14, col(id), id, true, 0);
    const s = n.side, cell = Math.min(50, (top - 14) / s), w = Math.min(34, cell - 6), hs = [...n.layers].sort((a, b) => b - a);
    const at = hs.map((_, i) => [i % s, Math.floor(i / s)]).sort((a, b) => a[0] + a[1] - b[0] - b[1]);
    hs.map((h, i) => [h, ...at[i]]).forEach(([h, i, j]) => box(n.x + (i - (s - 1) / 2) * cell, n.y + (j - (Math.ceil(hs.length / s) - 1) / 2) * cell, z0, w, (h + 1) * n.unit, col(id), id, false, h));
  });
  const pos = ([x, y]) => `left:${(x / W * 100).toFixed(2)}%;top:${(y / H * 100).toFixed(2)}%`;
  const strong = (c) => T.dark ? c : mapMix(c, "#000000", 0.32), onC = T.dark ? T.onAccent : "#ffffff";
  const tags = Object.entries(S.nodes).map(([id, n]) => { const q = P(n.x + n.w / 2, n.y + n.w / 2), on = sel === id;
    return `<button class="maptag" data-pick="${esc(id)}" aria-pressed="${on}" style="${pos([q[0], q[1] + 14 + 24 * k])};opacity:${lit(id) ? 1 : 0.6};background:${on ? strong(col(id)) : BG + "cc"};color:${on ? onC : T.ink}"><b>${esc(n.name.replace(/ \(model\)$/, ""))}</b><span>${esc((inside && inside.kind[id] === "model" ? "model, " : "") + n.sub)}</span></button>`; }).join("");
  const pills = S.links.filter((l) => S.links.length < 12 || near.has(l.id)).map((l) => { const on = sel === l.id, c = strong(col(l.a));
    return `<button class="mappill" data-pick="${esc(l.id)}" aria-pressed="${on}" style="${pos(P(...l.at))};opacity:${lit(l.id) ? 1 : 0.5}"><span style="border-color:${c};background:${on ? c : T.card};color:${on ? onC : T.ink}">${esc(l.name)}</span></button>`; }).join("");

  // The side panel: the selection, or the server as a whole.
  const item = (name, via, m, pick, open) => `<button class="mapitem" ${open ? `data-open="${esc(open)}"` : `data-pick="${esc(pick ?? "")}"`}><span><i style="background:${hue(m)}"></i>${esc(name)}</span><span class="muted">${esc(via)}</span></button>`;
  const nodeItem = (id, via) => item(S.nodes[id].name, via, S.nodes[id].m, id);
  const list = (title, items) => items.length ? `<div><h3 class="maph3">${esc(title)}</h3>${items.join("")}</div>` : "";
  const ruleCards = (title, rows) => rows.length ? `<div><h3 style="margin:0 0 8px;font-size:15px">${esc(title)}</h3><div class="maprules" tabindex="0" role="region" aria-label="${esc(title)}">${rows.map((r) => `<div class="maprule"><div><b class="code">${esc(r.n)}</b><span class="muted">${esc(r.f || "")}</span></div>${r.d ? `<div>${esc(r.d)}</div>` : ""}${r.t ? `<div class="code">${highlight(r.t)}</div>` : ""}</div>`).join("")}</div></div>` : "";
  const total = ids.reduce((a, m) => a + mapRuleCount(D, m), 0), cubes = ids.reduce((a, m) => a + D[m].cubes.length, 0), nl = S.links.reduce((a, l) => a + l.n, 0);
  let panel;
  if (link) {
    const A = S.nodes[link.a].name, B = S.nodes[link.b].name, c = strong(col(link.a));
    panel = link.rule ? `<p class="mapkind" style="color:${c}">${esc(A)} → ${esc(B)}</p><h2 class="maph2">${esc(link.name)}</h2><p>Rules in ${esc(B)} that read ${esc(A)}.</p>`
      + ruleCards("Rules", link.rules.map((r) => ({n: r.n || "rule", d: r.d, t: r.t})))
      : `<p class="mapkind" style="color:${c}">${esc(A)} → ${esc(B)}</p><h2 class="maph2">${esc(link.name)}</h2><p>Read through ${esc(mapMany(link.links.length, "link"))}, used by ${esc(mapMany(link.rules.length, "rule"))} in ${esc(B)}.</p>`
      + ruleCards(link.rules.length ? "Rules, then the links they read" : "The links", [...link.rules.map((r) => ({n: r.n || "rule", d: r.d, t: r.t})), ...link.links.map((l) => ({n: l.n, f: "From " + l.m + ", " + l.c}))]);
  } else if (node) {
    const reads = S.links.filter((l) => l.b === sel).map((l) => nodeItem(l.a, l.name)), fed = S.links.filter((l) => l.a === sel).map((l) => nodeItem(l.b, l.name));
    const from = D[sel].links.filter((l) => !D[l.m]).length;
    const cube = inside && inside.kind[sel] === "cube", what = cube ? "cube" : "model", name = cube ? node.name : node.name.replace(/ \(model\)$/, "");
    panel = `<p class="mapkind" style="color:${strong(col(sel))}">${cube ? `Cube in ${esc(inside.model)}` : inside ? "Model" : `Model${node.bytes ? ", " + esc(mapBytes(node.bytes)) + " in memory" : ""}`}</p><h2 class="maph2">${esc(name)}</h2>`
      + `<p>${D[sel].d ? esc(D[sel].d) : `<span class="muted">No purpose written yet: an agent gives a ${what} its description with set_metadata.</span>`}</p>`
      + `<button class="btn" data-open="${esc(inside ? inside.open[sel] : sel)}" style="min-height:44px">Open ${esc(name)}</button>`
      + list("Reads from", reads) + list("Read by", fed)
      + (from ? `<p class="muted" style="font-size:13px">${esc(mapMany(from, "link"))} from a model not on this map.</p>` : "")
      + (cube ? ruleCards("Rules", D[sel].cubes[0].rules.map((r) => ({n: r.n || "rule", d: r.d, t: r.t}))) || `<p class="muted">Inputs only: no rule calculates this cube.</p>`
         : list("Cubes", [...D[sel].cubes].sort((a, b) => b.rules.length - a.rules.length).map((q) => item(q.n, q.rules.length ? mapMany(q.rules.length, "rule") : "Inputs only", sel, null, inside ? `cube|@|${name}|${q.n}` : sel))));
  } else if (inside) {
    const mine = ids.filter((m) => inside.kind[m] === "cube"), around = ids.filter((m) => inside.kind[m] === "model");
    const top = [...mine].sort((a, b) => mapRuleCount(D, b) - mapRuleCount(D, a)).slice(0, 3).map((m) => nodeItem(m, mapMany(mapRuleCount(D, m), "rule")));
    const outside = mine.reduce((a, m) => a + D[m].links.filter((l) => !D[l.m]).length, 0);
    panel = `<p class="mapkind">Inside ${esc(inside.model)}</p><h2 class="maph2">${esc(mapMany(mine.length, "cube"))}, ${esc(mapMany(nl, "track"))}</h2><p>Select a cube to see its rules, what it reads and what reads it.</p>`
      + list("Most rules", top)
      + list("Inputs only", mine.filter((m) => !mapRuleCount(D, m)).map((m) => nodeItem(m, "No rules")))
      + list("Models around it", around.map((m) => nodeItem(m, [S.links.some((l) => l.a === m) ? "Feeds it" : "", S.links.some((l) => l.b === m) ? "Reads it" : ""].filter(Boolean).join(", "))))
      + (outside ? `<p class="muted" style="font-size:13px">${esc(mapMany(outside, "link"))} from a model not on this map.</p>` : "");
  } else {
    const both = S.links.filter((l) => l.back && S.links.some((q) => q.a === l.b && q.b === l.a)), used = (m) => D[m].cubes.flatMap((c) => c.rules.flatMap((r) => r.r));
    const top = (by, via) => [...ids].sort((a, b) => by(b) - by(a)).slice(0, 3).map((m) => nodeItem(m, via(m)));
    panel = `<p class="mapkind">This server</p><h2 class="maph2">${esc(mapMany(cubes, "cube"))}, ${esc(mapMany(nl, "link"))}</h2><p>Select a model to see its purpose, what feeds it and what depends on it.</p>`
      + (Object.keys(bytes).length ? list("Most memory", top((m) => bytes[m] || 0, (m) => bytes[m] ? mapBytes(bytes[m]) : "")) : "")
      + list("Most rules", top((m) => mapRuleCount(D, m), (m) => mapMany(mapRuleCount(D, m), "rule")))
      + list("Feed each other", both.map((l) => item(S.nodes[l.b].name + " and " + S.nodes[l.a].name, "Both ways", S.nodes[l.a].m, l.id)))
      + list("Not linked to any model", ids.filter((m) => !S.links.some((l) => l.a === m || l.b === m)).map((m) => nodeItem(m, "On its own")))
      + list("Linked, but no rule reads it", ids.flatMap((m) => D[m].links.filter((l) => !used(m).includes(l.n)).map((l) => item(l.n, "in " + m, D[l.m] ? l.m : m, m))));
  }
  const words = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve"];
  const most = ids.filter((m) => bytes[m]).sort((a, b) => bytes[b] - bytes[a]), ratio = most.length > 1 ? bytes[most[0]] / bytes[most[most.length - 1]] : 0;
  return `<div class="mapwrap"><section class="mapmain">
      <div class="maphead"><div><h2 class="maptitle">${inside ? `${esc(inside.model)}: ${esc(mapMany(ids.filter((m) => inside.kind[m] === "cube").length, "cube"))}, ${esc(mapMany(ids.filter((m) => inside.kind[m] === "cube").reduce((a, m) => a + mapRuleCount(D, m), 0), "rule"))}`
          : `${esc(words[ids.length] || fmtNum(ids.length))} model${ids.length === 1 ? "" : "s"}, ${esc(mapMany(total, "rule"))}`}</h2>
        <p class="muted" style="margin:4px 0 0">${inside ? "Each cube is an island, taller with more rules; the models it reads and feeds stand around it. Tracks run the way the numbers flow."
          : "Wider square, more memory. Taller cube, more rules. Tracks run the way the numbers flow."}</p></div>
        <div class="mapbtns">${sel ? `<button class="btn2" data-pick="" style="min-height:44px">Show everything</button>` : ""}<button class="mapfold" data-mapmax="1" aria-pressed="${!!state.maximised}" aria-label="${state.maximised ? "Exit full view" : "Maximise"}" title="${state.maximised ? "Exit full view" : "Maximise"}">${state.maximised ? `<svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16.5 8.5h-5v-5M11.5 8.5L17 3M3.5 11.5h5v5M8.5 11.5L3 17"/></svg>` : `<svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3h5v5M17 3l-5.5 5.5M8 17H3v-5M3 17l5.5-5.5"/></svg>`}</button>${mapState.side ? "" : `<button class="mapfold" data-side="show" aria-expanded="false" aria-label="Show details" title="Show details">«</button>`}</div></div>
      <div class="mapscroll"><div class="mapstage" style="aspect-ratio:${W.toFixed(0)} / ${H.toFixed(0)};width:min(100%, max(${least.toFixed(0)}px, calc((100vh - var(--maphead, 290px)) * ${(W / H).toFixed(3)})));min-width:${least.toFixed(0)}px;background:radial-gradient(ellipse 50% 48% at 50% 50%, ${T.pale} 0%, ${BG} 100%)">
        <svg aria-hidden="true" viewBox="0 0 ${W.toFixed(1)} ${H.toFixed(1)}">${svg.join("")}</svg>${tags}${pills}</div></div>
      <p class="muted" style="font-size:12px;margin:8px 0 0">${inside ? `A model stands on a stepped base, a cube on a flat one. A track between two cubes is a rule reading another cube; a track to or from a model is a link. Each layer of a cube is one rule; a flat cube holds inputs only. Drawn from the live models: names, rules and links, no values.` : `Each stepped base is a model, and each tower on it one of its cubes. A square's size is the memory the model holds now, on a compressed scale${ratio > 10 ? ` (${esc(most[0])} holds about ${fmtNum(Math.round(ratio))} times ${esc(most[most.length - 1])})` : ""}. Each layer of a cube is one rule; a flat cube holds inputs only. Drawn from the live models: names, rules and links, no values.`}</p>
    </section>${mapState.side
      ? `<aside class="mapside"><div class="mapsidehead"><span>Details</span><button class="mapfold" data-side="hide" aria-expanded="true" aria-label="Hide details" title="Hide details">»</button></div><div aria-live="polite" class="mapsidebody">${panel}</div></aside>`
      : ""}</div>`;
}
// ----- Activity (docs/activity-design.md): who changed what, by model, cube and dimension -------
// Commits newest first, paged, with filters; a row opens to its structure changes and, per cube,
// its cells old → new (paged). Commits made before Activity existed say "not recorded".
const ACT_TOOLS = ["commit_sandbox", "write_cells", "copy_slice", "load_data", "load_dimension", "batch", "rename"];
function actWho(a) {
  if (!a || !a.by || a.by.kind === "not recorded") return `<span class="muted">not recorded</span>`;
  const b = a.by;
  if (b.kind === "explorer") return "Explorer";
  const one = (x) => `${x.principal ? `<b>${esc(x.principal)}</b> <span class="tsmall">${esc(x.client || x.kind || "?")}</span>` : esc(x.client || x.kind || "?")}${x.session ? ` <span class="tsmall">#${x.session}</span>` : ""}`;
  // a model admin committing someone else's sandbox: who opened it, as recorded at the commit
  const opener = a.opened_by || a.created_by;
  return one(b) + (opener ? `<div class="tsmall">sandbox opened by ${one(opener)}</div>` : "");
}
function actHow(a) {
  if (!a) return `<span class="muted">not recorded</span>`;
  const spread = (a.spread || []).slice(0, 2).map((t) => esc(Object.values(t.cell).join(" · "))).join("; ");
  const more = (a.spread_count || (a.spread || []).length) - Math.min(2, (a.spread || []).length);
  return `${esc((a.tool || "?").replace(/_/g, " "))}${a.sandbox ? `<div class="tsmall">sandbox ${esc(a.sandbox.name)}</div>` : ""}${a.reverts ? `<div class="tsmall">reverts version ${esc(a.reverts)}</div>` : ""}`
    + (spread ? `<div class="tsmall">spread on ${spread}${more > 0 ? ` and ${fmtNum(more)} more` : ""}</div>` : "");
}
const actOp = (o) => `${esc(String(o.op || "").replace(/_/g, " "))}${Object.entries(o).filter(([k]) => k !== "op").map(([k, v]) => ` ${esc(k.replace(/_/g, " "))} ${esc(Array.isArray(v) ? v.join(", ") : typeof v === "object" && v ? (v.name || JSON.stringify(v)) : v)}`).join(";")}`;
function drawActivity(d, p, obj, kind) {
  const srv = serverById(p.sid), ticket = drawn;
  const st = state.act && state.act.node === state.node ? state.act : (state.act = {node: state.node, offset: 0, f: {}});
  const scope = kind === "cube" ? {cube: obj.name} : kind === "dim" ? {dimension: obj.name} : {};
  $("#pane").innerHTML = `<div class="card"><h3>Activity: who changed ${kind === "cube" ? "this cube" : kind === "dim" ? "this dimension" : "this model"}</h3>
      ${kind ? "" : `<p class="muted" style="font-size:13px;margin:0 0 8px">${esc(p.model)} is at version ${esc(versionOf(srv, p.model))}. Every commit adds one to the version; each row below is one commit, newest first.</p>`}
      <div class="row" style="gap:8px;margin-bottom:10px;flex-wrap:wrap">
        <input class="tsearch" id="act-text" style="max-width:220px;margin:0" placeholder="Search: words in a commit" aria-label="Search the activity" value="${esc(st.f.text || "")}">
        <input class="tsearch" id="act-by" style="max-width:160px;margin:0" placeholder="Who" aria-label="Who" value="${esc(st.f.by || "")}">
        <select class="tsearch" id="act-tool" style="width:auto;margin:0" aria-label="Tool"><option value="">any tool</option>${ACT_TOOLS.map((t) => `<option${st.f.tool === t ? " selected" : ""}>${t}</option>`).join("")}</select>
        <input class="tsearch" id="act-sb" style="max-width:160px;margin:0" placeholder="Sandbox" aria-label="Sandbox" value="${esc(st.f.sandbox || "")}">
        <label class="tsmall">from <input type="date" id="act-since" class="tsearch" style="width:auto;margin:0" value="${esc(st.f.sinceDay || "")}"></label>
        <label class="tsmall">to <input type="date" id="act-until" class="tsearch" style="width:auto;margin:0" value="${esc(st.f.untilDay || "")}"></label>
        <button class="btn2" id="act-go">Filter</button><button class="btn2" id="act-clear">Clear</button></div>
      <div id="act-list">${held("act-list")}</div>
      <p class="muted" style="font-size:12px;margin:8px 0 0">Kept with the model's history, which an undo reads. To undo a commit, use Undo… on its row: it shows what changes, then commits the undo as a new version. Agents undo with create_sandbox and revert_version, then commit. Who is the connection that committed (the name its program gave); people's names come with sign-in. Agents read the same record with the activity tool.</p></div>`;
  const list = () => rpc(srv, "activity", {model: p.model, ...scope, text: st.f.text, by: st.f.by, tool: st.f.tool, sandbox: st.f.sandbox, since: st.f.since, until: st.f.until, offset: st.offset, limit: 50}).then((r) => {
    if (ticket !== drawn) return;
    const el = $("#act-list");
    if (!r.commits.length) { el.innerHTML = `<p class="muted" style="margin:0">${r.total || st.offset ? "No more commits." : "No commits match."}</p>`; return; }
    const cellsOf = (c) => c.cells.map((x) => `<button class="chip" data-cells="${esc(JSON.stringify({version: c.version, cube: x.cube}))}" title="Show the cells">${esc(x.cube || "cube " + x.cube_index)}${x.deleted ? " (deleted)" : ""}: ${fmtNum(x.cells + x.text_cells)}${x.text_cells ? ` (${fmtNum(x.text_cells)} text)` : ""}</button>`).join(" ");
    el.innerHTML = `<table class="list"><tr><th>Version</th><th>When</th><th>Who</th><th>How</th><th>What changed</th><th></th></tr>${r.commits.map((c) => `<tr>
        <td><b>${c.version}</b></td><td class="tsmall">${c.at ? esc(when(Date.parse(c.at) / 1000)) : `<span class="muted">not recorded</span>`}</td>
        <td>${actWho(c.about)}</td><td>${actHow(c.about)}</td>
        <td>${c.cells.length ? `<div class="row" style="gap:4px;flex-wrap:wrap">${cellsOf(c)}</div>` : ""}${c.structure.map((o) => `<div class="tsmall">${actOp(o)}</div>`).join("")}${c.structure_count ? `<div class="tsmall muted">and ${fmtNum(c.structure_count - c.structure.length)} more structure changes</div>` : ""}${!c.cells.length && !c.structure.length ? `<span class="muted">nothing here</span>` : ""}
          <div class="act-cells" data-v="${c.version}"></div></td><td><button class="btn2" data-undo="${c.version}" title="See what undoing this whole commit changes, then confirm">Undo…</button></td></tr>`).join("")}</table>
      <div class="row" style="margin-top:8px;gap:8px"><span class="muted" style="font-size:12px">${fmtNum(r.offset + 1)}–${fmtNum(r.offset + r.commits.length)} of ${plural(r.total, "commit")}</span>
        ${r.offset ? `<button class="btn2" id="act-prev">Newer</button>` : ""}${r.next_offset ? `<button class="btn2" id="act-next">Older</button>` : ""}</div>`;
    const prev = $("#act-prev"), next = $("#act-next");
    if (prev) prev.onclick = () => { st.offset = Math.max(0, st.offset - 50); list(); };
    if (next) next.onclick = () => { st.offset = r.next_offset; list(); };
    for (const b of el.querySelectorAll("[data-cells]")) b.onclick = () => cells(JSON.parse(b.dataset.cells), 0);
    for (const b of el.querySelectorAll("[data-undo]")) b.onclick = () => undoDialog(srv, p.model, Number(b.dataset.undo), kind ? `${kind === "cube" ? "cube" : "dimension"} ${obj.name}` : "");
  }, (e) => { if (ticket === drawn) $("#act-list").innerHTML = fail(e); });
  const cells = (q, offset) => {
    const box = $(`.act-cells[data-v="${q.version}"]`);
    if (!box) return;
    box.innerHTML = `<p class="muted tsmall">Reading…</p>`;
    rpc(srv, "activity_cells", {model: p.model, version: q.version, cube: q.cube, offset, limit: 50}).then((r) => {
      const dims = r.cells.length ? Object.keys(r.cells[0].cell) : [];
      const show = (v) => v === null || v === undefined ? `<span class="muted">empty</span>` : esc(typeof v === "number" ? fmtNum(v) : v);
      box.innerHTML = `<div style="margin-top:6px;overflow-x:auto"><table class="list"><tr>${dims.map((x) => `<th>${esc(x)}</th>`).join("")}<th style="text-align:right">Old</th><th style="text-align:right">New</th></tr>
        ${r.cells.map((c) => `<tr>${dims.map((x) => `<td>${esc(c.cell[x])}</td>`).join("")}<td style="text-align:right">${show(c.old)}</td><td style="text-align:right">${show(c.new)}</td></tr>`).join("")}</table>
        <div class="row" style="gap:8px;margin-top:4px"><span class="tsmall muted">${esc(r.cube)}: ${fmtNum(r.offset + 1)}–${fmtNum(r.offset + r.cells.length)} of ${fmtNum(r.total)} cells</span>
        ${r.offset ? `<button class="btn2" data-p="1">Previous</button>` : ""}${r.next_offset ? `<button class="btn2" data-n="1">Next</button>` : ""}<button class="btn2" data-x="1">Close</button></div></div>`;
      const on = (sel, f) => { const b = box.querySelector(sel); if (b) b.onclick = f; };
      on("[data-p]", () => cells(q, Math.max(0, offset - 50))); on("[data-n]", () => cells(q, r.next_offset)); on("[data-x]", () => { box.innerHTML = ""; });
    }, (e) => { box.innerHTML = fail(e); });
  };
  const day = (v, end) => v ? new Date(v + (end ? "T23:59:59" : "T00:00:00")).toISOString() : "";
  $("#act-go").onclick = () => {
    const sinceDay = $("#act-since").value, untilDay = $("#act-until").value;
    st.f = {text: $("#act-text").value.trim(), by: $("#act-by").value.trim(), tool: $("#act-tool").value, sandbox: $("#act-sb").value.trim(), sinceDay, untilDay, since: day(sinceDay), until: day(untilDay, true)};
    st.offset = 0; list();
  };
  $("#act-text").onkeydown = (ev) => { if (ev.key === "Enter") $("#act-go").click(); };
  $("#act-clear").onclick = () => { st.f = {}; st.offset = 0; drawActivity(d, p, obj, kind); };
  list();
}

// Undo a commit (Activity, the user Nov 29): first what the undo changes, worked out in a sandbox
// that is then discarded (nothing changes), then on a second click the undo commits as a new
// version (Hub::undo_commit). Cells changed again after that version are left as they are.
function undoDialog(srv, model, version, from) {
  const now = versionOf(srv, model);
  const m = modal(`<h2>Undo version ${esc(version)}</h2><div id="ud-out"><p class="muted">Working out what the undo changes; nothing is changed yet…</p></div>
    <div class="dfoot"><button class="btn2" id="ud-cancel">Cancel</button><span class="dfoot-hint">Nothing changes until you confirm.</span><button class="btn" id="ud-go" disabled>Undo version ${esc(version)}</button></div>`);
  movableDialog(m);  // a long undo scrolls inside the window; it moves, resizes, and its buttons stay in view
  $("#ud-cancel", m).onclick = closeModal;
  const out = $("#ud-out", m), go = $("#ud-go", m);
  let pre = null;
  const show = (v) => v === null || v === undefined ? `<span class="muted">empty</span>` : esc(typeof v === "number" ? fmtNum(v) : v);
  // Numbers stay on one line, right-aligned; text wraps in its column (the user, Nov 29).
  const val = (v) => `<td class="${v === null || v === undefined || typeof v === "number" || (typeof v === "string" && /^-?[\d.,]+$/.test(v)) ? "num" : "txt"}">${show(v)}</td>`;
  const cubeLabel = (n) => n && n.startsWith("#_") ? `<span class="muted">Attributes of</span> ${esc(n.slice(2))}` : esc(n);
  rpc(srv, "undo_commit", {model, version}).then((r) => {
    pre = r;
    const u = r.undo || {}, df = r.diff || {}, ch = df.changes || [], tot = r.totals || [], st = df.structure || [], n = u.writes || 0, k = r.expect_structure || 0;
    if (!n && !k) { out.innerHTML = `<p>Nothing to undo: every cell version ${esc(version)} changed has changed again since, so it is left as it is.</p>`; return; }
    out.innerHTML = (from ? `<p class="dnote">This undoes the whole commit, not only what it did to ${esc(from)}: every cube, rule and definition it changed is listed below.</p>` : "")
      + `<p>Puts back the values from before version ${esc(version)}: ${plural(n, "cell")}${k ? ` and ${plural(k, "definition")}` : ""}. The undo is a new commit (version ${esc(typeof now === "number" ? now + 1 : "next")}); version ${esc(version)} stays in the history, and the undo can itself be undone.</p>`
      + (u.skipped && u.skipped.length ? `<p class="muted" style="font-size:13px">${esc(((u.note || "").match(/(\d+) cells changed again/) || [, "Some"])[1])} cells changed again after version ${esc(version)}; they keep their newer values.</p>` : "")
      + (tot.length ? `<h4 class="dhead">Totals</h4><table class="list utab"><tr><th>Cube</th><th>Total</th><th class="num">Now</th><th class="num">After the undo</th></tr>
        ${tot.map((t) => `<tr><td>${cubeLabel(t.cube)}</td><td class="tsmall">${t.kind === "spread" ? `<span class="tag">spread</span> ` : ""}${esc(Object.values(t.cell).join(" · ") || "grand total")}</td>${val(t.now)}${val(t.after)}</tr>`).join("")}</table>` : "")
      + (ch.length ? `<h4 class="dhead">Cells</h4>${df.fixed && Object.keys(df.fixed).length ? `<p class="tsmall muted" style="margin:0 0 4px">Every cell below: ${esc(Object.values(df.fixed).join(" · "))}</p>` : ""}<div style="max-height:320px;overflow:auto"><table class="list utab"><tr><th>Cube</th><th>Cell</th><th class="num">Now</th><th class="num">After the undo</th></tr>
        ${ch.map((c) => `<tr><td>${cubeLabel(c.cube)}</td><td class="tsmall">${esc(Object.values(c.cell).join(" · "))}</td>${val(c.against)}${val(c.sandbox)}</tr>`).join("")}</table></div>` : "")
      + (df.truncated ? `<p class="tsmall muted">Showing the first ${fmtNum(ch.length)} of ${fmtNum(df.changed_inputs)} cells; the undo puts back all of them.</p>` : "")
      + (st.length ? `<h4 style="margin:8px 0 4px">Definitions put back</h4>${st.map((o) => `<div class="tsmall">${actOp(o)}</div>`).join("")}` : "");
    go.disabled = false;
  }, (e) => { out.innerHTML = fail(e); });
  go.onclick = async () => {
    if (!pre) return;
    if (!go.dataset.sure) { go.dataset.sure = "1"; go.textContent = "Click again to undo and commit"; return; }
    go.disabled = true; go.textContent = "Undoing…";
    try {
      const r = await rpc(srv, "undo_commit", {model, version, confirm: true, expect_writes: pre.expect_writes, expect_structure: pre.expect_structure});
      closeModal(); toast(`Version ${esc(version)} undone: the model is now at version ${esc(r.commit.version)}.`);
      refresh(srv.id);
    } catch (e) { out.insertAdjacentHTML("beforeend", fail(e)); go.textContent = `Undo version ${version}`; delete go.dataset.sure; }
  };
}

// ----- cube -----------------------------------------------------------------------------------
const FUNCS = /^(if|ifempty|isempty|min|max|abs|round|isleaf|level|isancestor|input|safe_div|attr|parent|prev|next|date|days|overlap)$/i;
const KEYWORDS = /^(and|or|not|stet)$/i;
function highlight(text) {
  const head = text.match(/^\s*rule\s+\S+\s+(for|at)\s+\w+\s*:/);
  let out = head ? `<span class="hl-head">${esc(head[0])}</span>` : "", i = head ? head[0].length : 0;
  while (i < text.length) {
    const rest = text.slice(i);
    let m;
    if ((m = rest.match(/^(?:#?[A-Za-z_][\w .-]*?\s*!)?\[[^\]]*\]/))) out += `<span class="hl-ref">${esc(m[0])}</span>`;
    else if ((m = rest.match(/^"[^"]*"?/))) out += `<span class="hl-str">${esc(m[0])}</span>`;
    else if ((m = rest.match(/^\d+(?:\.\d+)?/))) out += `<span class="hl-num">${esc(m[0])}</span>`;
    else if ((m = rest.match(/^[A-Za-z_]\w*/))) {
      const w = m[0], call = /^\s*\(/.test(rest.slice(w.length));
      out += FUNCS.test(w) && call ? `<span class="hl-fn">${esc(w)}</span>` : KEYWORDS.test(w) ? `<span class="hl-kw">${esc(w)}</span>` : esc(w);
    } else { m = [rest[0]]; out += esc(m[0]); }
    i += m[0].length;
  }
  return out;
}
function drawCubeOverview(d, p, c) {
  const link = c.kind === "link" && c.link;
  $("#pane").innerHTML = `<div class="stats"><div class="stat"><b>${c.dimensions.length}</b>dimensions</div><div class="stat"><b>${c.rules.length}</b>rules</div>
      <div class="stat"><b id="cube-cells">…</b>populated cells</div><div class="stat"><b>${esc(c.default_type)}</b>default type</div></div>
    <div class="card"><h3>Dimensions, in order</h3><div class="row">${c.dimensions.map((x) => `<button class="chip" data-go="${esc(`dim|${p.sid}|${p.model}|${x}`)}">${esc(x)}</button>`).join("")}</div></div>
    ${link ? `<div class="card"><h3>Link</h3><p style="margin:0">Holds ${esc(c.of)}${Object.keys(link.pins).length ? ` at ${esc(Object.entries(link.pins).map(([k, v]) => `${k}: ${v}`).join(", "))}` : ""}; ${esc(Object.entries(link.map).map(([t, m]) => `${t} ← ${m.dimension}${m.attribute ? ` (attribute ${m.attribute})` : ""}`).join(", "))}. Other dimensions summed.</p></div>` : ""}
    <div class="card"><h3>Properties</h3><table class="props"><tr class="desc"><th>Description</th><td id="desc-edit"></td></tr></table></div>
    ${link ? `<div class="card"><button class="rulehead" id="map-toggle" aria-expanded="${state.mapOpen !== false}"><span>${state.mapOpen !== false ? "▾" : "▸"}</span>Map: where every cell comes from and where it goes</button><div id="link-map" style="margin-top:8px"${state.mapOpen !== false ? "" : " hidden"}><p class="muted">Reading…</p></div></div>` : ""}${memCard}`;
  editDescription(p, {cube: c.name}, c.name, c.description || "");
  fillMemory(p, (r) => cubeMemory(c, r));
  if (link) {
    const show = () => drawLinkMap($("#link-map"), d, p, c).catch((e) => { $("#link-map").innerHTML = fail(e); });
    if (state.mapOpen !== false) show();
    $("#map-toggle").onclick = () => {
      state.mapOpen = state.mapOpen === false;
      $("#map-toggle").setAttribute("aria-expanded", state.mapOpen);
      $("#map-toggle span").textContent = state.mapOpen ? "▾" : "▸";
      $("#link-map").hidden = !state.mapOpen;
      if (state.mapOpen) show();
    };
  }
  rpc(serverById(p.sid), "cube_info", {model: p.model, cube: c.name}).then((r) => {
    const el = $("#cube-cells");
    if (el) { el.textContent = fmtNum(r.leaf_cells + r.text_cells); el.title = `${fmtNum(r.leaf_cells)} numeric, ${fmtNum(r.text_cells)} text`; }
  }, () => { const el = $("#cube-cells"); if (el) el.textContent = "?"; });
}
function drawRules(d, p, c) {
  const descs = c.rule_descriptions || {};
  const open = state.rulesOpen !== false;
  // Search: words in a rule's text or description, in any order (numbers stay the rule's place).
  const mark = (html, words) => words.length ? html.replace(/(>|^)([^<]+)/g, (m, g, t) => g + t.replace(new RegExp("(" + words.map((w) => esc(w).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi"), "<mark>$1</mark>")) : html;
  const list = () => {
    const words = (state.ruleQuery || "").toLowerCase().split(/\s+/).filter(Boolean);
    const hits = c.rules.map((r, i) => ({r, i, n: (r.match(/^\s*rule\s+(\S+)/) || [])[1]}))
      .filter(({r, n}) => words.every((w) => (r + " " + (descs[n] || "")).toLowerCase().includes(w)));
    $("#rules-count").textContent = words.length ? `${hits.length} of ${plural(c.rules.length, "rule")} match` : "";
    $("#rules-list").innerHTML = hits.map(({r, i, n}) => {
      const reads = cubeRefs(r);
      // A rule reading a link reads another model: a ⇄ badge names the model and cube.
      const xm = reads.map((x) => d.cubes.find((y) => y.name === x && y.kind === "link")).filter(Boolean);
      const badge = xm.length ? `<span class="xmodel" title="Reads another model through ${xm.length === 1 ? "link" : "links"} ${esc(xm.map((l) => l.name).join(", "))}">⇄ ${esc(xm.map((l) => l.of.replace("::", " › ")).join(", "))}</span>` : "";
      return `<div class="rule${xm.length ? " xrule" : ""}"><span class="rnum">${i + 1}</span><div style="min-width:0;flex:1"><div class="code">${mark(highlight(r), words)}</div>${descs[n] ? `<div class="rdesc">${mark(esc(descs[n]), words)}</div>` : ""}
        <div class="rreads">${reads.length ? "reads " + reads.map((x) => { const l = d.cubes.find((y) => y.name === x && y.kind === "link"); return esc(x) + (l ? ` ← ${esc(l.of)}` : ""); }).join(", ") : "reads this cube only"}
          · <button class="crumb" data-area="${i}">show the cells it calculates</button></div>
        ${(() => { const refs = refDetails(r, d, c); return refs.length ? `<details class="rrefs"><summary class="rreads">${refs.length} reference${refs.length === 1 ? "" : "s"}: what each reads</summary>${refs.map((x) => `<div class="rreads"><span class="code">${esc(x.ref)}</span> reads ${esc(x.text)}</div>`).join("")}</details>` : ""; })()}</div>${badge}</div>`;
    }).join("") || (c.rules.length ? `<p class="muted">No rule matches.</p>` : `<p class="muted">No rules: every leaf is an input.</p>`);
  };
  $("#pane").innerHTML = `<div class="card"><button class="rulehead" id="rules-toggle" aria-expanded="${open}"><span>${open ? "▾" : "▸"}</span>Rules, in order: the first whose area holds a cell calculates it (${c.rules.length})</button>
    ${open ? `<div class="row" style="margin:10px 0 4px"><input class="tsearch" id="rules-q" style="max-width:340px;margin:0" placeholder="Search the rules: names, elements, functions, descriptions" aria-label="Search the rules" value="${esc(state.ruleQuery || "")}"><span class="muted" id="rules-count" style="font-size:13px"></span></div><div id="rules-list"></div>` : ""}</div>`;
  $("#rules-toggle").onclick = () => { state.rulesOpen = !open; drawRules(d, p, c); };
  if (open) {
    list();
    $("#rules-q").oninput = (ev) => { state.ruleQuery = ev.target.value; list(); };
  }
  $("#pane").onclick = async (ev) => {
    const b = ev.target.closest("[data-area]");
    if (!b) return;
    b.textContent = "finding its area…";
    try { await showArea(d, p, c, c.rules[+b.dataset.area]); } catch (e) { b.textContent = e.message; }
  };
}
// A rule's target as titles in the Data tab: each item of its [..] names an element, with or
// without its dimension; items naming a dimension not in the target stay at their default.
async function showArea(d, p, c, text) {
  const filter = await targetOf(d, p, c, text);
  const pv = pivotFor(p, c, d), dims = c.dimensions;
  for (const dn of Object.keys(filter)) {
    pv.titles[dn] = filter[dn];
    if (pv.rows.includes(dn) || pv.cols.includes(dn)) {
      pv.rows = pv.rows.filter((x) => x !== dn); pv.cols = pv.cols.filter((x) => x !== dn);
      const free = dims.filter((x) => !(x in filter) && !pv.rows.includes(x) && !pv.cols.includes(x));
      if (!pv.rows.length && free.length) pv.rows = [free.pop()];
      if (!pv.cols.length && free.length) pv.cols = [free.pop()];
    }
  }
  pv.page = 0; pv.suppress = false;
  pv.area = Object.entries(filter).map(([k, v]) => `${k}: ${v}`).join(", ");
  state.tab.cube = "Data"; writeHash(); renderMain();
}

// A rule's target as {dimension: element}: each item of its [..] names an element, with or
// without its dimension.
async function targetOf(d, p, c, text) {
  const m = text.match(/^\s*rule\s+\S+\s+(?:for|at)\s+\w+\s*:\s*\[([^\]]*)\]/);
  if (!m) throw new Error("This rule's area is not a plain [..] target.");
  const filter = {};
  const dimOf = (n) => d.dimensions.find((x) => x.name.toLowerCase() === n.toLowerCase());
  for (const raw of m[1].split(",").map((x) => x.trim()).filter(Boolean)) {
    const k = raw.indexOf(":");
    if (k > 0 && dimOf(raw.slice(0, k).trim()) && c.dimensions.includes(dimOf(raw.slice(0, k).trim()).name)) { filter[dimOf(raw.slice(0, k).trim()).name] = raw.slice(k + 1).trim(); continue; }
    let found = null;
    for (const dn of c.dimensions) {
      const dim = dimOf(dn), names = dim.outline ? Object.values(dim.outline).flat().map((l) => l.trim().replace(/^[-~]|^\*\S+\s/, "")) : dim.elements_list || [];
      if (names.some((x) => x.toLowerCase() === raw.toLowerCase())) { found = dn; break; }
    }
    if (!found) {
      for (const dn of c.dimensions) {
        try { const r = await rpc(serverById(p.sid), "search_elements", {model: p.model, dimension: dn, query: raw, limit: 3}); if ((r.matches || []).some((x) => x.match === "exact")) { found = dn; break; } } catch (e) { /* not in this one */ }
      }
    }
    if (found) filter[found] = raw;
  }
  return filter;
}

// ----- the pivot (Data tab; docs/explorer-design.md "The pivot") ------------------------------
// Every dimension is a title except the second-last (rows) and the last (columns). Axes start at
// the top elements; totals open in place. Members come a page at a time (dimension_children),
// values with their kind (read_grid), and 100 rows are drawn at a time.
const rootsOf = (dim) => { const h = Object.values(dim.hierarchies || {}); return h.length ? [...new Set([...h, ...(dim.standalone || [])])] : (dim.elements_list || []); };
const ROWS_SHOWN = 100, COLS_MAX = 60, SCAN_MAX = 3000;
const pivots = {};
function pivotFor(p, c, d) {
  const key = `cube|${p.sid}|${p.model}|${c.name}`;
  if (pivots[key]) return pivots[key];
  const dims = c.dimensions, dimOf = (n) => d.dimensions.find((x) => x.name === n);
  const saved = store.get("pivot." + key, null);
  const fresh = {rows: dims.length > 1 ? [dims[dims.length - 2]] : [dims[0]], cols: dims.length > 1 ? [dims[dims.length - 1]] : [], titles: {}, sel: {}, open: {}, show: {}, order: {}, sort: null, suppress: true, page: 0};
  const pv = saved && saved.rows && [...saved.rows, ...saved.cols].every((x) => dims.includes(x)) ? {...fresh, ...saved, page: 0, sort: null} : fresh;
  for (const dn of dims) if (!(dn in pv.titles)) { const dim = dimOf(dn); pv.titles[dn] = dim.default || rootsOf(dim)[0] || ""; }
  pv.key = key;
  pivots[key] = pv;
  return pv;
}
// A sort lasts while the view is open: it is not saved, and Refresh clears it (asked for by the user).
// The page scrolls first: a wheel over a grid box (the pivot, a dimension's elements) moves the
// page until the box's top (and its frozen headings) reaches the top of the window, and only then
// scrolls the box. A box is at most the window's height (ui.css), so its headings and bottom row
// both show then.
function pageFirst(box) {
  if (!box) return;
  box.addEventListener("wheel", (ev) => {
    if (ev.ctrlKey || ev.deltaY <= 0 || Math.abs(ev.deltaY) < Math.abs(ev.deltaX)) return;
    const gap = box.getBoundingClientRect().top - 8;
    const room = document.scrollingElement.scrollHeight - innerHeight - scrollY;
    if (gap <= 0.5 || room <= 0.5) return;
    ev.preventDefault();
    const dy = ev.deltaMode === 1 ? ev.deltaY * 16 : ev.deltaMode === 2 ? ev.deltaY * innerHeight : ev.deltaY;
    const step = Math.min(dy, gap, room);
    scrollBy(0, step);
    if (dy > step) box.scrollTop += dy - step;
  }, {passive: false});
}
const savePivot = (pv) => { const {key, area, sort, ...keep} = pv; store.set("pivot." + key, keep); };

// A cache of dimension_children pages and of element facts (children count, weight), per model
// version: a commit from any client (an element added under a total) is read afresh.
const kidsCache = {};
async function kidsOf(srv, model, dim, parent) {
  const k = `${srv.id}|${model}|${versionOf(srv, model)}|${dim}|${parent ?? ""}`;
  if (!kidsCache[k]) kidsCache[k] = rpc(srv, "dimension_children", {model, dimension: dim, ...(parent ? {parent} : {}), limit: 500}).catch((e) => { delete kidsCache[k]; throw e; });
  return kidsCache[k];
}
async function factsOf(srv, model, dim, names) {
  const out = [];
  for (let i = 0; i < names.length; i += 500) out.push(...(await rpc(srv, "dimension_children", {model, dimension: dim, elements: names.slice(i, i + 500), limit: 500})).elements);
  return out;
}
// A subset's members, read through a cube with the dimension: the cube's other dimensions take the
// titles given, else their first top element (membership does not depend on them).
async function subsetMembers(srv, model, cube, titles, dim, subset) {
  const d = await describe(srv.id, model);
  const filter = {};
  for (const dn of (d.cubes.find((x) => x.name === cube) || {dimensions: []}).dimensions) {
    if (dn === dim) continue;
    filter[dn] = titles[dn] || ((await kidsOf(srv, model, dn, null)).elements[0] || {}).name;
  }
  const r = await rpc(srv, "read_slice", {model, cube, rows: {dimension: dim, subset}, filter, include_empty: true, limit: 500});
  return r.rows.map((x) => x.row);
}

// A title with no element: describe_model gives no default for a dimension with several tops and
// sends no outline for a big one, so the title is the dimension's first top element, asked of the
// server (as an axis starts). Each pivot is asked once; a dimension with no elements stays blank.
const titlesAsked = new Set();
function drawData(d, p, c) {
  const srv = serverById(p.sid), pv = pivotFor(p, c, d), dims = c.dimensions;
  const blank = dims.filter((dn) => !pv.titles[dn]);
  if (blank.length && !titlesAsked.has(pv.key)) {
    titlesAsked.add(pv.key);
    $("#pane").innerHTML = held("pv-box", "padding:12px");
    const ticket = drawn;
    Promise.all(blank.map(async (dn) => { pv.titles[dn] = ((await kidsOf(srv, p.model, dn, null)).elements[0] || {}).name || ""; }))
      .catch(() => {})
      .finally(() => { savePivot(pv); if (ticket === drawn && state.tab.cube === "Data") drawData(d, p, c); });
    return;
  }
  const dimOf = (n) => d.dimensions.find((x) => x.name === n);
  const titleDims = dims.filter((x) => !pv.rows.includes(x) && !pv.cols.includes(x));
  const pill = (dn, where) => where === "titles"
    ? `<span class="pillwrap"><button class="chip pill" draggable="true" data-dim="${esc(dn)}" data-pick="title" title="Choose the element">⠿ ${esc(dn)}${pv.sel[dn] && pv.sel[dn].kind === "subset" ? ` ⊂ ${esc(pv.sel[dn].subset)}` : ""}: <b data-tname="${esc(dn)}">${esc(pv.titles[dn])}</b>${pv.show[dn] ? ` <span class="tsmall">as ${esc(pv.show[dn])}</span>` : ""} ▾</button></span>`
    : `<span class="pillwrap"><button class="chip pill on" draggable="true" data-dim="${esc(dn)}" data-pick="axis" title="Choose elements">⠿ ${esc(dn)}${pv.sel[dn] && pv.sel[dn].kind === "subset" ? ` ⊂ ${esc(pv.sel[dn].subset)}` : pv.sel[dn] && pv.sel[dn].kind === "list" ? ` (${pv.sel[dn].list.length})` : ""}${pv.show[dn] ? ` as ${esc(pv.show[dn])}` : ""}</button><button class="pillmenu" data-menu="${esc(dn)}" aria-label="Options for ${esc(dn)}" title="Show as, order, subsets, move">▾</button></span>`;
  $("#pane").innerHTML = `<div class="row" style="margin-bottom:10px"><span class="zlabel">View</span><select disabled aria-label="View"><option>(default layout)</option></select>
      <button class="btn2" disabled>Save</button><button class="btn2" disabled>Save as…</button><button class="btn2" disabled>Delete</button><span class="tag soon">views come later</span>
      <span style="flex:1"></span><button class="btn2" id="pv-export" title="Every row of this view as CSV, totals included (up to 1,000,000 cells for now)">⤓ Export view</button><button class="btn2" id="pv-max">${state.maximised ? "⤡ Exit full view" : "⤢ Maximise"}</button></div>
    ${pv.area ? `<div class="from" style="margin-bottom:8px">Showing the area of the rule: <b>${esc(pv.area)}</b>. Change the titles to look around.</div>` : ""}
    <div class="titles" data-drop="titles"><span class="zlabel">Titles</span>${titleDims.map((x) => pill(x, "titles")).join("")}<span class="guide hidden" data-guide="titles"><i></i>drop to make it a title</span></div>
    <div class="row" style="margin:8px 0;font-size:13px;color:var(--muted)"><label class="row" style="gap:6px"><input type="checkbox" id="pv-suppress"${pv.suppress ? " checked" : ""}> Suppress zeros (rows and columns)</label>
      <span id="pv-count"></span><span style="flex:1"></span>
      <span class="legend"><span><span class="sw"></span>input</span><span><span class="sw" style="background:var(--rule)"></span>rule</span><span><b>bold</b> total</span><span>right-click a value for its properties</span></span></div>
    <div class="gridwrap"><div class="gridbox pvbox" id="pv-box">${held("pv-box", "padding:12px")}</div><div class="rowedge hidden" id="pv-edge" title="Drag to make the row headings wider or narrower; double-click to fit them again" role="separator" aria-orientation="vertical" aria-label="Row heading width"></div></div><div id="pv-pages" class="row" style="margin-top:8px"></div>`;
  $("#pv-export").onclick = (ev) => exportView(ev.target);
  $("#pv-max").onclick = () => { state.maximised = !state.maximised; document.body.classList.toggle("maxed", state.maximised); showTreeButton(); drawData(d, p, c); };
  $("#pv-suppress").onchange = () => { pv.suppress = $("#pv-suppress").checked; pv.page = 0; savePivot(pv); grid(); };
  const pane = $("#pane");

  // ----- members of an axis dimension: its base (top elements, a list, or a subset), totals opened in place
  const itemsOf = async (dn) => {
    const s = pv.sel[dn] || {kind: "top"};
    let base;
    if (s.kind === "list") base = await factsOf(srv, p.model, dn, s.list);
    else if (s.kind === "subset") base = await factsOf(srv, p.model, dn, await subsetMembers(srv, p.model, c.name, pv.titles, dn, s.subset));
    else base = (await kidsOf(srv, p.model, dn, null)).elements;
    const sortIt = (xs) => pv.order[dn] === "az" ? [...xs].sort((a, b) => a.name.localeCompare(b.name, undefined, {numeric: true})) : xs;
    const out = [];
    const walk = async (e, depth) => {
      const open = !!(pv.open[dn] && pv.open[dn][e.name]);
      out.push({dim: dn, name: e.name, depth, children: e.children, weight: e.weight, open});
      if (open && e.children) for (const k of sortIt((await kidsOf(srv, p.model, dn, e.name)).elements)) await walk(k, depth + 1);
    };
    for (const e of sortIt(base)) await walk(e, 0);
    return out;
  };
  const cart = (lists) => lists.reduce((acc, xs) => acc.flatMap((t) => xs.map((x) => [...t, x])), [[]]);
  // attribute values for "show as"
  const attrVals = {};
  const labels = async (dn, names) => {
    const a = pv.show[dn];
    if (!a) return;
    const dim = dimOf(dn);
    const need = names.filter((n) => !((attrVals[dn] ||= {}) && n in attrVals[dn]));
    for (let i = 0; i < need.length; i += 500) {
      const r = await rpc(srv, "read_cells", {model: p.model, cube: dim.attribute_cube, cells: need.slice(i, i + 500).map((n) => ({[dn]: n, [dim.attribute_cube + "_"]: a}))});
      r.cells.forEach((x, k) => { attrVals[dn][need[i + k]] = x.value; });
    }
  };
  const nameOf = (x) => { const v = pv.show[x.dim] && attrVals[x.dim] && attrVals[x.dim][x.name]; return v === null || v === undefined || v === "" ? x.name : String(v); };
  // title pills shown as an attribute: its value in place of the name
  for (const dn of titleDims.filter((x) => pv.show[x])) {
    labels(dn, [pv.titles[dn]]).then(() => {
      const b = $(`#pane [data-tname="${CSS.escape(dn)}"]`);
      if (b) { b.textContent = nameOf({dim: dn, name: pv.titles[dn]}); b.title = pv.titles[dn]; }
    }).catch(() => {});
  }

  let rowsT = [], colsT = [], values = new Map(), shownRows = [];
  // the selected value cell, by its row's and column's element names, so a redraw (opening a
  // total, sorting) keeps it selected where its row and column still show
  let picked = null;
  const keyOf = (xs) => (xs || []).map((x) => x.name).join("\u001f");
  const pick = (td) => {
    pane.querySelectorAll("td.sel").forEach((x) => x.classList.remove("sel"));
    td.classList.add("sel");
    picked = {r: td.parentElement.dataset.rk, c: keyOf(colsT[+td.dataset.ci])};
  };
  const cellOf = (r, col) => { const cell = {...pv.titles}; for (const x of [...r, ...col]) cell[x.dim] = x.name; for (const k of Object.keys(cell)) if (!dims.includes(k)) delete cell[k]; return cell; };
  const read = async (pairs) => {
    for (let i = 0; i < pairs.length; i += 500) {
      const chunk = pairs.slice(i, i + 500);
      const r = await rpc(srv, "read_grid", {model: p.model, cube: c.name, cells: chunk.map(([r, col]) => cellOf(r, col)), locale: gridLocale()});
      r.cells.forEach((x, k) => values.set(chunk[k][2], x));
    }
  };
  // Export view: every row of the pivot (not just this page), totals as shown, empty rows left out
  // when suppression is on; titles as leading columns. Read through the grid, 500 cells a call.
  const exportView = async (btn) => {
    const label = btn.textContent;
    btn.disabled = true;
    try {
      const rowLists = await Promise.all(pv.rows.map(itemsOf)), colLists = await Promise.all(pv.cols.map(itemsOf));
      const R = cart(rowLists), C = pv.cols.length ? cart(colLists) : [[]];
      if (R.length * C.length > 1000000) throw new Error(`This view has ${fmtNum(R.length * C.length)} cells; the Explorer exports views of up to 1,000,000 cells for now. Narrow it with the titles or the pickers.`);
      const head = [...titleDims, ...pv.rows, ...(pv.cols.length ? C.map((col) => col.map((x) => x.name).join(" / ")) : ["value"])];
      const rows = [head], liveCols = new Set(), lead = titleDims.length + pv.rows.length;
      const step = Math.max(1, Math.floor(500 / C.length));
      for (let i = 0; i < R.length; i += step) {
        const batch = R.slice(i, i + step);
        const cells = batch.flatMap((r) => C.map((col) => cellOf(r, col)));
        const got = (await rpc(srv, "read_grid", {model: p.model, cube: c.name, cells})).cells;
        batch.forEach((r, bi) => {
          const vals = C.map((_, ci) => got[bi * C.length + ci]);
          if (pv.suppress && !vals.some(filled)) return;
          vals.forEach((v, ci) => { if (filled(v)) liveCols.add(ci); });
          rows.push([...titleDims.map((t) => pv.titles[t]), ...r.map((x) => x.name), ...vals.map((v) => v && v.kind !== "error" ? v.value : "")]);
        });
        btn.textContent = `Exporting… ${Math.round(100 * Math.min(i + step, R.length) / R.length)}%`;
      }
      // with suppression on, a column empty (or zero) in every exported row is left out
      const keepCol = (k) => k < lead || !pv.suppress || !pv.cols.length || liveCols.size === 0 || liveCols.has(k - lead);
      const lines = rows.map((row) => row.filter((_, k) => keepCol(k)).map(csvField).join(","));
      save(`${p.model} - ${c.name} view.csv`, lines.join("\n") + "\n");
      toast(`Exported ${esc(plural(lines.length - 1, "row"))} of the view.`);
    } catch (e) { toast(esc(e.message), true); }
    btn.disabled = false; btn.textContent = label;
  };
  // Zero suppression: a cell counts as empty when it has no value or its number is zero
  // (rule cells that calculate to nothing read as empty too).
  const filled = (v) => !!v && v.value !== null && v.value !== "" && !(v.kind !== "error" && Number(v.value) === 0);
  const grid = async () => {
    const box = $("#pv-box");
    try {
      const rowLists = await Promise.all(pv.rows.map(itemsOf)), colLists = await Promise.all(pv.cols.map(itemsOf));
      rowsT = cart(rowLists);
      colsT = cart(colLists);
      const colsCut = colsT.length > COLS_MAX;
      if (colsCut) colsT = colsT.slice(0, COLS_MAX);
      for (const [dn, xs] of [...pv.rows.map((x, i) => [x, rowLists[i]]), ...pv.cols.map((x, i) => [x, colLists[i]])]) await labels(dn, xs.map((x) => x.name));
      // rows for this page: scan candidates (reading their values) until a page is full
      values = new Map();
      const want = (pv.page + 1) * ROWS_SHOWN;
      const keep = [];
      let scanned = 0;
      const width = colsT.length || 1;
      const step = Math.max(1, Math.floor(500 / width));
      while (keep.length < want && scanned < rowsT.length && scanned < SCAN_MAX) {
        const batch = rowsT.slice(scanned, Math.min(scanned + step, rowsT.length));
        const pairs = [];
        batch.forEach((r, bi) => (colsT.length ? colsT : [[]]).forEach((col, ci) => pairs.push([r, col, `${scanned + bi}|${ci}`])));
        await read(pairs);
        batch.forEach((r, bi) => {
          const ri = scanned + bi;
          const vals = (colsT.length ? colsT : [[]]).map((_, ci) => values.get(`${ri}|${ci}`));
          if (!pv.suppress || vals.some(filled)) keep.push({ri, r, vals});
        });
        scanned += batch.length;
      }
      let page = keep.slice(pv.page * ROWS_SHOWN, want);
      // A sort is kept by its column's element names (before Nov 27, by the column's place, which
      // pointed at another column once columns opened or closed): one no longer shown is dropped.
      if (pv.sort && pv.sort.col !== "name" && !colsT.some((col) => keyOf(col) === pv.sort.col)) { pv.sort = null; savePivot(pv); }
      if (pv.sort) {
        const ci = pv.sort.col === "name" ? -1 : colsT.findIndex((col) => keyOf(col) === pv.sort.col), dir = pv.sort.dir;
        const num = (v) => v && v.value !== null && v.value !== "" ? Number(v.value) : -Infinity;
        const cmp = (a, b, k) => ci < 0 ? dir * nameOf(a.r[k]).localeCompare(nameOf(b.r[k]), undefined, {numeric: true}) : dir * (num(a.vals[ci]) - num(b.vals[ci]));
        // Sorted within the outline: each row dimension's elements are sorted among their siblings
        // (by the row where the dimensions after it are at their first element), and a total's
        // children stay right below it.
        const tree = (rows, k) => {
          if (k >= pv.rows.length || rows.length < 2) return rows;
          const groups = [];
          for (const row of rows) {
            const last = groups[groups.length - 1];
            if (last && last.x.name === row.r[k].name && last.x.depth === row.r[k].depth) last.rows.push(row);
            else groups.push({x: row.r[k], rows: [row], kids: []});
          }
          const roots = [], stack = [];
          for (const g of groups) {
            while (stack.length && stack[stack.length - 1].x.depth >= g.x.depth) stack.pop();
            (stack.length ? stack[stack.length - 1].kids : roots).push(g);
            stack.push(g);
          }
          const out = [];
          const emit = (list) => {
            for (const g of [...list].sort((a, b) => cmp(a.rows[0], b.rows[0], k))) { out.push(...tree(g.rows, k + 1)); emit(g.kids); }
          };
          emit(roots);
          return out;
        };
        page = tree(page, 0);
      }
      shownRows = page;
      // columns: with suppression on, only those with a value in a row shown (all when none has)
      let colIdx = colsT.map((_, ci) => ci);
      if (pv.suppress && colsT.length && page.length) {
        const live = colIdx.filter((ci) => page.some((row) => filled(row.vals[ci])));
        if (live.length) colIdx = live;
      }
      const colsV = colIdx.map((ci) => colsT[ci]);
      const more = keep.length >= want && (scanned < rowsT.length);
      const capped = scanned >= SCAN_MAX && scanned < rowsT.length;
      $("#pv-count").textContent = `${fmtNum(page.length)} rows shown${pv.page ? ` (page ${pv.page + 1})` : ""} · ${fmtNum(rowsT.length)} row combinations${colsCut ? ` · first ${COLS_MAX} columns` : ""}${capped ? ` · searched the first ${fmtNum(SCAN_MAX)}` : ""}`;
      // the sort shows here too: its column may be off to the right
      if (pv.sort) {
        const col = pv.sort.col === "name" ? null : colsT.find((x) => keyOf(x) === pv.sort.col);
        const what = col ? col.map(nameOf).join(" › ") : "name";
        const how = col ? (pv.sort.dir > 0 ? "smallest first" : "largest first") : (pv.sort.dir > 0 ? "A → Z" : "Z → A");
        $("#pv-count").insertAdjacentHTML("beforeend", ` · <span class="sorted">sorted by <b>${esc(what)}</b>, ${how}, within each total <button class="sortb" data-sort="clear" title="Show the outline's own order again">✕ clear sort</button></span>`);
      }
      $("#pv-pages").innerHTML = (pv.page ? `<button class="btn2" data-page="-1">‹ previous ${ROWS_SHOWN}</button>` : "") + (more ? `<button class="btn2" data-page="1">next ${ROWS_SHOWN} ›</button>` : "");
      // header: one row per column dimension, the column pills above them
      const arrow = (k) => pv.sort && pv.sort.col === (k === "name" ? k : keyOf(colsT[k])) ? (pv.sort.dir > 0 ? "↑" : "↓") : "↕";
      const caret = (x) => x.children ? `<button class="exp" data-exp="${esc(x.dim)}" data-name="${esc(x.name)}" aria-label="${x.open ? "Close" : "Open"} ${esc(x.name)}">${x.open ? "▾" : "▸"}</button>` : "";
      const nR = pv.rows.length, nC = Math.max(colsV.length, 1);
      let html = `<table class="grid pv"><thead><tr><th class="corner" colspan="${nR}"></th><th colspan="${nC}" class="colstrip" data-drop="cols"><div class="stripin"><span class="zlabel">Columns</span>${pv.cols.map((x) => pill(x, "axis")).join("")}<span class="guide hidden" data-guide="cols"><i></i>add as column dimension ${pv.cols.length + 1}</span></div></th></tr>`;
      pv.cols.forEach((dn, k) => {
        html += `<tr>${k === pv.cols.length - 1 ? `<th class="corner" colspan="${nR}" data-drop="rows"><div class="row" style="gap:6px"><span class="zlabel">Rows</span>${pv.rows.map((x) => pill(x, "axis")).join("")}<span class="guide hidden" data-guide="rows"><i></i>row dimension ${pv.rows.length + 1}</span></div><button class="sortb" data-sort="name">sort by name ${arrow("name")}</button></th>` : `<th class="corner" colspan="${nR}"></th>`}`;
        let j = 0;
        while (j < colsV.length) {
          let span = 1;
          if (k < pv.cols.length - 1) while (j + span < colsV.length && colsV[j + span].slice(0, k + 1).every((x, i) => x.name === colsV[j][i].name)) span++;
          const x = colsV[j][k], ci = colIdx[j];
          html += `<th colspan="${span}" class="${x.depth ? "sub" : ""}" title="${esc(nameOf(x))}"><span class="colhead">${caret(x)}${k === pv.cols.length - 1 ? `<button class="sortb" data-sort="${ci}">${esc(nameOf(x))}${wbadge(x.weight)} ${arrow(ci)}</button>` : `${esc(nameOf(x))}${wbadge(x.weight)}`}</span></th>`;
          j += span;
        }
        html += `</tr>`;
      });
      if (!pv.cols.length) html += `<tr><th class="corner" colspan="${nR}" data-drop="rows"><div class="row" style="gap:6px"><span class="zlabel">Rows</span>${pv.rows.map((x) => pill(x, "axis")).join("")}</div><button class="sortb" data-sort="name">sort by name ${arrow("name")}</button></th><th>Value</th></tr>`;
      html += `</thead><tbody>`;
      let prev = [];
      for (const row of page) {
        html += `<tr data-rk="${esc(keyOf(row.r))}">${row.r.map((x, k) => {
          const same = k < row.r.length - 1 && prev[k] && prev.slice(0, k + 1).every((y, j) => y.name === row.r[j].name);
          return `<th style="padding-left:${8 + x.depth * 18}px" title="${esc(nameOf(x))}"${x.children ? ` class="tot"` : ""}>${same ? "" : `${caret(x) || `<span class="expsp"></span>`}${esc(nameOf(x))}${wbadge(x.weight)}`}</th>`;
        }).join("")}${(colsT.length ? colIdx : [0]).map((ci) => [row.vals[ci], ci]).map(([v, ci]) => `<td class="${v ? v.kind : ""}" data-ri="${row.ri}" data-ci="${ci}"${v && v.text != null && v.text !== String(v.value) ? ` title="${esc(String(v.value))}"` : ""}>${v && v.value !== null ? esc(v.text != null ? v.text : typeof v.value === "number" ? v.value.toPrecision(6) : v.value) : ""}</td>`).join("")}</tr>`;
        prev = row.r;
      }
      html += `</tbody></table>${page.length ? "" : `<p class="muted" style="padding:12px;margin:0">No ${pv.suppress ? "rows with values" : "rows"} here.</p>`}`;
      box.innerHTML = `<style id="pv-fit"></style>` + html;
      if (picked) for (const td of box.querySelectorAll("td[data-ci]")) {
        if (td.parentElement.dataset.rk === picked.r && keyOf(colsT[+td.dataset.ci]) === picked.c) { td.classList.add("sel"); break; }
      }
      fitGrid();
    } catch (e) { box.innerHTML = fail(e); }
  };
  // Frozen headings: the box scrolls (both ways) under its column headings (sticky thead) and
  // row headings (sticky, each row dimension's column left of the next). The edge between the
  // row headings and the data drags to set their width (pv.widths, per row dimension).
  const fitGrid = () => {
    const box = $("#pv-box"), edge = $("#pv-edge"), style = $("#pv-fit");
    if (!box || !style) return;
    pv.widths ||= {};
    const first = box.querySelector("tbody tr");
    const css = (lefts) => pv.rows.map((dn, k) => {
      const w = pv.widths[dn];
      return `#pv-box table.pv tbody th:nth-child(${k + 1}) { left: ${lefts[k]}px;${w ? ` width: ${w}px; min-width: ${w}px; max-width: ${w}px;` : ""} }`;
    }).join("\n");
    // widths first, then the lefts measured from them
    style.textContent = css(pv.rows.map(() => 0));
    if (!first) { edge.classList.add("hidden"); return; }
    const ths = [...first.children].slice(0, pv.rows.length);
    const lefts = [];
    let x = 0;
    for (const th of ths) { lefts.push(x); x += th.getBoundingClientRect().width; }
    // the Columns label and pills stay in view beside the row headings when the grid scrolls sideways
    style.textContent = css(lefts) + `\n#pv-box th.colstrip .stripin { left: ${x + 10}px; }`;
    edge.classList.remove("hidden");
    edge.style.left = (box.offsetLeft + x - 3) + "px";
    edge.style.top = box.offsetTop + "px";
    edge.style.height = Math.min(box.clientHeight, box.querySelector("table").getBoundingClientRect().height) + "px";
  };
  {
    const edge = $("#pv-edge");
    edge.onpointerdown = (ev) => {
      const box = $("#pv-box"), first = box && box.querySelector("tbody tr");
      if (!first) return;
      ev.preventDefault();
      edge.setPointerCapture(ev.pointerId);
      edge.classList.add("dragging");
      // the last row dimension's column takes the change, the others keep what they show now
      const ths = [...first.children].slice(0, pv.rows.length);
      pv.widths ||= {};
      ths.forEach((th, k) => { if (!pv.widths[pv.rows[k]]) pv.widths[pv.rows[k]] = Math.round(th.getBoundingClientRect().width); });
      const last = pv.rows[pv.rows.length - 1], start = ev.clientX, w0 = pv.widths[last];
      edge.onpointermove = (e) => { pv.widths[last] = Math.max(60, Math.min(900, w0 + e.clientX - start)); fitGrid(); };
      edge.onpointerup = () => { edge.onpointermove = edge.onpointerup = null; edge.classList.remove("dragging"); savePivot(pv); };
    };
    edge.ondblclick = () => { pv.widths = {}; savePivot(pv); fitGrid(); };
  }
  window.onresize = () => { if ($("#pv-box")) fitGrid(); };
  pageFirst($("#pv-box"));
  // Opening or closing a total keeps its row where it was on the screen; its children open below it.
  // When the opened rows would fall below what shows, the grid (or the page) scrolls up just
  // enough to show them, but never so far that the opened row leaves the top.
  const keepRow = async (rk, redraw) => {
    const box = $("#pv-box"), trs = () => [...box.querySelectorAll("tbody tr")];
    const before = trs().find((tr) => tr.dataset.rk === rk), y0 = before && before.getBoundingClientRect().top, n0 = trs().length;
    await redraw();
    const all = trs(), i = all.findIndex((tr) => tr.dataset.rk === rk), after = all[i];
    if (y0 === undefined || !after) return;
    box.scrollTop += after.getBoundingClientRect().top - y0;
    const shift = after.getBoundingClientRect().top - y0;
    if (Math.abs(shift) > 0.5) scrollBy(0, shift);
    const added = all.length - n0;
    if (added <= 0) return;
    const last = all[Math.min(all.length - 1, i + added)].getBoundingClientRect(), head = box.querySelector("thead").getBoundingClientRect();
    const bottom = Math.min(box.getBoundingClientRect().top + box.clientHeight, innerHeight);
    const over = Math.min(last.bottom - bottom, after.getBoundingClientRect().top - Math.max(head.bottom, 0));
    if (over <= 0.5) return;
    const room = box.scrollHeight - box.clientHeight - box.scrollTop, inBox = Math.min(over, room);
    box.scrollTop += inBox;
    if (over > inBox) scrollBy(0, over - inBox);
  };

  // ----- moving dimensions: drag a pill onto Titles, the row corner or the column strip
  const move = (dn, where) => {
    const rows = pv.rows.filter((x) => x !== dn), cols = pv.cols.filter((x) => x !== dn);
    if (where === "rows") rows.push(dn);
    if (where === "cols") cols.push(dn);
    if (!rows.length) return;
    pv.rows = rows; pv.cols = cols; pv.page = 0; pv.sort = null; savePivot(pv); drawData(d, p, c);
  };
  // dropped on another pill: the two swap places (titles, rows or columns, in order)
  const swap = (a, b) => {
    const at = (dn) => pv.rows.includes(dn) ? ["rows", pv.rows.indexOf(dn)] : pv.cols.includes(dn) ? ["cols", pv.cols.indexOf(dn)] : ["titles", -1];
    const [wa, ia] = at(a), [wb, ib] = at(b);
    if (wa === "titles" && wb === "titles") return;
    const rows = [...pv.rows], cols = [...pv.cols], put = (where, i, dn) => { if (where === "rows") rows[i] = dn; if (where === "cols") cols[i] = dn; };
    put(wa, ia, b); put(wb, ib, a);
    pv.rows = rows; pv.cols = cols; pv.page = 0; pv.sort = null; savePivot(pv); drawData(d, p, c);
  };
  // dropped at a pill's left or right edge on Rows or Columns: put before or after it there
  const insert = (dn, onto, after) => {
    const where = pv.rows.includes(onto) ? "rows" : "cols";
    const rows = pv.rows.filter((x) => x !== dn), cols = pv.cols.filter((x) => x !== dn);
    const list = where === "rows" ? rows : cols;
    list.splice(list.indexOf(onto) + (after ? 1 : 0), 0, dn);
    if (!rows.length) return;
    pv.rows = rows; pv.cols = cols; pv.page = 0; pv.sort = null; savePivot(pv); drawData(d, p, c);
  };
  let dragged = null;
  const clearSwap = () => pane.querySelectorAll(".pill.swap, .pill.ins-before, .pill.ins-after").forEach((x) => x.classList.remove("swap", "ins-before", "ins-after"));
  // where on a pill: the outer quarters of an axis pill insert, the middle swaps
  const spot = (pill, ev) => {
    if (pill.dataset.pick !== "axis") return "swap";
    const r = pill.getBoundingClientRect(), x = (ev.clientX - r.left) / Math.max(r.width, 1);
    return x < 0.25 ? "ins-before" : x > 0.75 ? "ins-after" : "swap";
  };
  pane.ondragstart = ((ev) => { const b = ev.target.closest("[data-dim]"); if (b) { dragged = b.dataset.dim; ev.dataTransfer.setData("text/plain", b.dataset.dim); ev.dataTransfer.effectAllowed = "move"; } });
  pane.ondragend = (() => { dragged = null; clearSwap(); });
  pane.ondragover = ((ev) => {
    const onto = ev.target.closest(".pill[data-dim]");
    clearSwap();
    if (onto && dragged && onto.dataset.dim !== dragged && !(onto.dataset.pick === "title" && !pv.rows.includes(dragged) && !pv.cols.includes(dragged))) {
      onto.classList.add(spot(onto, ev));
      pane.querySelectorAll("[data-drop]").forEach((x) => x.classList.remove("over"));
      pane.querySelectorAll("[data-guide]").forEach((g) => g.classList.add("hidden"));
      ev.preventDefault();
      return;
    }
    const z = ev.target.closest("[data-drop]");
    pane.querySelectorAll("[data-drop]").forEach((x) => x.classList.toggle("over", x === z));
    pane.querySelectorAll("[data-guide]").forEach((g) => g.classList.toggle("hidden", !z || g.dataset.guide !== z.dataset.drop));
    if (z) ev.preventDefault();
  });
  pane.ondragleave = ((ev) => { if (!ev.relatedTarget || !pane.contains(ev.relatedTarget)) pane.querySelectorAll("[data-drop]").forEach((x) => x.classList.remove("over")); });
  pane.ondrop = ((ev) => {
    const dn = ev.dataTransfer.getData("text/plain") || dragged;
    const onto = ev.target.closest(".pill.swap[data-dim], .pill.ins-before[data-dim], .pill.ins-after[data-dim]");
    const how = onto ? (onto.classList.contains("ins-before") ? "before" : onto.classList.contains("ins-after") ? "after" : "swap") : null;
    clearSwap(); dragged = null;
    if (onto && dn && onto.dataset.dim !== dn) { ev.preventDefault(); return how === "swap" ? swap(dn, onto.dataset.dim) : insert(dn, onto.dataset.dim, how === "after"); }
    const z = ev.target.closest("[data-drop]"); if (!z) return; ev.preventDefault(); move(dn, z.dataset.drop);
  });

  pane.onclick = ((ev) => {
    const exp = ev.target.closest("[data-exp]");
    if (exp) {
      const o = (pv.open[exp.dataset.exp] ||= {}); o[exp.dataset.name] = !o[exp.dataset.name]; savePivot(pv);
      const tr = exp.closest("tbody tr");
      return tr ? keepRow(tr.dataset.rk, grid) : grid();
    }
    const s = ev.target.closest("[data-sort]");
    if (s && s.dataset.sort === "clear") { pv.sort = null; savePivot(pv); return grid(); }
    if (s) { const k = s.dataset.sort === "name" ? "name" : keyOf(colsT[+s.dataset.sort]); pv.sort = pv.sort && pv.sort.col === k ? (pv.sort.dir === (k === "name" ? 1 : -1) ? {col: k, dir: -pv.sort.dir} : null) : {col: k, dir: k === "name" ? 1 : -1}; savePivot(pv); return grid(); }
    const pg = ev.target.closest("#pv-pages [data-page]");
    if (pg) { pv.page = Math.max(0, pv.page + +pg.dataset.page); return grid(); }
    const pk = ev.target.closest("[data-pick]");
    if (pk) {
      const dn = pk.dataset.dim, r = pk.getBoundingClientRect();
      if (pk.dataset.pick === "title") return picker({srv, p, c, d, dim: dimOf(dn), multi: false, x: r.left, y: r.bottom + 6, titles: pv.titles, current: pv.titles[dn], show: pv.show[dn], check: valuesIn(dn), zeros: pv.suppress,
        onShow: (a) => { if (a) pv.show[dn] = a; else delete pv.show[dn]; savePivot(pv); shownChanged = true; },
        onClose: () => { if (shownChanged) drawData(d, p, c); },
        subset: pv.sel[dn] && pv.sel[dn].kind === "subset" ? pv.sel[dn].subset : null,
        onSubset: (sub) => { if (sub) pv.sel[dn] = {kind: "subset", subset: sub}; else delete pv.sel[dn]; savePivot(pv); },
        onPick: (name) => { pv.titles[dn] = name; pv.area = null; savePivot(pv); drawData(d, p, c); }});
      return axisPicker(dn, r);
    }
    const m = ev.target.closest("[data-menu]");
    if (m) { const r = m.getBoundingClientRect(); return axisMenu(m.dataset.menu, r.left, r.bottom + 4); }
    const td = ev.target.closest("td[data-ri]");
    if (td) pick(td);
  });
  pane.oncontextmenu = ((ev) => {
    const pl = ev.target.closest("[data-pick=axis]");
    if (pl) { ev.preventDefault(); return axisMenu(pl.dataset.dim, ev.clientX, ev.clientY); }
    const td = ev.target.closest("td[data-ri]");
    if (!td) return;
    ev.preventDefault();
    pick(td);
    const row = shownRows.find((x) => x.ri === +td.dataset.ri);
    cellWindow(p, c.name, cellOf(row.r, colsT[+td.dataset.ci] || []), ev.clientX, ev.clientY, td);
  });
  // Zero suppression in the pickers: which of some elements of dn have a value in this view, with
  // the titles as chosen and every other axis dimension at the elements on the grid (before any
  // total is opened: a total covers what is under it). null when the grid has too many
  // combinations to check; answers kept while the picker is open.
  const PICK_COMBOS_MAX = 60;
  const valuesIn = (dn) => {
    let combos = null;
    const known = new Map();
    return async (names) => {
      combos ||= (async () => {
        const lists = [];
        for (const ax of [...pv.rows, ...pv.cols]) {
          if (ax === dn) continue;
          const s = pv.sel[ax] || {kind: "top"};
          const xs = s.kind === "list" ? s.list : s.kind === "subset" ? await subsetMembers(srv, p.model, c.name, pv.titles, ax, s.subset) : (await kidsOf(srv, p.model, ax, null)).elements.map((x) => x.name);
          lists.push(xs.map((name) => ({dim: ax, name})));
        }
        return cart(lists);
      })();
      const all = await combos;
      if (all.length > PICK_COMBOS_MAX) return null;
      const need = names.filter((n) => !known.has(n)), cells = [], whose = [];
      for (const n of need) {
        known.set(n, false);
        for (const combo of all) {
          const cell = {...pv.titles, [dn]: n};
          for (const x of combo) cell[x.dim] = x.name;
          for (const k of Object.keys(cell)) if (!dims.includes(k)) delete cell[k];
          cells.push(cell); whose.push(n);
        }
      }
      for (let i = 0; i < cells.length; i += 500) {
        const r = await rpc(srv, "read_grid", {model: p.model, cube: c.name, cells: cells.slice(i, i + 500)});
        r.cells.forEach((x, k) => { if (filled(x)) known.set(whose[i + k], true); });
      }
      return new Set(names.filter((n) => known.get(n)));
    };
  };
  const axisPicker = async (dn, r) => {
    const s = pv.sel[dn] || {kind: "top"};
    let names;
    try {
      names = s.kind === "list" ? s.list : s.kind === "subset" ? await subsetMembers(srv, p.model, c.name, pv.titles, dn, s.subset) : (await kidsOf(srv, p.model, dn, null)).elements.map((x) => x.name);
    } catch (e) { names = []; }
    picker({srv, p, c, d, dim: dimOf(dn), multi: true, x: r.left, y: r.bottom + 6, titles: pv.titles, chosen: names, subset: s.kind === "subset" ? s.subset : null, show: pv.show[dn], check: valuesIn(dn), zeros: pv.suppress,
      onShow: (a) => { if (a) pv.show[dn] = a; else delete pv.show[dn]; savePivot(pv); shownChanged = true; },
      onSubset: (sub) => { if (sub) pv.sel[dn] = {kind: "subset", subset: sub}; else delete pv.sel[dn]; pv.open[dn] = {}; pv.page = 0; savePivot(pv); drawData(d, p, c); },
      onApply: (list) => { pv.sel[dn] = {kind: "list", list}; pv.open[dn] = {}; pv.page = 0; savePivot(pv); drawData(d, p, c); },
      onClose: () => { if (shownChanged) drawData(d, p, c); }});
  };
  let shownChanged = false;
  const axisMenu = (dn, x, y) => {
    const dim = dimOf(dn), attrs = (dim.attributes || []).map((a) => a.name);
    menu(x, y, dn, [
      ["☑ Choose elements…", () => axisPicker(dn, {left: x, bottom: y})],
      ["⊂ Use a subset…", () => { picker({srv, p, c, d, dim, multi: true, x, y: y + 6, titles: pv.titles, chosen: [], mode: "subsets", subset: pv.sel[dn] && pv.sel[dn].subset,
        onSubset: (sub) => { if (sub) pv.sel[dn] = {kind: "subset", subset: sub}; else delete pv.sel[dn]; pv.open[dn] = {}; savePivot(pv); drawData(d, p, c); }, onApply: () => {}}); }],
      ["↺ Back to the top elements", () => { delete pv.sel[dn]; pv.open[dn] = {}; savePivot(pv); drawData(d, p, c); }],
      [`${pv.show[dn] ? "○" : "●"} Show element names`, () => { delete pv.show[dn]; savePivot(pv); drawData(d, p, c); }],
      ...attrs.map((a) => [`${pv.show[dn] === a ? "●" : "○"} Show attribute ${a}`, () => { pv.show[dn] = a; savePivot(pv); drawData(d, p, c); }]),
      [`${pv.order[dn] === "az" ? "●" : "○"} Order A to Z`, () => { pv.order[dn] = "az"; savePivot(pv); grid(); }],
      [`${pv.order[dn] === "az" ? "○" : "●"} Hierarchy order`, () => { delete pv.order[dn]; savePivot(pv); grid(); }],
      ["↑ Back to titles", pv.rows.length + pv.cols.length > 1 && !(pv.rows.length === 1 && pv.rows[0] === dn) ? () => move(dn, "titles") : null],
      ["⇄ Swap rows and columns", pv.cols.length ? () => { [pv.rows, pv.cols] = [pv.cols, pv.rows]; pv.page = 0; pv.sort = null; savePivot(pv); drawData(d, p, c); } : null],
    ]);
  };
  grid();
}

// ----- the element picker: a movable, resizable window -----------------------------------------
// Type to find (search_elements on the server); browse the hierarchy a page at a time; levels,
// order, subsets, recent picks. A title takes one element; rows and columns take a selection.
function picker(o) {
  closeWindows();
  const {srv, p, c, dim} = o;
  const win = document.createElement("div");
  win.className = "win picker";
  win.setAttribute("role", "dialog");
  win.setAttribute("aria-label", `Choose ${dim.name} elements`);
  win.style.left = Math.max(8, Math.min(o.x, innerWidth - 400)) + "px";
  win.style.top = Math.max(8, Math.min(o.y, innerHeight - 500)) + "px";
  win.style.width = "380px"; win.style.height = Math.min(480, innerHeight - 16) + "px";
  const recentKey = `recent.${srv.id}|${p.model}|${dim.name}`;
  let q = "", level = "all", order = "tree", mode = o.mode || "elements", subset = o.subset || null, hi = 0, big = false;
  // From the Data tab: only elements with a value in the view while zero suppression is on; the
  // ≠0 button shows every element (and back). The current title and the elements chosen stay.
  let nz = !!o.check && !!o.zeros, hidden = 0;
  let open = {}, extra = {};           // browse: opened totals, and how many of a parent's children are shown
  const chosen = new Set(o.chosen || []);
  // Rows and columns (the user, Dec 29): what is on the grid shows at the top, untick to take one
  // off; Add returns it with the new ticks, Keep only returns just the ticks of this visit.
  const onGrid = [...chosen], fresh = new Set();
  let shown = [], found = 0, note = "";
  // Show: element names, or an attribute's values (names stay searchable and are shown small)
  const attrs = (dim.attributes || []).map((a) => a.name);
  let show = o.show && attrs.includes(o.show) ? o.show : "";
  const vals = {};
  const label = (n) => { const v = show && vals[show] && vals[show][n]; return v === null || v === undefined || v === "" ? null : String(v); };
  const fillVals = async (names) => {
    if (!show) return;
    const have = (vals[show] ||= {});
    const need = names.filter((n) => !(n in have));
    for (let i = 0; i < need.length; i += 500) {
      const r = await rpc(srv, "read_cells", {model: p.model, cube: dim.attribute_cube, cells: need.slice(i, i + 500).map((n) => ({[dim.name]: n, [dim.attribute_cube + "_"]: show}))});
      r.cells.forEach((x, k) => { have[need[i + k]] = x.value; });
    }
  };
  win.innerHTML = `<div class="wbar"><b>⠿ ${esc(dim.name)}${o.multi ? " on the grid" : ""}</b><span style="font-size:12px;opacity:.75">${fmtNum(dim.elements)} elements</span>
      <button class="wclose" data-w="big" style="margin-left:auto;font-size:15px" aria-label="Enlarge the picker" title="Enlarge">⤢</button><button class="wclose" data-w="close" style="margin:0" aria-label="Close">×</button></div>
    <div style="padding:8px 10px 0"><input class="tsearch" data-w="q" placeholder="Type to find: name or alias" aria-label="Find an element" style="margin:0">
      <div class="row ptools" style="margin:6px 0;gap:4px">
        <button class="ib" data-level="all" title="All levels" aria-label="All levels">≡</button><button class="ib" data-level="top" title="Top elements only" aria-label="Top elements only">⊤</button><button class="ib" data-level="leaves" title="Leaves only" aria-label="Leaves only">◦</button><span class="sep"></span>
        <button class="ib" data-order="tree" title="Hierarchy order" aria-label="Hierarchy order">⇟</button><button class="ib" data-order="az" title="Name, A to Z" aria-label="Name, A to Z">A↓</button><span class="sep"></span>
        <button class="ib" data-w="subsets" title="Subsets" aria-label="Subsets">⊂ Subsets</button>${o.check ? `<span class="sep"></span><button class="ib" data-w="nz" title="Only elements with values in this view (zero suppression); click again to show every element" aria-label="Only elements with values" aria-pressed="${nz}">≠0</button>` : ""}${attrs.length ? `<span class="sep"></span><select class="ib" data-w="show" title="Show element names or an attribute" aria-label="Show" style="max-width:130px">
          <option value="">names</option>${attrs.map((a) => `<option value="${esc(a)}"${a === show ? " selected" : ""}>${esc(a)}</option>`).join("")}</select>` : ""}</div>
      <div data-w="recent"></div><div data-w="subset"></div><div data-w="grid"></div></div>
    <div class="wbody" data-w="list" style="padding:2px 10px" role="listbox"></div>
    <div class="row" style="padding:6px 10px;border-top:1px solid var(--g-eef4f0);font-size:12px;color:var(--muted)"><span data-w="foot"></span></div>
    ${o.multi ? `<div class="row" style="padding:0 10px 8px"><button class="btn2" data-w="all" style="min-height:30px;padding:2px 10px">All shown</button><button class="btn2" data-w="none" style="min-height:30px;padding:2px 10px">None</button><button class="btn2 hidden" data-w="matches" style="min-height:30px;padding:2px 10px"></button><span style="flex:1"></span><button class="btn2" data-w="keep" style="min-height:32px;padding:3px 12px" title="Only the elements you ticked now go on the grid">Keep only</button><button class="btn" data-w="done" style="min-height:32px;padding:3px 12px" title="What is on the grid, with the elements you ticked now">Add</button></div>` : ""}`;
  $("#layer").appendChild(win);
  movable(win, $(".wbar", win));
  const $w = (n) => $(`[data-w=${n}]`, win);
  const listEl = $w("list");
  const limit = () => big ? 200 : 50;
  const api = (tool, args) => rpc(srv, tool, {model: p.model, ...args});
  const members = async (sub) => subsetMembers(srv, p.model, c.name, o.titles || {}, dim.name, sub);

  const valued = async (names) => {
    if (!nz) return names;
    const has = await o.check(names);
    if (!has) { note = "Too many combinations on the grid to check for values: every element is shown."; return names; }
    const keep = names.filter((n) => has.has(n) || n === o.current || (o.multi && chosen.has(n)));
    hidden += names.length - keep.length;
    return keep;
  };
  const load = async () => {
    note = ""; hidden = 0;
    if (mode === "subsets") return drawSubsets();
    try {
      let rows;
      if (subset) {
        const names = await valued((await members(subset)).filter((n) => !q || n.toLowerCase().includes(q.toLowerCase())));
        const facts = await factsOf(srv, p.model, dim.name, names.slice(0, limit()));
        rows = facts.map((e) => ({name: e.name, children: e.children, depth: 0}));
        found = names.length;
      } else if (q) {
        const r = await api("search_elements", {dimension: dim.name, query: q, limit: 100});
        let hits = (r.matches || []).map((m) => ({name: m.element, children: m.children || 0, depth: 0, parents: m.parents}));
        if (level === "top") hits = hits.filter((h) => !h.parents);
        if (level === "leaves") hits = hits.filter((h) => !h.children);
        const kept = new Set(await valued(hits.map((h) => h.name)));
        hits = hits.filter((h) => kept.has(h.name));
        found = hits.length;
        rows = hits.slice(0, limit());
        if ((r.matches || []).length >= 100) note = "100+ matches: keep typing to narrow.";
      } else if (level === "leaves") {
        const leaves = await members("#_Leaves"), names = await valued(leaves);
        found = names.length;
        rows = (await factsOf(srv, p.model, dim.name, names.slice(0, limit()))).map((e) => ({name: e.name, children: 0, depth: 0}));
        if (leaves.length >= 500) note = "The first 500 leaves: type to find others.";
      } else {
        rows = [];
        const walk = async (parent, depth) => {
          const r = await api("dimension_children", {dimension: dim.name, ...(parent ? {parent} : {}), limit: extra[parent ?? ""] || 50});
          const kept = new Set(await valued(r.elements.map((e) => e.name)));
          let els = r.elements.filter((e) => kept.has(e.name));
          if (order === "az") els = [...els].sort((a, b) => a.name.localeCompare(b.name, undefined, {numeric: true}));
          for (const e of els) {
            rows.push({name: e.name, children: e.children, depth, weight: e.weight});
            if (level === "all" && e.children && open[e.name]) await walk(e.name, depth + 1);
          }
          if (r.total > r.elements.length) rows.push({more: parent ?? "", depth, left: r.total - r.elements.length});
        };
        await walk(null, 0);
        found = rows.filter((x) => !x.more).length;
      }
      if (order === "az" && (q || subset || level === "leaves")) rows.sort((a, b) => a.name.localeCompare(b.name, undefined, {numeric: true}));
      await fillVals(rows.filter((x) => x.name).map((x) => x.name));
      shown = rows;
      hi = Math.min(hi, Math.max(rows.length - 1, 0));
      if (reveal) {
        // first draw: the current element is past its parent's first page; read up to 500 of them
        const at = rows.findIndex((x) => x.name === o.current);
        if (at < 0 && reveal.parent !== undefined && (extra[reveal.parent] || 50) < 500) { extra[reveal.parent] = 500; return load(); }
        if (at >= 0) hi = at;
      }
      draw();
      if (reveal) { reveal = null; const el = listEl.querySelector(".prow.picked"); if (el) el.scrollIntoView({block: "center"}); }
    } catch (e) { listEl.innerHTML = fail(e); }
  };
  const draw = () => {
    win.querySelectorAll("[data-level]").forEach((b) => b.classList.toggle("on", b.dataset.level === level));
    win.querySelectorAll("[data-order]").forEach((b) => b.classList.toggle("on", b.dataset.order === order));
    $w("subsets").classList.toggle("on", mode === "subsets" || !!subset);
    const recent = o.multi ? [] : store.get(recentKey, []).filter((x) => x !== o.current).slice(0, 5);
    $w("recent").innerHTML = recent.length && mode !== "subsets" ? `<div class="row" style="gap:4px;font-size:12px;margin-bottom:4px"><span class="muted">Recent</span>${recent.map((x) => `<button class="rchip" data-pickname="${esc(x)}">${esc(x)}</button>`).join("")}</div>` : "";
    if (o.multi) {
      const still = onGrid.filter((n) => chosen.has(n)), few = still.slice(0, 12);
      $w("grid").innerHTML = still.length && mode !== "subsets" && !subset ? `<div class="row" style="gap:4px;font-size:12px;margin-bottom:4px;flex-wrap:wrap"><span class="muted">On the grid (${fmtNum(still.length)})</span>`
        + few.map((n) => `<button class="rchip" data-ungrid="${esc(n)}" title="Take ${esc(n)} off the grid" aria-label="Take ${esc(n)} off the grid">☑ ${esc(label(n) ?? n)}</button>`).join("")
        + (still.length > few.length ? `<span class="muted">and ${fmtNum(still.length - few.length)} more</span>` : "") + `</div>` : "";
    }
    $w("subset").innerHTML = subset && mode !== "subsets" ? `<div class="row" style="gap:6px;font-size:12px;margin-bottom:4px"><span class="tag">⊂ ${esc(subset)}</span><span class="muted">${o.multi ? "its elements are on the grid" : "you pick from it"}</span><button class="rchip" data-w="clearsub">clear</button></div>` : "";
    listEl.innerHTML = shown.map((x, i) => x.more !== undefined
      ? `<div style="padding-left:${8 + x.depth * 16}px"><button class="crumb" data-more="${esc(x.more)}">show ${Math.min(x.left, 100)} more of ${fmtNum(x.left)}</button></div>`
      : `<button class="prow${i === hi ? " hl" : ""}${(o.multi ? chosen.has(x.name) : x.name === o.current) ? " picked" : ""}" data-pickname="${esc(x.name)}" role="option" style="padding-left:${6 + x.depth * 16}px">`
        + `${x.children && !q && !subset && level === "all" ? `<span class="exp" data-toggle="${esc(x.name)}" role="button" aria-label="${open[x.name] ? "Close" : "Open"} ${esc(x.name)}">${open[x.name] ? "▾" : "▸"}</span>` : `<span class="expsp"></span>`}`
        + `${o.multi ? (chosen.has(x.name) ? "☑ " : "☐ ") : x.name === o.current ? "● " : ""}${x.children ? "<b>Σ</b> " : ""}${label(x.name) !== null ? `${esc(label(x.name))} <span class="tsmall">${esc(x.name)}</span>` : esc(x.name)}${x.children ? ` <span class="tsmall">${fmtNum(x.children)}</span>` : ""}${wbadge(x.weight)}</button>`).join("")
      || `<p class="muted">No elements${q ? ` match “${esc(q)}”` : ""}.</p>`;
    if (o.check) { $w("nz").classList.toggle("on", nz); $w("nz").setAttribute("aria-pressed", String(nz)); }
    $w("foot").textContent = (note || (found > shown.filter((x) => !x.more).length ? `Showing ${shown.filter((x) => !x.more).length} of ${fmtNum(found)}: keep typing to narrow.` : `${fmtNum(found)} shown.`))
      + (hidden ? ` ${fmtNum(hidden)} without values hidden (≠0 shows them).` : "")
      + (o.multi ? ` ${fmtNum(chosen.size)} chosen${fresh.size ? `, ${fmtNum(fresh.size)} ticked now` : ""}.` : " ↑↓ move, Enter picks, Esc closes.");
    if (o.multi) {
      const m = $w("matches");
      m.classList.toggle("hidden", !q || found < 2);
      m.textContent = `Select all ${fmtNum(found)} matches`;
    }
  };
  const drawSubsets = async () => {
    const own = (dim.subsets || []).map((s) => ({name: s.name, note: s.description || s.kind || ""}));
    const all = [{name: null, note: "every element"}, {name: "#_Leaves", note: "standard: every leaf"}, {name: "#_Totals", note: "standard: every total"}, ...own];
    listEl.innerHTML = all.map((s) => `<button class="prow${(s.name || null) === subset ? " picked" : ""}" data-subset="${esc(s.name || "")}" style="flex-direction:column;align-items:flex-start;gap:0">
        <span>${(s.name || null) === subset ? "● " : ""}<b>${esc(s.name || "(no subset)")}</b></span><span class="tsmall">${esc(s.note)}</span></button>`).join("");
    $w("foot").textContent = o.multi ? "A subset puts its elements on the grid and follows the subset when it changes." : "A subset narrows what you pick the title from.";
    win.querySelectorAll("[data-level]").forEach((b) => b.classList.remove("on"));
    $w("subsets").classList.add("on");
  };
  const choose = (name) => {
    if (o.multi) { if (chosen.has(name)) { chosen.delete(name); fresh.delete(name); } else { chosen.add(name); fresh.add(name); } return draw(); }
    store.set(recentKey, [o.current, ...store.get(recentKey, []).filter((x) => x !== name && x !== o.current)].filter(Boolean).slice(0, 6));
    win.remove();
    o.onPick(name);
  };
  win.addEventListener("mousedown", (ev) => {
    const t = ev.target.closest("[data-toggle]");
    if (t) { ev.preventDefault(); open[t.dataset.toggle] = !open[t.dataset.toggle]; return load(); }
    const pn = ev.target.closest("[data-pickname]");
    if (pn && ev.button === 0) { ev.preventDefault(); choose(pn.dataset.pickname); }
  });
  win.addEventListener("click", async (ev) => {
    const w = ev.target.closest("[data-w]"), lv = ev.target.closest("[data-level]"), od = ev.target.closest("[data-order]"), mo = ev.target.closest("[data-more]"), sb = ev.target.closest("[data-subset]");
    if (lv) { level = lv.dataset.level; mode = "elements"; hi = 0; return load(); }
    if (od) { order = od.dataset.order; return load(); }
    if (mo) { extra[mo.dataset.more] = (extra[mo.dataset.more] || 50) + 100; return load(); }
    if (sb) { subset = sb.dataset.subset || null; mode = "elements"; o.onSubset && o.onSubset(subset); if (o.multi && subset !== null) { win.remove(); return; } return load(); }
    const ug = ev.target.closest("[data-ungrid]");
    if (ug) { chosen.delete(ug.dataset.ungrid); return draw(); }
    if (!w) return;
    const what = w.dataset.w;
    if (what === "close") { win.remove(); o.onClose && o.onClose(); }
    else if (what === "big") { big = !big; win.style.width = big ? "700px" : "380px"; win.style.height = Math.min(big ? 620 : 480, innerHeight - 16) + "px"; win.style.left = Math.max(8, Math.min(win.offsetLeft, innerWidth - (big ? 716 : 396))) + "px"; w.textContent = big ? "⤡" : "⤢"; load(); }
    else if (what === "subsets") { mode = mode === "subsets" ? "elements" : "subsets"; load(); }
    else if (what === "nz") { nz = !nz; hi = 0; load(); }
    else if (what === "clearsub") { subset = null; o.onSubset && o.onSubset(null); if (o.multi) { win.remove(); return; } load(); }
    else if (what === "all") { shown.forEach((x) => { if (x.name && !chosen.has(x.name)) { chosen.add(x.name); fresh.add(x.name); } }); draw(); }
    else if (what === "none") { chosen.clear(); fresh.clear(); draw(); }
    else if (what === "matches") {
      const r = await api("search_elements", {dimension: dim.name, query: q, limit: 100});
      for (const m of r.matches || []) if ((level !== "leaves" || !m.children) && !chosen.has(m.element)) { chosen.add(m.element); fresh.add(m.element); }
      draw();
    } else if (what === "done") {
      if (!chosen.size) { $w("foot").textContent = "Choose at least one element."; return; }
      win.remove();
      o.onApply([...chosen]);
    } else if (what === "keep") {
      if (!fresh.size) { $w("foot").textContent = "Tick the elements to keep first: Keep only puts just those on the grid."; return; }
      win.remove();
      o.onApply([...chosen].filter((n) => fresh.has(n)));
    }
  });
  const sel = $w("show");
  if (sel) sel.onchange = () => { show = sel.value; o.onShow && o.onShow(show || null); load(); };
  let timer = null;
  const input = $w("q");
  input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { q = input.value.trim(); hi = 0; if (mode === "subsets") mode = "elements"; load(); }, 150); });
  input.addEventListener("keydown", (ev) => {
    const picks = shown.filter((x) => x.name);
    if (ev.key === "ArrowDown") { ev.preventDefault(); hi = Math.min(hi + 1, shown.length - 1); draw(); }
    else if (ev.key === "ArrowUp") { ev.preventDefault(); hi = Math.max(hi - 1, 0); draw(); }
    else if (ev.key === "Enter" && shown[hi] && shown[hi].name) { ev.preventDefault(); choose(shown[hi].name); }
    else if (ev.key === "Escape") { ev.stopPropagation(); win.remove(); o.onClose && o.onClose(); }
    return picks;
  });
  input.focus();
  // Opening on the current title element: open the path to it, so it shows (not just its top total)
  let reveal = null;
  (async () => {
    if (o.multi && !subset && onGrid.length) {
      // open the paths to the first few on the grid, so they show inside their totals
      try {
        for (const name of onGrid.slice(0, 5)) {
          const chain = [];
          let cur = name;
          for (let i = 0; i < 30; i++) {
            const r = await api("search_elements", {dimension: dim.name, query: cur, limit: 20});
            const h = (r.matches || []).find((m) => m.element === cur);
            const up = h && h.parents && h.parents[0];
            if (!up || chain.includes(up)) break;
            chain.push(up); cur = up;
          }
          chain.forEach((x) => { open[x] = true; });
        }
      } catch (e) { /* the list at the top still shows them */ }
    }
    if (!o.multi && o.current && !subset) {
      try {
        const chain = [];
        let cur = o.current;
        for (let i = 0; i < 30; i++) {
          const r = await api("search_elements", {dimension: dim.name, query: cur, limit: 20});
          const h = (r.matches || []).find((m) => m.element === cur);
          const up = h && h.parents && h.parents[0];
          if (!up || chain.includes(up)) break;
          chain.push(up); cur = up;
        }
        chain.forEach((x) => { open[x] = true; });
        reveal = {parent: chain.length ? chain[0] : ""};
      } catch (e) { reveal = null; }
    }
    load();
  })();
}

// Each element of a cell, in Cell properties: consolidated (it has children), string (a text
// element) or numeric (the user, Nov 30). Read through dimension_children, as the tree does.
const elementTypeCache = {};
function elementTypes(srv, model, cell, box) {
  for (const [dim, name] of Object.entries(cell)) {
    const k = `${srv.id}|${model}|${versionOf(srv, model)}|${dim}|${name}`;
    if (!elementTypeCache[k]) elementTypeCache[k] = factsOf(srv, model, dim, [name]).then((x) => x[0] || null).catch(() => { delete elementTypeCache[k]; return null; });
    elementTypeCache[k].then((el) => {
      const span = [...box.querySelectorAll("[data-etype]")].find((s) => s.dataset.etype === dim);
      if (!span || !el) return;
      const t = el.children ? "consolidated" : /text|string/i.test(el.type || "") ? "string" : "numeric";
      span.textContent = t;
      span.title = el.children ? `${el.children} children` : el.type ? `type ${el.type}` : "a leaf";
    });
  }
}
// ----- cell properties: a movable window ------------------------------------------------------
// The window keeps a trail: clicking a cell it reads (or a link's source cell in another model)
// explains that cell in the same window, and ← steps back.
// A line from the Cell properties window to the cell it describes: follows the window as it
// moves or resizes and the grid as it scrolls; hidden while the cell is off screen or the window
// shows another cell.
function tracer(win, anchor) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "tracer");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = `<line/><circle r="4"/>`;
  $("#layer").appendChild(svg);
  const line = svg.firstChild, dot = svg.lastChild;
  let on = true;
  const tick = () => {
    if (!win.isConnected || !anchor.isConnected) { svg.remove(); return; }
    const a = anchor.getBoundingClientRect(), w = win.getBoundingClientRect();
    const ax = a.left + a.width / 2, ay = a.top + a.height / 2;
    const inWin = ax >= w.left && ax <= w.right && ay >= w.top && ay <= w.bottom;
    const shown = on && a.width > 0 && a.bottom > 0 && a.top < innerHeight && a.right > 0 && a.left < innerWidth && !inWin;
    svg.style.display = shown ? "" : "none";
    if (shown) {
      // from the nearest point on the window's edge to the cell's edge
      const wx = Math.max(w.left, Math.min(ax, w.right)), wy = Math.max(w.top, Math.min(ay, w.bottom));
      const ex = Math.max(a.left, Math.min(wx, a.right)), ey = Math.max(a.top, Math.min(wy, a.bottom));
      line.setAttribute("x1", wx); line.setAttribute("y1", wy); line.setAttribute("x2", ex); line.setAttribute("y2", ey);
      dot.setAttribute("cx", ex); dot.setAttribute("cy", ey);
    }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  return (v) => { on = v; };
}
function cellWindow(p, cube, cell, x, y, anchor) {
  closeWindows();
  const win = document.createElement("div");
  win.className = "win";
  win.setAttribute("role", "dialog");
  win.setAttribute("aria-label", "Cell properties");
  win.style.left = Math.max(8, Math.min(x + 14, innerWidth - 480)) + "px";
  win.style.top = Math.max(8, Math.min(y - 40, innerHeight - 560)) + "px";
  win.style.height = Math.min(560, innerHeight - 16) + "px";
  win.innerHTML = `<div class="wbar"><button class="wclose" data-w="back" aria-label="Back to the previous cell" title="Back" style="margin:0;font-size:16px" hidden>←</button><b>⠿ Cell properties</b><span style="font-size:12px;opacity:.75">drag to move</span><button class="wclose" data-w="close" aria-label="Close">×</button></div>
    <div class="wbody"><p class="muted">Reading…</p></div>
    <div class="row" style="padding:8px 12px;border-top:1px solid var(--g-eef4f0)"><button class="btn2" data-w="trace" style="min-height:32px;padding:3px 10px">Trace further</button><button class="btn2" data-w="leaves" style="min-height:32px;padding:3px 10px">Open its leaves</button><button class="btn2" data-w="copy" style="min-height:32px;padding:3px 10px">Copy reference</button><span class="muted" data-w="note" style="font-size:12px"></span></div>`;
  $("#layer").appendChild(win);
  movable(win, $(".wbar", win));
  const traceTo = anchor ? tracer(win, anchor) : () => {};
  const trail = [];
  let here = {model: p.model, cube, cell}, last = null, showTrace = false, leaves = null;
  const srv = serverById(p.sid);
  const body = $(".wbody", win), note = $("[data-w=note]", win);
  const show = (target, push) => {
    if (push) trail.push(here);
    here = target; last = null; leaves = null; showTrace = false;
    $("[data-w=back]", win).hidden = !trail.length;
    traceTo(!trail.length);
    body.innerHTML = `<p class="muted">Reading…</p>`; note.textContent = "";
    // The value as its format shows it in this person's locale (read_grid), the exact one beside it.
    const shown = rpc(srv, "read_grid", {model: here.model, cube: here.cube, cells: [here.cell], locale: gridLocale()}).then((g) => g.cells[0].text, () => null);
    Promise.all([rpc(srv, "explain_cell", {model: here.model, cube: here.cube, cell: here.cell, trace: true}), shown]).then(([e, text]) => { last = {...e, text}; draw(); }, (err) => { body.innerHTML = fail(err); });
  };
  const ref = (o) => esc(JSON.stringify(o));
  const draw = () => {
    const e = last;
    const kind = e.stet_rule ? (e.source === "consolidation" ? "total (consolidated)" : "typed input") : ({rule: "calculated by rule", consolidation: "total (consolidated)", input: "typed input"})[e.source] || "empty";
    const area = e.rule ? `rule <b>${esc(e.rule)}</b> calculates it` : e.stet_rule ? `rule <b>${esc(e.stet_rule)}</b> covers it and stets here` : "no rule covers it";
    const writable = e.source === "rule" ? `no: calculated by rule ${esc(e.rule)}` : e.source === "consolidation" ? "yes, as a spread over its leaves" : "yes";
    const hist = (e.history || []).filter((h) => h.version !== undefined);
    const lastChange = hist[hist.length - 1];
    const link = (model, cube, cell, label) => `<button class="crumb" style="text-align:left;padding:1px 2px" data-cell="${ref({model, cube, cell})}">${label}</button>`;
    const from = (f) => f ? `<div class="from">⤷ from <b>${esc(f.model)} › ${esc(f.cube)}</b>${f.cells.map((x) => `<div>${link(f.model, f.cube, x.cell, esc(Object.entries(x.cell).map(([k, v]) => `${k} ${v}`).join(", ")))} = <b>${esc(x.value)}</b></div>`).join("")}${f.more ? `<div class="muted">and ${esc(f.more)} more</div>` : ""}</div>` : "";
    let html = `<table class="props"><tr><th>Cube</th><td><b>${esc(here.cube)}</b> <span class="muted">(${esc(serverName(srv))} › ${esc(here.model)})</span></td></tr>
      <tr><th>Cell</th><td>${Object.entries(e.cell).map(([k, v]) => `<div>${esc(k)}: <b>${esc(v)}</b> <span class="etype" data-etype="${esc(k)}"></span></div>`).join("")}</td></tr>
      <tr><th>Value</th><td><b style="font-size:16px">${esc(e.text ?? e.value ?? "empty")}</b>${e.text != null && e.text !== String(e.value) ? ` <span class="muted" title="The exact value, as stored and as agents read it">exactly ${esc(e.value)}</span>` : ""}</td></tr><tr><th>Kind</th><td>${kind}</td></tr><tr><th>Rule target</th><td>${area}</td></tr>
      <tr><th>Type</th><td>${esc(e.type)}</td></tr><tr><th>Writable</th><td>${writable}</td></tr>
      <tr><th>Last change</th><td>${lastChange ? `version ${esc(lastChange.version)}${lastChange.sandbox ? ` from sandbox ${esc(lastChange.sandbox)}` : ""}: ${esc(lastChange.old ?? "empty")} → ${esc(lastChange.new ?? "empty")}` : "none recorded"}</td></tr>
      <tr><th>Security</th><td class="muted">everyone (comes with logins)</td></tr></table><h4>Why it has this value</h4>`;
    if (e.note) html += `<p class="muted">${esc(e.note)}</p>`;
    if (e.formula) html += `<div class="code" style="background:var(--g-f6fbf7);border-radius:8px;padding:8px 10px">${esc(e.formula)}</div>`;
    if (e.rule_description) html += `<p class="muted">${esc(e.rule_description)}</p>`;
    if (e.inputs && e.inputs.length) html += `<p style="margin:8px 0 2px">Reads <span class="muted" style="font-size:12px">(click one to explain it)</span>:</p><ul class="plain">${e.inputs.map((i) => `<li>${link(here.model, i.cube, i.cube === here.cube ? {...e.cell, ...i.cell} : i.cell, esc(i.cube) + " " + esc(Object.values(i.cell).join(", ")))} = ${esc(i.value ?? "empty")}${i.input ? " (typed input)" : ""}${from(i.from)}</li>`).join("")}</ul>`;
    if (e.linked_from) html += from(e.linked_from);
    if (e.top_contributors) html += `<p style="margin:8px 0 2px">${esc(e.contributing_leaf_cells)} leaf cells; largest:</p><ul class="plain">${e.top_contributors.map((t) => `<li>${link(here.model, here.cube, {...e.cell, ...t.cell}, esc(Object.values(t.cell).join(", ")))} = ${esc(t.value)}${t.weight !== 1 && t.weight !== "1" ? ` × ${esc(t.weight)}` : ""}</li>`).join("")}</ul>`;
    if (leaves) html += `<h4>Its leaves</h4>${leaves.error ? fail(leaves.error) : `<p class="muted" style="margin:0 0 4px;font-size:12px">${esc(fmtNum(leaves.input_cells))} input cells, largest first${leaves.truncated ? "; showing " + leaves.rows.length : ""}.</p><ul class="plain">${leaves.rows.map((r) => `<li>${link(here.model, here.cube, {...e.cell, ...r.cell}, esc(Object.values(r.cell).join(", ")))} = ${esc(r.value)}${r.weight !== 1 && r.weight !== "1" ? ` × ${esc(r.weight)}` : ""}</li>`).join("")}</ul>`}`;
    if (showTrace) html += e.trace && e.trace.length ? `<h4>Trace</h4><ul class="plain">${e.trace.map((t) => `<li class="code">${esc(t.formula)}</li>`).join("")}</ul>${e.trace_end && e.trace_end.reason ? `<p class="muted">Stops: ${esc(e.trace_end.reason)}</p>` : ""}` : `<h4>Trace</h4><p class="muted">Nothing further: this value is ${kind}.</p>`;
    if (hist.length) html += `<h4>History</h4><ul class="plain">${hist.map((h) => `<li>v${esc(h.version)}${h.sandbox ? ` (${esc(h.sandbox)})` : ""}: ${esc(h.old ?? "empty")} → ${esc(h.new ?? "empty")}</li>`).join("")}</ul>`;
    body.innerHTML = html;
    elementTypes(srv, here.model, e.cell, body);
    $("[data-w=trace]", win).textContent = showTrace ? "Hide the trace" : "Trace further";
    $("[data-w=leaves]", win).disabled = e.source !== "consolidation";
  };
  win.addEventListener("click", (ev) => {
    const c = ev.target.closest("[data-cell]");
    if (c) return show(JSON.parse(c.dataset.cell), true);
    const w = ev.target.closest("[data-w]");
    if (!w) return;
    const what = w.dataset.w;
    if (what === "close") win.remove();
    else if (what === "back" && trail.length) { const prev = trail.pop(); show(prev, false); }
    else if (what === "trace" && last) { showTrace = !showTrace; draw(); }
    else if (what === "leaves" && last) {
      rpc(srv, "drill_through", {model: here.model, cube: here.cube, cell: here.cell, limit: 50}).then((r) => { leaves = r; draw(); body.scrollTop = body.scrollHeight; }, (err) => { leaves = {error: err}; draw(); });
    } else if (what === "copy" && last) {
      const text = `${here.cube}![${Object.entries(last.cell).map(([k, v]) => `${k}:${v}`).join(", ")}]`;
      const done = () => { note.textContent = "Copied " + text; };
      (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(done, () => { note.textContent = text; });
    }
  });
  show(here, false);
}
function movable(win, bar) {
  let from = null;
  bar.addEventListener("pointerdown", (ev) => {
    if (ev.target.closest("button")) return;
    from = {x: ev.clientX - win.offsetLeft, y: ev.clientY - win.offsetTop};
    bar.setPointerCapture(ev.pointerId);
  });
  bar.addEventListener("pointermove", (ev) => {
    if (!from) return;
    win.style.left = Math.max(0, Math.min(ev.clientX - from.x, innerWidth - 80)) + "px";
    win.style.top = Math.max(0, Math.min(ev.clientY - from.y, innerHeight - 40)) + "px";
  });
  const drop = () => { from = null; };
  bar.addEventListener("pointerup", drop);
  bar.addEventListener("pointercancel", drop);
  // the corner that resizes it: our own, as browsers differ in where theirs can be caught
  const grip = document.createElement("div");
  grip.className = "wgrip";
  grip.title = "Drag to resize";
  let size = null;
  grip.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    const r = win.getBoundingClientRect();
    size = {w: r.width - ev.clientX, h: r.height - ev.clientY};
    grip.setPointerCapture(ev.pointerId);
  });
  grip.addEventListener("pointermove", (ev) => {
    if (!size) return;
    win.style.width = Math.max(300, Math.min(ev.clientX + size.w, innerWidth - win.offsetLeft - 4)) + "px";
    win.style.height = Math.max(200, Math.min(ev.clientY + size.h, innerHeight - win.offsetTop - 4)) + "px";
  });
  const stop = () => { size = null; };
  grip.addEventListener("pointerup", stop);
  grip.addEventListener("pointercancel", stop);
  win.appendChild(grip);
}
const closeWindows = () => { $("#layer").querySelectorAll(".win, .menu, .tracer").forEach((w) => w.remove()); };

// ----- dimension: Overview, the Elements tree grid, Attributes, Subsets ------------------------
function drawDimOverview(d, p, dim) {
  $("#pane").innerHTML = held("pane");
  const ticket = drawn;
  rpc(serverById(p.sid), "dimension_info", {model: p.model, dimension: dim.name}).then((r) => {
    if (ticket !== drawn) return;
    const stat = (n, label, title) => `<div class="stat"${title ? ` title="${esc(title)}"` : ""}><b>${typeof n === "number" ? fmtNum(n) : esc(n)}</b>${esc(label)}</div>`;
    const types = Object.entries(r.types).map(([t, n]) => `${fmtNum(n)} ${t}`).join(", ");
    const last = r.last_structure_change;
    // A long list comes cut to its first few, with its length as <key>_count: "100,000 elements: a, b, c and 99,997 more".
    const part = ([k, v]) => {
      const n = last.change[k + "_count"];
      if (!Array.isArray(v)) return `${esc(k)} ${esc(v)}`;
      const shown = esc(v.join(", ")) + (n > v.length ? ` and ${fmtNum(n - v.length)} more` : "");
      return `${fmtNum(n || v.length)} ${esc(k)}: ${shown}`;
    };
    const change = last ? `version ${last.version} of ${r.model_version}${last.at ? `, ${esc(when(Date.parse(last.at) / 1000))}` : ""}: ${esc(last.op.replace(/_/g, " "))}`
      + `${Object.entries(last.change).filter(([k]) => k !== "dimension" && !k.endsWith("_count")).map((e) => `, ${part(e)}`).join(";")}`
      : `not changed since it was compiled (model at version ${r.model_version})`;
    $("#pane").innerHTML = `<div class="stats">${stat(r.elements, "elements")}${stat(r.leaves, "leaves (base)")}${stat(r.consolidated, "consolidated")}
        ${stat(r.types.text || 0, "text (string)")}${stat(r.depth, "levels deep")}${stat(r.hierarchies.length, "hierarchies")}</div>
      <div class="card"><h3>Properties</h3><table class="props"><tr class="desc"><th>Description</th><td id="desc-edit"></td></tr></table></div>
      <div class="card"><h3>Make-up</h3><table class="list">
        <tr><td>Element types</td><td>${types || "none"}</td></tr>
        <tr><td>Roots</td><td>${fmtNum(r.roots)} total${r.roots === 1 ? "" : "s"} without a parent; ${fmtNum(r.standalone)} standalone leaf${r.standalone === 1 ? "" : "s"}</td></tr>
        <tr><td>Default element</td><td>${esc(r.default || "none (cells must name one)")}</td></tr>
        <tr><td>Attributes</td><td>${fmtNum(r.attributes)}${r.aliases ? `; ${fmtNum(r.aliases)} element${r.aliases === 1 ? " has" : "s have"} aliases` : ""}</td></tr>
        <tr><td>Subsets</td><td>${fmtNum(r.subsets)} saved, besides the standard ones</td></tr>
        <tr><td>Deleted elements</td><td>${fmtNum(r.deleted_elements)}${r.deleted_elements ? " (kept for a revert, hidden)" : ""}</td></tr>
        <tr><td>Last structure change</td><td>${change}</td></tr>
      </table></div>
      <div class="card"><h3>Hierarchies</h3>${r.hierarchies.length ? `<table class="list"><tr><th>Hierarchy</th><th>Top</th><th>Elements</th></tr>${r.hierarchies.map((h) => `<tr><td>${esc(h.name)}</td><td>${esc(h.top)}</td><td>${fmtNum(h.elements)}</td></tr>`).join("")}</table>` : `<p class="muted" style="margin:0">No named hierarchies.</p>`}</div>
      <div class="card"><h3>Used by</h3>${r.cubes.length ? `<div class="row">${r.cubes.map((x) => `<button class="chip" data-go="${esc(`cube|${p.sid}|${p.model}|${x}`)}">${esc(x)}</button>`).join("")}</div>` : `<p class="muted" style="margin:0">No cube uses this dimension.</p>`}</div>
      ${memCard}
      <p class="muted" style="font-size:12px">Niisa has no separate dimension load: elements change through structure changes, each a committed version.</p>`;
    editDescription(p, {dimension: dim.name}, dim.name, r.description || "");
    fillMemory(p, (r) => dimMemory(dim, r));
  }, (e) => { if (ticket === drawn) $("#pane").innerHTML = fail(e); });
}

// A model's, cube's or dimension's description in its Properties: shown, and set with Edit
// (set_description: a sandbox of its own, committed, so the change is a version in Activity;
// empty clears it). target: {} for the model, {cube} or {dimension}.
function editDescription(p, target, name, text) {
  const cell = $("#desc-edit");
  if (!cell) return;
  const show = () => {
    cell.innerHTML = `${text ? esc(text) : `<span class="muted">(none)</span>`} <button class="btn2" id="dd-edit" style="margin:0 0 0 8px">Edit</button>`;
    $("#dd-edit").onclick = edit;
  };
  const edit = () => {
    cell.innerHTML = `<textarea id="dd-text" class="tsearch" rows="3" style="width:100%;max-width:640px;margin:0" aria-label="Description of ${esc(name)}" placeholder="What ${esc(name)} holds">${esc(text)}</textarea>
      <div class="row" style="margin-top:6px"><button class="btn2" id="dd-save">Save</button><button class="btn2" id="dd-cancel">Cancel</button><span class="muted" id="dd-out" style="font-size:12px">Saved as a commit; Activity shows it and can undo it.</span></div>`;
    $("#dd-text").focus();
    $("#dd-cancel").onclick = show;
    $("#dd-save").onclick = async () => {
      const value = $("#dd-text").value.trim();
      if (value === text) { show(); return; }
      $("#dd-save").disabled = true; $("#dd-out").textContent = "Saving…";
      try {
        await rpc(serverById(p.sid), "set_description", {model: p.model, ...target, description: value});
        text = value; show(); refresh(p.sid);
      } catch (e) { $("#dd-save").disabled = false; $("#dd-out").innerHTML = fail(e); }
    };
  };
  show();
}

// Children are read a page at a time (dimension_children) and attribute values only for the
// rows shown, so this holds up for any dimension.
const PAGE = 100;
let etree = null;
function drawElements(d, p, dim) {
  const attrs = dim.attributes || [];
  if (!etree || etree.key !== state.node) etree = {key: state.node, kids: {}, open: {}, values: {}, subset: state.subsetNext || "", sort: null, found: null, filters: {}, filtered: null};
  document.querySelectorAll(".menu.fpop").forEach((m) => m.remove());
  state.subsetNext = null;
  // a subset's members are read through a cube that has this dimension
  const cubeWith = (d.cubes.find((x) => x.dimensions.includes(dim.name) && x.kind !== "attribute") || {}).name;
  const api = (tool, args) => rpc(serverById(p.sid), tool, {model: p.model, ...args});
  $("#pane").innerHTML = `<div class="card" style="overflow-x:auto">
      <div class="row" style="margin-bottom:10px"><input class="tsearch" id="el-find" style="max-width:280px;margin:0" placeholder="Find an element (name or alias)" aria-label="Find an element">
        <label class="row" style="gap:6px;font-size:13px;color:var(--muted)">Subset <select id="el-subset" class="tsearch" style="width:auto;margin:0" aria-label="Show a subset">
          <option value="">(whole hierarchy)</option>${["#_Leaves", "#_Totals", ...(dim.subsets || []).map((x) => x.name)].map((n) => `<option${etree.subset === n ? " selected" : ""}>${esc(n)}</option>`).join("")}</select></label>
        <button class="btn2" id="el-level" title="Open every total shown">Open one more level</button><button class="btn2" id="el-all" title="Open every total, up to 2,000 rows">Open all</button><button class="btn2" id="el-collapse">Close all</button><span class="muted" style="font-size:12px">Σ total · # number · T text · <span class="wbadge neg">× −1</span> a weight other than 1 under its parent. Click ▸ to open a total, a heading to sort, its <span class="fglyph">${FUNNEL}</span> to filter.</span></div>
      <div id="el-found"></div><div id="el-grid">${held("el-grid")}</div></div>`;
  const load = async (parent, more) => {
    const key = parent ?? "";
    const have = etree.kids[key];
    if (have && !more) return have;
    const r = await api("dimension_children", {dimension: dim.name, ...(parent ? {parent} : {}), offset: have ? have.items.length : 0, limit: PAGE});
    etree.kids[key] = {items: [...(have ? have.items : []), ...r.elements], total: r.total};
    return etree.kids[key];
  };
  // sorting orders the children of each total (the rows read so far), never across totals
  const sortKey = (e) => { const c = etree.sort.col; const v = c === "@name" ? e.name : c === "@type" ? e.type || "" : c === "@level" ? e.level : (etree.values[e.name] || {})[c]; return v ?? ""; };
  const sorted = (items) => !etree.sort ? items : [...items].sort((a, b) => {
    const x = sortKey(a), y = sortKey(b);
    const n = typeof x === "number" && typeof y === "number" ? x - y : !isNaN(parseFloat(x)) && !isNaN(parseFloat(y)) && isFinite(x) && isFinite(y) ? parseFloat(x) - parseFloat(y) : String(x).localeCompare(String(y), undefined, {numeric: true});
    return n * etree.sort.dir;
  });
  const glyph = (e) => e.children ? "Σ" : e.type === "text" ? "T" : "#";
  const draw = async () => {
    const lines = [];
    const where = specOf();
    if (where) {
      // the column filters: matches across the whole dimension, worked out by the server, a page at a time
      const key = JSON.stringify(where);
      if (!etree.filtered || etree.filtered.key !== key) etree.filtered = {key, items: [], total: 0, error: null};
      const f = etree.filtered;
      const want = etree.shownCount || PAGE;
      if (!f.error && f.items.length < Math.min(want, f.total || want)) {
        try {
          const r = await api("filter_elements", {dimension: dim.name, ...where, offset: f.items.length, limit: Math.min(500, want - f.items.length)});
          f.items.push(...r.elements); f.total = r.total;
        } catch (e) { f.error = e.message || String(e); }
      }
      if (etree.sort && !etree.sort.col.startsWith("@")) await valuesFor(f.items);
      for (const e of sorted(f.items)) lines.push({e, depth: 0});
      if (f.total > f.items.length) lines.push({more: "@subset@", depth: 0, left: f.total - f.items.length});
      return finish(lines, f.error ? undefined : f.total, f.error ? `Filter: ${f.error}` : "Filtered across the whole dimension");
    }
    if (etree.subset) {
      // read from the dimension itself, a page at a time: a dimension no cube uses has subsets too
      const m = etree.members && etree.members.subset === etree.subset ? etree.members : (etree.members = {subset: etree.subset, items: [], total: null});
      const want = etree.shownCount || PAGE;
      while (m.total === null || m.items.length < Math.min(want, m.total)) {
        const r = await api("subset_elements", {dimension: dim.name, subset: etree.subset, offset: m.items.length, limit: Math.min(500, want - m.items.length)});
        m.items.push(...r.elements); m.total = r.total;
        if (!r.elements.length) break;
      }
      for (const e of m.items) lines.push({e, depth: 0});
      if (m.total > m.items.length) lines.push({more: "@subset@", depth: 0, left: m.total - m.items.length});
      return finish(lines, m.total);
    }
    const walk = async (parent, depth) => {
      const page = await load(parent);
      if (etree.sort && etree.sort.col !== "@name" && etree.sort.col !== "@type" && etree.sort.col !== "@level") await valuesFor(page.items);
      for (const e of sorted(page.items)) {
        lines.push({e, depth});
        if (e.children && etree.open[e.name]) await walk(e.name, depth + 1);
      }
      if (page.items.length < page.total) lines.push({more: parent ?? "", depth, left: page.total - page.items.length});
    };
    await walk(null, 0);
    return finish(lines);
  };
  // attribute values for the rows on screen, 500 cells a call
  const valuesFor = async (els) => {
    if (!attrs.length) return;
    const need = [];
    for (const e of els) if (!(e.name in etree.values)) for (const a of attrs) need.push({[dim.name]: e.name, [dim.attribute_cube + "_"]: a.name});
    for (let i = 0; i < need.length; i += 500) {
      const r = await api("read_cells", {cube: dim.attribute_cube, cells: need.slice(i, i + 500)});
      r.cells.forEach((c, k) => { const q = need[i + k]; (etree.values[q[dim.name]] ||= {})[q[dim.attribute_cube + "_"]] = c.value; });
    }
    for (const e of els) etree.values[e.name] ||= {};
  };
  // The Element column's width (dragged, kept per dimension; none: fits its names).
  const widthKey = `elwidth.${p.sid}|${p.model}|${dim.name}`;
  let elWidth = store.get(widthKey, null);
  const fitElements = () => {
    const box = $("#el-box"), edge = $("#el-edge"), style = $("#el-fit");
    if (!box || !edge || !style) return;
    style.textContent = elWidth ? `#el-box table.list tr > :first-child:not([colspan]) { width: ${elWidth}px; min-width: ${elWidth}px; max-width: ${elWidth}px; overflow: hidden; text-overflow: ellipsis; }` : "";
    const first = box.querySelector("tr th"), table = box.querySelector("table");
    if (!first) { edge.classList.add("hidden"); return; }
    edge.classList.remove("hidden");
    edge.style.left = (box.offsetLeft + first.getBoundingClientRect().width - 3) + "px";
    edge.style.top = box.offsetTop + "px";
    edge.style.height = Math.min(box.clientHeight, table.getBoundingClientRect().height) + "px";
  };
  const finish = async (lines, total, label) => {
    await valuesFor(lines.filter((l) => l.e).map((l) => l.e));
    lastLines = lines;
    const arrow = (col) => etree.sort && etree.sort.col === col ? (etree.sort.dir > 0 ? " ▲" : " ▼") : "";
    const th = (col, label, extra = "") => `<th style="white-space:nowrap;${extra}"><span data-sort="${esc(col)}" style="cursor:pointer" title="Sort the children of each total">${label}${arrow(col)}</span>`
      + `<button class="fbtn${etree.filters[col] ? " on" : ""}" data-fcol="${esc(col)}" title="${etree.filters[col] ? "Filtered: change or clear" : "Filter"}" aria-label="Filter ${esc(col.startsWith("@") ? col.slice(1) : col)}">${FUNNEL}</button></th>`;
    const clear = Object.keys(etree.filters).length ? ` <button class="crumb" data-fclear="1">Clear all filters</button>` : "";
    const head = label && total === undefined ? `<p class="error" style="margin:0 0 6px;font-size:13px">${esc(label)}${clear}</p>`
      : total !== undefined ? `<p class="muted" style="margin:0 0 6px;font-size:13px">${esc(label || etree.subset)}: ${plural(total, "element")}.${clear}</p>` : "";
    const was = $("#el-box"), at = was ? [was.scrollTop, was.scrollLeft] : [0, 0];
    $("#el-grid").innerHTML = head + `<div class="elwrap"><div class="gridbox elbox" id="el-box"><style id="el-fit"></style><table class="list"><tr>${th("@name", "Element")}${th("@type", "Type")}${th("@level", "Level")}${attrs.map((a) => th(a.name, `${esc(a.name)} <span class="tsmall">${esc(a.kind)}</span>`, "background:var(--g-e8f4ec)")).join("")}</tr>`
      + lines.map((l) => l.more !== undefined
        ? `<tr><td colspan="${3 + attrs.length}" style="padding-left:${10 + l.depth * 18}px"><button class="btn2" data-more="${esc(l.more)}" style="min-height:28px;padding:2px 10px">Show the next ${Math.min(PAGE, l.left)} of ${fmtNum(l.left)} more</button></td></tr>`
        : `<tr${l.e.name === etree.found ? ` class="found"` : ""}><td style="padding-left:${10 + l.depth * 18}px;white-space:nowrap">${l.e.children ? `<button class="back" data-open="${esc(l.e.name)}" aria-label="${etree.open[l.e.name] ? "Close" : "Open"} ${esc(l.e.name)}" style="margin-right:6px;padding:0 6px">${etree.open[l.e.name] ? "▾" : "▸"}</button>` : `<span style="display:inline-block;width:30px"></span>`}`
          + `<span class="glyph" style="margin-right:6px">${glyph(l.e)}</span>${l.e.children ? `<b>${esc(l.e.name)}</b> <span class="tsmall">${fmtNum(l.e.children)}</span>` : esc(l.e.name)}${wbadge(l.e.weight)}</td>`
          + `<td class="muted">${esc(l.e.type || (l.e.children ? "total" : "number"))}</td><td class="muted">${esc(l.e.level ?? "")}</td>${attrs.map((a) => `<td>${esc((etree.values[l.e.name] || {})[a.name] ?? "")}</td>`).join("")}</tr>`).join("")
      + `</table></div><div class="rowedge" id="el-edge" title="Drag to make the Element column wider or narrower; double-click to fit it again" role="separator" aria-orientation="vertical" aria-label="Element column width"></div></div>`;
    const box = $("#el-box");
    box.scrollTop = at[0]; box.scrollLeft = at[1];
    pageFirst(box);
    fitElements();
    const edge = $("#el-edge");
    edge.onpointerdown = (ev) => {
      const first = box.querySelector("tr th");
      if (!first) return;
      ev.preventDefault();
      edge.setPointerCapture(ev.pointerId);
      edge.classList.add("dragging");
      const start = ev.clientX, w0 = Math.round(first.getBoundingClientRect().width);
      edge.onpointermove = (e) => { elWidth = Math.max(80, Math.min(900, w0 + e.clientX - start)); fitElements(); };
      edge.onpointerup = () => { edge.onpointermove = edge.onpointerup = null; edge.classList.remove("dragging"); store.set(widthKey, elWidth); };
    };
    edge.ondblclick = () => { elWidth = null; store.set(widthKey, null); fitElements(); };
    const f = $("#el-grid tr.found");
    if (f && etree.scrollToFound) { etree.scrollToFound = false; f.scrollIntoView({block: "center"}); }
  };
  // The column filters as filter_elements' arguments: where (attributes), element, type, level.
  // A filter is {in: [values], blanks}, {contains: text} or {op: "=" | "!=" | ">" ..., value}.
  function specOf(skip) {
    const out = {}, where = {};
    for (const [col, f] of Object.entries(etree.filters)) {
      if (col === skip) continue;
      if (col === "@name") out.element = f.contains !== undefined ? {contains: f.contains} : {in: f.in};
      else if (col === "@type") out.type = f.in;
      else if (col === "@level") out.level = f.in.map(String);
      else where[col] = filterCondition(f);
    }
    if (Object.keys(where).length) out.where = where;
    return Object.keys(out).length ? out : null;
  }
  function filterCondition(f) {
    if (f.in) return {in: f.blanks ? [...f.in, null] : f.in};
    if (f.contains !== undefined) return {contains: f.contains};
    return f.op === "=" ? f.value : {[f.op]: f.value};
  }
  // Excel's filter list: sort, a condition, a search box, and a tick for every value
  async function openFilter(btn) {
    document.querySelectorAll(".menu").forEach((m) => m.remove());
    const col = btn.dataset.fcol;
    const at = attrs.find((x) => x.name === col);
    const numeric = col === "@level" || (at && at.kind === "numeric");
    const label = col === "@name" ? "Element" : col === "@type" ? "Type" : col === "@level" ? "Level" : col;
    const cur = etree.filters[col];
    const m = document.createElement("div");
    m.className = "menu fpop";
    m.setAttribute("role", "dialog");
    m.setAttribute("aria-label", `Filter ${label}`);
    const r = btn.getBoundingClientRect();
    m.style.left = Math.max(8, Math.min(r.left, innerWidth - 300)) + "px";
    const ops = col === "@type" || col === "@level" ? [] : numeric ? [["=", "equals"], ["!=", "does not equal"], [">", "greater than"], [">=", "at least"], ["<", "less than"], ["<=", "at most"]]
      : col === "@name" ? [["contains", "contains"]] : [["contains", "contains"], ["=", "equals"], ["!=", "does not equal"]];
    const cond = cur && !cur.in ? cur : null;
    m.innerHTML = `<div class="mhead">${esc(label)}</div>
      <div class="row" style="gap:4px;margin:2px 4px 6px"><button class="btn2 fsort" data-dir="1">Sort A → Z</button><button class="btn2 fsort" data-dir="-1">Sort Z → A</button></div>
      ${ops.length ? `<div class="row fcond" style="gap:4px;margin:0 4px 6px"><select class="tsearch" aria-label="Condition">${ops.map(([o, t]) => `<option value="${o}"${cond && (cond.op || "contains") === o ? " selected" : ""}>${t}</option>`).join("")}</select><input class="tsearch fval" aria-label="Value" placeholder="value" value="${esc(cond ? cond.contains ?? cond.value ?? "" : "")}"></div>` : ""}
      <input class="tsearch fsearch" placeholder="Search" aria-label="Search values" style="margin:0 4px 6px;width:calc(100% - 8px)">
      <div class="flist" role="group" aria-label="Values"><p class="muted">Reading…</p></div>
      <div class="row" style="gap:6px;justify-content:flex-end;margin:8px 4px 2px"><button class="btn2 fclear"${cur ? "" : " disabled"}>Clear filter</button><button class="btn2 fcancel">Cancel</button><button class="btn fok">OK</button></div>`;
    $("#layer").appendChild(m);
    // below the funnel, or as high as it must be to fit the window
    m.style.top = Math.max(8, Math.min(r.bottom + 4, innerHeight - m.offsetHeight - 8)) + "px";
    const list = m.querySelector(".flist"), search = m.querySelector(".fsearch");
    let shown = null;  // the last answer: values, distinct, blanks
    const ticked = new Map();  // value text -> ticked, for values seen so far
    const isOn = (v) => ticked.has(v) ? ticked.get(v) : !cur || !cur.in || cur.in.some((x) => String(x).toLowerCase() === v.toLowerCase());
    const blanksOn = () => ticked.has("@blank@") ? ticked.get("@blank@") : !cur || !cur.in || !!cur.blanks;
    const paint = () => {
      const q = search.value.trim();
      const vals = shown.values.map((x) => String(x.value));
      const all = vals.every(isOn) && (q || !shown.blanks || blanksOn());
      const more = shown.distinct - shown.values.length;
      list.innerHTML = `<label class="fitem"><input type="checkbox" data-all="1"${all ? " checked" : ""}> <b>${q ? "(Select all search results)" : "(Select all)"}</b></label>`
        + (!q && shown.blanks && col !== "@name" ? `<label class="fitem"><input type="checkbox" data-v="@blank@"${blanksOn() ? " checked" : ""}> (Blanks) <span class="tsmall">${fmtNum(shown.blanks)}</span></label>` : "")
        + shown.values.map((x) => `<label class="fitem"><input type="checkbox" data-v="${esc(String(x.value))}"${isOn(String(x.value)) ? " checked" : ""}> ${esc(String(x.value))}${col === "@name" ? "" : ` <span class="tsmall">${fmtNum(x.count)}</span>`}</label>`).join("")
        + (more > 0 ? `<p class="muted" style="font-size:12px;margin:4px">${fmtNum(more)} more ${q ? "match" : "values"}: ${q ? "OK keeps every match" : "search to find them"}.</p>` : "")
        + (!shown.values.length ? `<p class="muted" style="margin:4px">No values${q ? " match" : ""}.</p>` : "");
    };
    const fetchValues = async () => {
      try {
        shown = await api("column_values", {dimension: dim.name, column: col, search: search.value.trim(), limit: 1000, ...(specOf(col) || {})});
        paint();
      } catch (e) { list.innerHTML = fail(e); }
    };
    let t = null;
    search.oninput = () => { clearTimeout(t); t = setTimeout(fetchValues, 250); };
    list.onchange = (ev) => {
      const b = ev.target;
      if (b.dataset.all) { for (const x of shown.values) ticked.set(String(x.value), b.checked); if (!search.value.trim()) ticked.set("@blank@", b.checked); }
      else ticked.set(b.dataset.v, b.checked);
      paint();
    };
    const done = (f) => {
      m.remove();
      if (f === undefined) return;
      if (f === null) delete etree.filters[col]; else etree.filters[col] = f;
      etree.filtered = null; etree.shownCount = PAGE;
      redraw();
    };
    m.querySelector(".fcancel").onclick = () => done();
    m.querySelector(".fclear").onclick = () => done(null);
    m.querySelectorAll(".fsort").forEach((b) => { b.onclick = () => { m.remove(); etree.sort = {col, dir: +b.dataset.dir}; redraw(); }; });
    m.querySelector(".fok").onclick = () => {
      const fv = m.querySelector(".fval");
      const typed = fv && fv.value.trim();
      const condChanged = typed && (!cond || typed !== String(cond.contains ?? cond.value ?? "") || m.querySelector(".fcond select").value !== (cond.op || "contains"));
      if (condChanged) {  // a condition typed in wins over the ticks
        const op = m.querySelector(".fcond select").value;
        return done(op === "contains" ? {contains: typed} : {op, value: typed});
      }
      if (!shown) return done();
      const q = search.value.trim();
      const on = shown.values.map((x) => x.value).filter((v) => isOn(String(v)));
      const more = shown.distinct - shown.values.length;
      if (q) {  // Excel: with a search, only the ticked matches are kept
        if (more > 0 && on.length === shown.values.length && col !== "@type" && col !== "@level") return done({contains: q});
        return done(on.length ? {in: on} : {in: []});
      }
      if (on.length === shown.values.length && (!shown.blanks || blanksOn() || col === "@name")) return done(cond && typed ? undefined : null);
      if (more > 0) {  // unticking among a list that is not all here: keep only what is ticked
        return done({in: on, blanks: blanksOn()});
      }
      return done({in: on, blanks: !!shown.blanks && blanksOn()});
    };
    m.onkeydown = (ev) => { if (ev.key === "Escape") done(); if (ev.key === "Enter" && ev.target.tagName === "INPUT" && ev.target.type !== "checkbox") m.querySelector(".fok").click(); };
    (ops.length && cond ? m.querySelector(".fval") : search).focus();
    fetchValues();
  }
  let lastLines = [];
  const redraw = () => draw().catch((e) => { $("#el-grid").innerHTML = fail(e); });
  $("#el-grid").onclick = async (ev) => {
    const o = ev.target.closest("[data-open]"), m = ev.target.closest("[data-more]");
    const fb = ev.target.closest("[data-fcol]");
    if (fb) return openFilter(fb);
    if (ev.target.closest("[data-fclear]")) { etree.filters = {}; etree.filtered = null; etree.shownCount = PAGE; return redraw(); }
    const h = ev.target.closest("[data-sort]");
    if (h) { const col = h.dataset.sort; etree.sort = etree.sort && etree.sort.col === col ? (etree.sort.dir > 0 ? {col, dir: -1} : null) : {col, dir: 1}; return redraw(); }
    if (o) { etree.open[o.dataset.open] = !etree.open[o.dataset.open]; redraw(); }
    if (m && m.dataset.more === "@subset@") { etree.shownCount = (etree.shownCount || PAGE) + PAGE; return redraw(); }
    if (m) { await load(m.dataset.more || null, true); redraw(); }
  };
  $("#el-collapse").onclick = () => { etree.open = {}; redraw(); };
  const openShown = () => { let n = 0; for (const l of lastLines) if (l.e && l.e.children && !etree.open[l.e.name]) { etree.open[l.e.name] = true; n++; } return n; };
  $("#el-level").onclick = () => { openShown(); redraw(); };
  $("#el-all").onclick = async (ev) => {
    // level by level until nothing is left closed or the grid passes 2,000 rows
    ev.target.disabled = true;
    try { for (let i = 0; i < 50 && lastLines.length < 2000 && openShown(); i++) await draw(); } catch (e) { $("#el-grid").innerHTML = fail(e); }
    ev.target.disabled = false;
  };
  $("#el-subset").onchange = (ev) => { etree.subset = ev.target.value; etree.members = null; etree.shownCount = PAGE; redraw(); };
  let timer = null;
  $("#el-find").oninput = (ev) => {
    clearTimeout(timer);
    const q = ev.target.value.trim();
    if (!q) { $("#el-found").innerHTML = ""; return; }
    timer = setTimeout(async () => {
      try {
        const r = await api("search_elements", {dimension: dim.name, query: q, limit: 20});
        const hits = r.matches || r.elements || r.results || [];
        $("#el-found").innerHTML = hits.length ? `<div class="from" style="margin-bottom:10px">${hits.map((h) => `<button class="crumb" data-path="${esc(JSON.stringify(h.parents || []))}" data-name="${esc(h.name ?? h.element)}">${esc(h.name ?? h.element)}</button>${h.parents && h.parents.length ? ` <span class="tsmall">under ${esc(h.parents.join(", "))}</span>` : ""}`).join("<br>")}</div>` : `<p class="muted">No matches.</p>`;
      } catch (e) { $("#el-found").innerHTML = fail(e); }
    }, 200);
  };
  if (state.findElement) { // from the search box: find it here at once
    const f = $("#el-find");
    f.value = state.findElement;
    state.findElement = null;
    f.dispatchEvent(new Event("input"));
  }
  $("#el-found").onclick = async (ev) => {
    const b = ev.target.closest("[data-name]");
    if (!b) return;
    // open the path to it: its ancestors, nearest parent first, as search_elements gives them
    let parent = (JSON.parse(b.dataset.path)[0]);
    const chain = [];
    while (parent && !chain.includes(parent)) {
      chain.push(parent);
      try { const r = await api("search_elements", {dimension: dim.name, query: parent, limit: 5}); const h = (r.matches || []).find((x) => (x.name ?? x.element) === parent); parent = h && h.parents ? h.parents[0] : null; } catch (e) { parent = null; }
    }
    chain.forEach((x) => { etree.open[x] = true; });
    etree.found = b.dataset.name; etree.scrollToFound = true;
    // a name past the first page of its parent: read pages until it shows (bounded)
    for (let i = 0; i < 20; i++) {
      const page = await load(chain[0] ?? null);
      if (page.items.some((e) => e.name === etree.found) || page.items.length >= page.total) break;
      await load(chain[0] ?? null, true);
    }
    redraw();
  };
  redraw();
}
// Each attribute's description (the user, Dec 3): what it means, for agents and people; Edit sets
// it as dimension descriptions are set (set_description: a commit of its own; empty clears it).
function attrDescCell(a) {
  return `${a.description ? esc(a.description) : `<span class="muted">(none)</span>`} <button class="btn2" data-attr-edit="${esc(a.name)}" style="margin:0 0 0 8px;min-height:28px;padding:3px 10px">Edit</button>`;
}
function drawAttributes(d, p, dim) {
  const attrs = dim.attributes || [];
  $("#pane").innerHTML = `<div class="card"><h3>Attributes</h3>${attrs.length ? `<table class="list"><tr><th>Attribute</th><th>Kind</th><th>Type</th><th>Description</th></tr>${attrs.map((a, i) => `<tr><td><button class="crumb" data-attr="${esc(a.name)}" title="Show on the Elements tab, sorted by it">${esc(a.name)}</button></td><td>${esc(a.kind)}</td><td class="muted">${esc(a.type || "")}</td><td id="ad-${i}">${attrDescCell(a)}</td></tr>`).join("")}</table>
    <p class="muted" style="font-size:12px;margin-bottom:0">The values show beside each element on the Elements tab; click an attribute to see them sorted by it. A description says what an attribute means, where its name does not; agents read it in describe_model.${dim.display_alias ? ` Display alias: ${esc(dim.display_alias)}.` : ""}</p>` : `<p class="muted" style="margin:0">This dimension has no attributes.</p>`}</div>`;
  $("#pane").onclick = async (ev) => {
    const ed = ev.target.closest("[data-attr-edit]");
    if (ed) {
      const i = attrs.findIndex((x) => x.name === ed.dataset.attrEdit), a = attrs[i], cell = $("#ad-" + i);
      cell.innerHTML = `<textarea class="tsearch" rows="2" style="width:100%;min-width:260px;margin:0" aria-label="Description of ${esc(a.name)}" placeholder="What ${esc(a.name)} means">${esc(a.description || "")}</textarea>
        <div class="row" style="margin-top:6px"><button class="btn2" data-attr-save>Save</button><button class="btn2" data-attr-cancel>Cancel</button><span class="muted" style="font-size:12px" data-attr-out>Saved as a commit; Activity shows it and can undo it.</span></div>`;
      $("textarea", cell).focus();
      $("[data-attr-cancel]", cell).onclick = (e) => { e.stopPropagation(); cell.innerHTML = attrDescCell(a); };
      $("[data-attr-save]", cell).onclick = async (e) => {
        e.stopPropagation();
        const value = $("textarea", cell).value.trim();
        if (value === (a.description || "")) { cell.innerHTML = attrDescCell(a); return; }
        e.target.disabled = true; $("[data-attr-out]", cell).textContent = "Saving…";
        try {
          await rpc(serverById(p.sid), "set_description", {model: p.model, dimension: dim.name, attribute: a.name, description: value});
          a.description = value || undefined; cell.innerHTML = attrDescCell(a); refresh(p.sid);
        } catch (err) { e.target.disabled = false; $("[data-attr-out]", cell).innerHTML = fail(err); }
      };
      return;
    }
    const b = ev.target.closest("[data-attr]");
    if (!b) return;
    etree = {key: state.node, kids: {}, open: {}, values: {}, subset: "", sort: {col: b.dataset.attr, dir: 1}, found: null, filters: {}, filtered: null};
    go(state.node, "Elements", true);
  };
}
function drawSubsets(d, p, dim) {
  const own = dim.subsets || [];
  $("#pane").innerHTML = `<div class="card"><h3>Subsets <span class="tag soon">save, edit, delete later</span></h3><table class="list"><tr><th>Subset</th><th>Kind</th><th>Description</th></tr>
    ${["#_All", "#_Leaves", "#_Totals", "#_Default"].map((s) => `<tr><td>${s === "#_Default" ? s : `<button class="crumb" data-subset="${s === "#_All" ? "" : s}">${s}</button>`}</td><td class="muted">standard</td><td></td></tr>`).join("")}
    ${own.map((s) => `<tr><td><button class="crumb" data-subset="${esc(s.name)}">${esc(s.name)}</button></td><td class="muted">${esc(s.kind || "")}${s.stages && s.kind !== "fixed list" ? ` <span class="tsmall">(${esc(s.stages.map((x) => ({text: "names", where: "attributes", data: "values"})[x] || x).join(" + "))})</span>` : ""}${s.changes_with ? ` <span class="tsmall">· changes with ${esc(s.changes_with)}</span>` : ""}</td><td class="muted">${esc(s.description || "")}</td></tr>`).join("")}</table>
    <p class="muted" style="font-size:12px;margin-bottom:0">Click a subset to see its members on the Elements tab.</p></div>`;
  $("#pane").onclick = (ev) => {
    const b = ev.target.closest("[data-subset]");
    if (!b) return;
    etree = null; state.subsetNext = b.dataset.subset;
    go(state.node, "Elements", true);
  };
}

// ----- menus, dialogs, ⌘K ----------------------------------------------------------------------
function menu(x, y, title, items) {
  closeWindows();
  const m = document.createElement("div");
  m.className = "menu";
  m.setAttribute("role", "menu");
  m.style.left = Math.min(x, innerWidth - 240) + "px";
  m.style.top = Math.min(y, innerHeight - 40 * items.length - 40) + "px";
  m.innerHTML = `<div class="mhead">${esc(title)}</div>` + items.map(([label, , note], i) => `<button class="mi" role="menuitem" data-i="${i}"${items[i][1] ? "" : " disabled"}>${esc(label)}${note ? ` <span class="tag soon">${esc(note)}</span>` : ""}</button>`).join("");
  $("#layer").appendChild(m);
  const over = m.getBoundingClientRect().right - (innerWidth - 8);  // a wide menu stays on screen
  if (over > 0) m.style.left = Math.max(8, parseFloat(m.style.left) - over) + "px";
  m.onclick = (ev) => { const b = ev.target.closest("[data-i]"); if (b && items[b.dataset.i][1]) { m.remove(); items[b.dataset.i][1](); } };
}
document.addEventListener("mousedown", (ev) => { if (!ev.target.closest(".menu")) document.querySelectorAll(".menu").forEach((m) => m.remove()); });
// An import dialog: wider, resizable from its corner (CSS) and moved by dragging its title.
function movableDialog(m) {
  const d = m.querySelector(".dialog") || m, h = d.querySelector("h2");
  d.classList.add("wide");
  if (!h) return;
  h.title = "Drag to move; resize from the corner";
  let x = 0, y = 0;
  h.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    const sx = ev.clientX - x, sy = ev.clientY - y;
    const move = (e) => { x = e.clientX - sx; y = Math.max(-60, e.clientY - sy); d.style.transform = `translate(${x}px, ${y}px)`; };
    m.dataset.dragging = "1";  // a drag ending over the backdrop is not a click that closes the dialog
    const up = () => { removeEventListener("pointermove", move); removeEventListener("pointerup", up); setTimeout(() => delete m.dataset.dragging, 0); };
    addEventListener("pointermove", move); addEventListener("pointerup", up);
  });
}

function modal(html) {
  closeModal();
  const back = document.createElement("div");
  back.className = "modal"; back.id = "modal";
  back.innerHTML = `<div class="dialog" role="dialog">${html}</div>`;
  document.body.appendChild(back);
  back.onclick = (ev) => { if (ev.target === back && !back.dataset.dragging) closeModal(); };
  const first = back.querySelector("input");
  if (first) first.focus();
  return back;
}
const closeModal = () => { const m = $("#modal"); if (m) m.remove(); };

function palette() {
  const items = [];
  for (const srv of servers) {
    items.push({n: "server|" + srv.id, label: serverName(srv), where: "server", glyph: "◉"});
    if (srv.status !== "connected") continue;
    for (const m of srv.info.models) {
      items.push({n: `model|${srv.id}|${m.name}`, label: m.name, where: serverName(srv), glyph: "M"});
      const d = peek[srv.id + "|" + m.name];
      if (!d) { described(srv.id, m.name).catch(() => {}); continue; }
      for (const c of userCubes(d)) items.push({n: `cube|${srv.id}|${m.name}|${c.name}`, label: c.name, where: `${serverName(srv)} › ${m.name}`, glyph: "▦"});
      for (const x of userDims(d)) items.push({n: `dim|${srv.id}|${m.name}|${x.name}`, label: x.name, where: `${serverName(srv)} › ${m.name}`, glyph: DIM_ICON});
    }
  }
  closeModal();
  const box = document.createElement("div");
  box.className = "modal"; box.id = "modal"; box.style.background = "var(--g-14241b-2)";
  box.innerHTML = `<div class="palette" role="dialog" aria-label="Search"><input id="pal-q" placeholder="Jump to a server, model, cube, dimension or element" aria-label="Search"><div id="pal-list" style="margin-top:6px;max-height:340px;overflow:auto"></div></div>`;
  document.body.appendChild(box);
  // Elements too, from 3 characters: each connected model's search_elements (name or alias),
  // asked once typing pauses; a choice opens the dimension's Elements tab, found.
  let hi = 0, hits = [], found = [], asked = "", timer = null;
  const draw = () => {
    const q = $("#pal-q").value.trim().toLowerCase();
    hits = items.filter((h) => !q || h.label.toLowerCase().includes(q)).slice(0, 12).concat(q.length >= 3 ? found : []);
    hi = Math.min(hi, Math.max(hits.length - 1, 0));
    $("#pal-list").innerHTML = hits.map((h, i) => `<button class="prow${i === hi ? " hl" : ""}" data-n="${esc(h.n)}"${h.find ? ` data-find="${esc(h.find)}"` : ""}><span class="glyph">${h.glyph}</span>${esc(h.label)}<span class="muted" style="margin-left:auto;font-size:12px">${esc(h.where)}</span></button>`).join("")
      || `<p class="muted">${q.length >= 3 && asked !== q ? "Searching…" : "No matches among the loaded models."}</p>`;
  };
  const elements = () => {
    clearTimeout(timer);
    const q = $("#pal-q").value.trim();
    if (q.length < 3) { found = []; asked = ""; return; }
    timer = setTimeout(async () => {
      const asks = [];
      for (const srv of servers.filter((s) => s.status === "connected")) {
        for (const m of srv.info.models) {
          asks.push(rpc(srv, "search_elements", {model: m.name, query: q, limit: 6}).then((r) => (r.matches || [])
            .filter((x) => state.system || !String(x.dimension).startsWith("#_"))
            .map((x) => ({n: `dim|${srv.id}|${m.name}|${x.dimension}`, find: x.element, label: x.element, glyph: "•",
                          where: `${x.dimension} · ${m.name}${x.match === "exact" ? "" : ` (${x.match})`}`, exact: x.match === "exact"})), () => []));
        }
      }
      const all = (await Promise.all(asks)).flat();
      if ($("#pal-q") && $("#pal-q").value.trim() === q) {
        found = all.sort((a, b) => b.exact - a.exact).slice(0, 12);
        asked = q.toLowerCase();
        draw();
      }
    }, 250);
  };
  box.onclick = (ev) => { const b = ev.target.closest("[data-n]"); if (b) { closeModal(); if (b.dataset.find) state.findElement = b.dataset.find; go(b.dataset.n, b.dataset.find ? "Elements" : undefined); } else if (ev.target === box) closeModal(); };
  $("#pal-q").oninput = () => { hi = 0; draw(); elements(); };
  $("#pal-q").onkeydown = (ev) => {
    if (ev.key === "ArrowDown") { hi++; draw(); ev.preventDefault(); }
    else if (ev.key === "ArrowUp") { hi = Math.max(0, hi - 1); draw(); ev.preventDefault(); }
    else if (ev.key === "Enter" && hits[hi]) { closeModal(); if (hits[hi].find) state.findElement = hits[hi].find; go(hits[hi].n, hits[hi].find ? "Elements" : undefined); }
  };
  draw();
  $("#pal-q").focus();
}
document.addEventListener("keydown", (ev) => {
  if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") { ev.preventDefault(); palette(); }
  else if (ev.key === "Escape") { closeModal(); closeWindows(); }
});
$("#open-palette").onclick = palette;
// The sidebar button (Dec 25): a panel with a chevron saying what a click does, ‹ hides, › shows.
function showTreeButton() {
  const hid = state.treeHidden || state.maximised, b = $("#toggle-tree"), label = hid ? "Show the sidebar" : "Hide the sidebar";
  b.title = label; b.setAttribute("aria-label", label); b.setAttribute("aria-expanded", String(!hid));
  b.innerHTML = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"></rect><path d="M9 4v16"></path><path d="${hid ? "M13.5 9.5 16 12l-2.5 2.5" : "M16 9.5 13.5 12l2.5 2.5"}"></path></svg>`;
}
// Full view hides the sidebar: the button leaves full view and shows it (the user, Dec 29).
const leaveFullView = () => { if (!state.maximised) return false; state.maximised = false; document.body.classList.remove("maxed"); return true; };
$("#toggle-tree").onclick = () => {
  if (leaveFullView()) { state.treeHidden = false; store.set("treeHidden", false); showTreeButton(); renderTree(); renderMain(); return; }
  state.treeHidden = !state.treeHidden; store.set("treeHidden", state.treeHidden); showTreeButton(); renderTree();
};
showTreeButton();

// ----- refresh and the "changed" banner ---------------------------------------------------------
function refresh(sid) {
  for (const k of Object.keys(descs)) if (!sid || k.startsWith(sid + "|")) { delete descs[k]; delete peek[k]; }
  etree = null;
  $("#banner").classList.add("hidden");
  Promise.all(servers.filter((s) => !sid || s.id === sid).filter((s) => s.status !== "disconnected" || s.token).map((s) => connect(s, true))).then(() => {
    for (const s of servers) if (s.info) for (const m of s.info.models) seen[s.id + "|" + m.name] = m.version;
    renderTree(); renderMain();
  });
}
$("#refresh").onclick = () => { for (const pv of Object.values(pivots)) pv.sort = null; refresh(); syncTheme(); };
// ----- locale (display formats): each person's own, kept in this browser, over the server's ------
// default (locale.rs, chosen in Niisa Control). It decides how values, date attribute values and
// times show here; what agents read and what is exported stay exact.
// LOCALE_NAMES, serverLocale, myLocale and shownLocale are at the top (store).
function showLocale() { /* the header menu names the locale when it opens */ }
async function syncLocale() {
  const was = shownLocale();
  try { const r = await fetch("/locale"); if (r.ok) serverLocale = (await r.json()).locale; } catch (e) { /* the server is away: keep the locale shown */ }
  showLocale();
  if (shownLocale() !== was) renderMain();
}
function localeMenu(x, y) {
  const mine = myLocale();
  const pick = (l) => { store.set("locale", l); renderMain(); };
  menu(x, y, "Numbers and dates", [
    [`${mine ? "\u2003" : "✓ "}Server default (${localeName(serverLocale)})`, () => pick(null)],
    ...Object.entries(LOCALE_NAMES).map(([l, n]) => [`${mine === l ? "✓ " : "\u2003"}${n}`, () => pick(l)]),
    [`${mine === NO_FORMATS ? "✓ " : "\u2003"}None (exact values)`, () => pick(NO_FORMATS)]]);
}
addEventListener("focus", syncLocale);
showLocale();
syncLocale();

// ----- colour theme (theme.rs): one choice for this computer, shared with Niisa Control ---------
const THEMES = ["green", "blue", "purple", "orange", "monochrome", "dark"];
const themeName = (t) => t[0].toUpperCase() + t.slice(1);
function showTheme(t) { if (THEMES.includes(t)) document.documentElement.dataset.theme = t; }
async function syncTheme() {
  try { const r = await fetch("/theme"); if (r.ok) showTheme((await r.json()).theme); } catch (e) { /* the server is away: keep the colours shown */ }
}
function themeMenu(x, y) {
  const now = document.documentElement.dataset.theme || "green";
  menu(x, y, "Colour theme", THEMES.map((t) => [`${t === now ? "✓ " : "\u2003"}${themeName(t)}`, async () => {
    showTheme(t);
    try {
      const a = await fetch("/theme", {method: "POST", headers: {"Content-Type": "application/json", "X-Niisa-Token": servers[0].token || ""}, body: JSON.stringify({theme: t})});
      if (!a.ok) throw new Error((await a.json().catch(() => ({}))).error || `answered ${a.status}`);
    } catch (e) { showTheme(now); toast(`The theme was not saved: ${esc(e.message)}`, true); }
  }]));
}
// The header's menu (Dec 25: the buttons gave the live line too little room): docs, the colour
// theme, numbers and dates, and how this page was opened. Each choice opens where the menu was.
$("#more").onclick = () => {
  const r = $("#more").getBoundingClientRect(), x = r.right - 240, y = r.bottom + 4;
  const theme = themeName(document.documentElement.dataset.theme || "green");
  menu(x, y, "Niisa Explorer", [
    ["Docs ↗", () => window.open("https://www.niisa.io/docs/", "_blank", "noopener")],
    [`Colour theme: ${theme} ›`, () => themeMenu(x, y)],
    [`Numbers and dates: ${localeName(shownLocale())}${myLocale() ? "" : " (server default)"} ›`, () => localeMenu(x, y)],
    ["🔒 Opened by link: anyone with the link can use this page", null]]);
};
// A change made in Niisa Control shows when this window is next looked at.
addEventListener("focus", syncTheme);
document.addEventListener("visibilitychange", () => { if (!document.hidden) syncTheme(); });
const modelStates = (info) => Object.fromEntries([...info.models.map((m) => [m.name, "open " + (m.warnings || []).join(" ")]), ...(info.unavailable || []).map((u) => [u.name, u.state + " " + u.problem])]);
let opening = true; // a model is opening: ask again sooner
async function poll() {
  const changed = [];
  opening = false;
  for (const srv of servers) {
    if (srv.status !== "connected") continue;
    try {
      const info = await rpc(srv, "server_info"), was = modelStates(srv.info), now = modelStates(info), p = parse(state.node);
      srv.info = info;
      if (JSON.stringify(was) !== JSON.stringify(now)) {
        renderTree(); // a model opened, went down, or needs attention
        if (p.sid === srv.id && (p.kind === "server" || (p.model && was[p.model] !== now[p.model]))) renderMain();
      }
      opening = opening || (info.unavailable || []).some((u) => u.state === "opening");
      for (const m of info.models) {
        const k = srv.id + "|" + m.name;
        if (seen[k] !== undefined && m.version !== seen[k]) changed.push({srv, m, was: seen[k]});
      }
    } catch (e) { /* lost() handles it */ }
  }
  const b = $("#banner");
  if (!changed.length || b.dataset.later === changed.map((c) => c.srv.id + c.m.name + c.m.version).join()) return;
  b.innerHTML = changed.map((c) => `<b>${esc(serverName(c.srv))} › ${esc(c.m.name)} changed</b> since you opened it (version ${c.was} → ${c.m.version}).`).join(" ")
    + ` <button class="btn2" id="banner-refresh">Refresh</button><button class="btn2" id="banner-later">Later</button>`;
  b.classList.remove("hidden");
  $("#banner-refresh").onclick = () => refresh();
  $("#banner-later").onclick = () => { b.dataset.later = changed.map((c) => c.srv.id + c.m.name + c.m.version).join(); b.classList.add("hidden"); };
}

// ----- start ----------------------------------------------------------------------------------
loadServers();
readHash();
// an address typed or pasted by hand (writeHash replaces it without this event)
addEventListener("hashchange", () => {
  const before = state.node;
  readHash();
  if (state.node !== before) state.history.push(before);
  closeWindows(); renderTree(); renderMain();
});
renderTree();
renderMain();
Promise.all(servers.map((s) => connect(s, true))).then(() => {
  const here = servers[0];
  if (here.status === "connected" && here.info.models.length === 1 && state.node === "server|here" && !location.hash) {
    state.open["model|here|" + here.info.models[0].name] = true;
  }
  renderTree(); renderMain();
});
let polling = false; // one at a time: a busy server may take longer than this to answer
let polled = Date.now();
setInterval(() => { if (!polling && Date.now() - polled > (opening ? 1500 : 9500)) { polling = true; poll().finally(() => { polling = false; polled = Date.now(); }); } }, 1000);

// ----- a link's map: each source cell, the link cell it fills, and where the rules put it --------
async function drawLinkMap(box, d, p, l, offset = 0) {
  const srv = serverById(p.sid), PAGE_MAP = 100;
  const r = await rpc(srv, "link_map", {model: p.model, link: l.name, offset, limit: PAGE_MAP});
  const dest = [];
  for (const c of d.cubes) for (const [i, text] of c.rules.entries()) if (cubeRefs(text).includes(l.name)) {
    let pins = {};
    try { pins = await targetOf(d, p, c, text); } catch (e) { /* not a plain target */ }
    dest.push({cube: c.name, n: i + 1, rule: (text.match(/^\s*rule\s+(\S+)/) || [])[1], pins, dims: c.dimensions});
  }
  const srcDims = r.rows.length ? Object.keys(r.rows[0].source) : [];
  const fixed = srcDims.filter((k) => r.rows.every((x) => x.source[k] === r.rows[0].source[k]));
  const vary = srcDims.filter((k) => !fixed.includes(k));
  const mapped = Object.values(r.map).map((m) => m.dimension);
  const into = Object.keys(r.map);
  const pinNote = (k) => k in (r.pins || {}) ? "pinned" : mapped.includes(k) ? "" : "summed: read at its top";
  const cellBtn = (o, label) => `<button class="crumb" style="text-align:left;padding:0" data-cellref="${esc(JSON.stringify(o))}">${label}</button>`;
  const counts = {};
  for (const x of r.rows) { const k = JSON.stringify(x.into); counts[k] = (counts[k] || 0) + 1; }
  box.innerHTML = `<p style="margin:0 0 6px">From <b>${esc(r.model)} › ${esc(r.cube)}</b>, every cell at ${fixed.map((k) => `<b>${esc(k)}: ${esc(r.rows[0].source[k])}</b>${pinNote(k) ? ` <span class="muted">(${pinNote(k)})</span>` : ""}`).join(", ") || "—"}.</p>
    <p style="margin:0 0 10px">Into <b>${esc(l.name)}</b> by ${esc(into.map((t) => `${t} ← ${r.map[t].dimension}${r.map[t].attribute ? ` (attribute ${r.map[t].attribute})` : ""}`).join(", "))}${dest.length ? `; then ${dest.map((x) => `rule <b>${esc(x.rule)}</b> puts it in <b>${esc(x.cube)}</b>${Object.keys(x.pins).length ? ` at ${esc(Object.entries(x.pins).map(([k, v]) => `${k}: ${v}`).join(", "))}` : ""}`).join("; ")}` : "; no rule reads it yet"}.</p>
    <div class="gridbox"><table class="list"><tr>${vary.map((k) => `<th>${esc(k)}</th>`).join("")}<th style="text-align:right">Value</th><th>→ ${esc(l.name)}</th>${dest.map((x) => `<th>→ ${esc(x.cube)} <span class="tsmall">rule ${x.n}</span></th>`).join("")}</tr>
    ${r.rows.map((x) => {
      const ok = Object.values(x.into).every((v) => v !== null);
      const link = Object.entries(x.into).map(([k, v]) => v ?? `<span class="error">no ${esc(k)} for this</span>`).join(", ");
      return `<tr${ok ? "" : ` class="muted"`}>${vary.map((k) => `<td>${cellBtn({model: r.model, cube: r.cube, cell: x.source}, esc(x.source[k]))}</td>`).join("")}<td style="text-align:right;font-variant-numeric:tabular-nums">${esc(x.value)}</td>
        <td>${ok ? cellBtn({model: p.model, cube: l.name, cell: x.into}, esc(link)) + (counts[JSON.stringify(x.into)] > 1 ? ` <span class="tsmall">adds up with ${counts[JSON.stringify(x.into)] - 1} more</span>` : "") : link + ` <span class="tsmall">left out</span>`}</td>
        ${dest.map((t) => `<td>${ok ? cellBtn({model: p.model, cube: t.cube, cell: {...t.pins, ...x.into}}, esc(t.dims.map((k) => k in t.pins ? t.pins[k] : x.into[k]).filter((v) => v !== undefined).join(", "))) : ""}</td>`).join("")}</tr>`;
    }).join("")}</table></div>
    <div class="row" style="margin-top:8px;font-size:13px"><span class="muted">${r.total ? `Rows ${fmtNum(offset + 1)}–${fmtNum(offset + r.rows.length)} of ${fmtNum(r.total)} source cells.` : "No source cell holds a value."} Click any cell for its properties.</span>
      ${offset ? `<button class="btn2" data-mappage="${offset - PAGE_MAP}" style="min-height:30px;padding:2px 10px">‹ previous ${PAGE_MAP}</button>` : ""}${offset + r.rows.length < r.total ? `<button class="btn2" data-mappage="${offset + PAGE_MAP}" style="min-height:30px;padding:2px 10px">next ${PAGE_MAP} ›</button>` : ""}</div>`;
  box.onclick = (ev) => {
    const pg = ev.target.closest("[data-mappage]");
    if (pg) { pg.textContent = "Reading…"; return drawLinkMap(box, d, p, l, Math.max(0, +pg.dataset.mappage)).catch((e) => { box.innerHTML = fail(e); }); }
    const b = ev.target.closest("[data-cellref]");
    if (!b) return;
    const o = JSON.parse(b.dataset.cellref);
    cellWindow({sid: p.sid, model: o.model}, o.cube, o.cell, ev.clientX, ev.clientY, b);
  };
}

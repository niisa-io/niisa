// SPDX-License-Identifier: AGPL-3.0-only
// Runs the Explorer's script with a server whose server_info never answers (the model's lock is
// taken) and prints what it asked and drew. A page as small as the script needs: every element is
// a stand-in, kept by its selector; #engine exists once a drawing holds it.
"use strict";
const fs = require("fs"), vm = require("vm");
const token = process.argv[3] === "disconnected" ? "" : "t".repeat(32);
const made = {}, asked = {}, pending = {};
let timers = [], now = 0;
function element(name) {
  const e = {name, innerHTML: "", textContent: "", dataset: {}, style: {}, value: "", children: [], classList: {add() {}, remove() {}, toggle() {}, contains: () => false},
    addEventListener() {}, setAttribute() {}, getAttribute: () => null, querySelectorAll: () => [], querySelector: () => element("inner"), appendChild() {}, append() {}, remove() {}, focus() {},
    closest: () => null, getBoundingClientRect: () => ({left: 0, top: 0, width: 0, height: 0}), insertAdjacentHTML(_, html) { e.innerHTML += html; }};
  return e;
}
const find = (sel) => {
  if (sel === "#engine" && !(made["#pane"] && made["#pane"].innerHTML.includes('id="engine"'))) return null;
  return made[sel] = made[sel] || element(sel);
};
const ENGINE = {window_s: 60, calls_per_s: 1, busy_percent: 97, waiting: 952, longest_wait_ms: 116488, running: null, tools: [], slow: [], series: [],
  wait_ms: {p50: 1, p99: 1, max: 1}, work_ms: {p50: 1, p99: 1, max: 1}, sessions: {total: 1000, most: 1000, active: 900, silent: 0, since_start: 1000, last_left_s: null, shown: []}};
// "committing": an agent's commit holds the server while a read of the page waits.
const committing = process.argv[3] === "committing";
if (committing) Object.assign(ENGINE, {running: {tool: "commit_sandbox", model: "niisa-finance", client: "forecaster", session: 3, ms: 1200}, waiting: 2});
const store = {getItem: () => null, setItem() {}, removeItem() {}};
const location = {search: token ? `?token=${token}` : "", hash: "", origin: "http://x", host: "x", pathname: "/", href: "http://x/"};
// The page's clock is the timers' clock, so "waited 3 s" is known.
const PageDate = committing ? class extends Date { static now() { return now; } } : Date;
const box = {console, URLSearchParams, URL, JSON, Math, Date: PageDate, Promise, location, localStorage: store, sessionStorage: store, history: {replaceState() {}}, innerWidth: 1000, innerHeight: 800,
  navigator: {clipboard: {}, platform: ""}, addEventListener() {}, requestAnimationFrame() {}, matchMedia: () => ({matches: false, addEventListener() {}}),
  document: {hidden: false, body: element("body"), documentElement: element("html"), querySelector: find, querySelectorAll: () => [], createElement: element, addEventListener() {}, getElementById: (i) => find("#" + i), title: ""},
  setInterval: (f, every) => timers.push({f, every, next: now + every}), clearInterval: (i) => { if (i) timers[i - 1] = null; }, setTimeout: () => 0, clearTimeout() {},
  fetch: (_, o) => {
    const {tool} = JSON.parse(o.body);
    asked[tool] = (asked[tool] || 0) + 1;
    if (tool === "engine_info") return Promise.resolve({status: 200, json: () => Promise.resolve({ok: true, result: ENGINE})});
    if (process.argv[3] === "answers-once" && asked[tool] === 1) {
      return Promise.resolve({status: 200, json: () => Promise.resolve({name: "s", engine: "e", models: [], open_sandboxes: 0, uptime_seconds: 1, memory_mb: 1, details: {}, sessions: [], series: []})});
    }
    pending[tool] = (pending[tool] || 0) + 1;
    return new Promise(() => {});
  }};
box.window = box; box.globalThis = box;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), box);
(async () => {
  const settle = async () => { for (let i = 0; i < 50; i++) await new Promise(setImmediate); };
  await settle();
  const waits = [];
  if (committing) vm.runInContext('rpc(servers[0], "read_slice", {}).catch(() => {})', box);
  for (now = 1000; now <= 120000; now += 1000) { // two minutes of the page's timers
    for (const t of timers.slice()) if (t && now >= t.next) { t.next += t.every; t.f(); }
    await settle();
    if (committing && (now === 1000 || now === 5000)) waits.push(made["#waiting"] ? made["#waiting"].textContent : "");
  }
  if (committing) { console.log(JSON.stringify({waits})); process.exit(0); }
  console.log(JSON.stringify({asked, pending, engine: made["#engine"] ? made["#engine"].innerHTML : ""}));
  process.exit(0);
})();

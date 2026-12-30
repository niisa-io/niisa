// SPDX-License-Identifier: AGPL-3.0-only
// Runs the Explorer's Map code (ui.js, the "Map" section) on made-up models and prints what it drew
// as JSON: every island placed, every track routed, the names on the page, for test_explorer_map.py.
"use strict";
const fs = require("fs"), vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const map = js.slice(js.indexOf("// ----- Map (roadmap 0.2 item 6)"), js.indexOf("// ----- Activity (docs/activity-design.md)"));
const refs = js.match(/^const cubeRefs = .*$/m)[0];
const box = {console, Math, JSON, Number, String, Object, Array, Set, isFinite, Infinity, parseInt};
vm.createContext(box);
vm.runInContext(`
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const fmtNum = (n) => Number(n).toLocaleString("en-US");
const highlight = (t) => esc(t);
const store = {get: (k, d) => d, set() {}};
const state = {};
${refs}
${map}
this.mapInside = mapInside;
this.cubeRefs = cubeRefs;
this.run = (data, sel) => {
  const S = mapLayout(mapGraph(data));
  const T = {name: "green", dark: false, grey: false, ground: "#f6f9f6", card: "#ffffff", ink: "#15241b", muted: "#4b6355", line: "#dbe7df", soft: "#ecf5ef", deep: "#14532d", accent: "#16a34a", pale: "#dcfce7", cut: "#ffffff", onAccent: "#06140b", ribop: 0.3, gridop: 0.1};
  const html = mapView({id: "here"}, data, S, sel || null, T);
  return {nodes: Object.fromEntries(Object.entries(S.nodes).map(([k, n]) => [k, {x: n.x, y: n.y, w: n.w}])), links: S.links.map((l) => ({a: l.a, b: l.b, n: l.n, rule: !!l.rule, pts: l.pts, at: l.at})), html};
};`, box);
const cube = (n, rules) => ({n, d: "", rules: rules.map((t) => ({n: "", d: "", t, r: box.cubeRefs(t)}))});
const out = {};
// A loop (Sales and Finance read each other), a model on its own, and a link from a model this caller cannot see.
const D = {
  Sales: {d: "Sales by product.", cubes: [cube("Sales", ["[Units] = 1", "[Price] = FX![]"])], links: [{n: "FX", m: "Finance", c: "Rates"}]},
  Finance: {d: "", cubes: [cube("PnL", ["[Revenue] = SalesAll![]"]), cube("Rates", [])], links: [{n: "SalesAll", m: "Sales", c: "Sales"}, {n: "Payroll", m: "Hidden HR", c: "Payroll"}]},
  Alone: {d: "On its own.", cubes: [cube("C", [])], links: []},
};
out.small = box.run({D, bytes: {Sales: 3e8, Finance: 2.5e7, Alone: 7e6}, ids: Object.keys(D)});
out.selected = box.run({D, bytes: {}, ids: Object.keys(D)}, "Finance");
// Twelve models in a chain plus spokes into one: every one placed apart, no column order search blow-up.
const many = {};
for (let i = 0; i < 12; i++) many["M" + i] = {d: "", cubes: [cube("C", ["[a] = 1"])], links: i ? [{n: "L" + i, m: i % 3 ? "M" + (i - 1) : "M0", c: "C"}] : []};
out.many = box.run({D: many, bytes: {}, ids: Object.keys(many)});
// Inside Finance: its cubes, a rule from one to the other, Sales around them both ways, and a
// link from a model this caller cannot see.
const D2 = {...D, Finance: {...D.Finance, cubes: [cube("PnL", ["[Revenue] = SalesAll![]", "[Fx] = Rates![]", "[Pay] = Payroll![]"]), cube("Rates", [])]}};
const inside = box.mapInside({D: D2}, "Finance");
out.inside = {...box.run(inside), kind: inside.inside.kind};
out.insideCube = box.run(inside, "PnL");
process.stdout.write(JSON.stringify(out));

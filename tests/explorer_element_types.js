// SPDX-License-Identifier: AGPL-3.0-only
// Takes the Explorer's elementTypes() and fills the Cell properties tags for a stand-in cell.
"use strict";
const text = require("fs").readFileSync(process.argv[2], "utf8");
const source = text.match(/^function elementTypes\(.*?^}$/ms)[0];
const facts = {Account: {name: "Revenue", children: 3, type: null}, Measure: {name: "Note", children: 0, type: "text"},
               Month: {name: "Jan", children: 0, type: null}, Rate: {name: "FX", children: 0, type: "fixed(4)"}};
global.factsOf = async (srv, model, dim, names) => [facts[dim]];
global.versionOf = () => 1;
const elementTypeCache = {};
const spans = Object.keys(facts).map((d) => ({dataset: {etype: d}, textContent: "", title: ""}));
const box = {querySelectorAll: () => spans};
eval(`(${source})`)({id: "s"}, "M", Object.fromEntries(Object.entries(facts).map(([d, f]) => [d, f.name])), box);
setTimeout(() => console.log(JSON.stringify(Object.fromEntries(spans.map((s) => [s.dataset.etype, [s.textContent, s.title]])))), 50);

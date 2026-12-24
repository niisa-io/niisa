// SPDX-License-Identifier: AGPL-3.0-only
// Takes the Explorer's movable() and drags a stand-in window by its bar and by its corner.
"use strict";
const text = require("fs").readFileSync(process.argv[2], "utf8");
const source = [...text.matchAll(/^function movable\(.*?^}$/gms)].pop()[0]; // the one that counts
const element = () => ({on: {}, style: {}, kids: [], offsetLeft: 50, offsetTop: 60,
  addEventListener(k, f) { this.on[k] = f; }, setPointerCapture() {}, appendChild(k) { this.kids.push(k); }, classList: {add() {}},
  getBoundingClientRect: () => ({width: 460, height: 400}), querySelector: () => null});
global.document = {createElement: element}; global.innerWidth = 1000; global.innerHeight = 800;
const win = element(), bar = element();
eval(`(${source})`)(win, bar);
const at = (x, y) => ({clientX: x, clientY: y, pointerId: 1, button: 0, target: {closest: () => null}, preventDefault() {}});
const pull = (e, from, to) => { e.on.pointerdown(at(...from)); e.on.pointermove(at(...to)); e.on.pointerup(at(...to)); };
pull(bar, [100, 70], [120, 120]);
const moved = [win.style.left, win.style.top];
bar.on.pointermove(at(400, 400));
const let_go = [win.style.left, win.style.top], grip = win.kids[0];
pull(grip, [505, 455], [565, 405]);
const sized = [win.style.width, win.style.height];
pull(grip, [505, 455], [0, 0]);
console.log(JSON.stringify({moved, let_go, sized, least: [win.style.width, win.style.height], wired: text.split('movable(win, $(".wbar", win));').length - 1}));

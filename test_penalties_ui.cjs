const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/static/penalties.js', 'utf8').replace(
  'return {render};', 'return {render, coverageNotes, setData: data => { st.data = data; }};'
);
const RealDate = Date;
class Clock extends RealDate {
  constructor(...args) { super(...(args.length ? args : ['2026-12-13T12:00:00'])); }
  static now() { return new RealDate('2026-12-13T12:00:00').getTime(); }
}
const ctx = {Date: Clock, window: {}, localStorage: {getItem: () => null}, document: {createElement: () => ({}), head: {appendChild() {}}}};
vm.runInNewContext(source, ctx);
const ui = ctx.window.WBOPSPenalties;
ui.setData({groups: [{key: 'fbs', title: 'Сроки и отмены FBS'}]});
const report = {synced_at: '2026-12-04', last_day: '2026-12-03', last_sale: '2026-12-04'};
let notes = ui.coverageNotes(report, {group: 'fbs'}, '2026-12-13');
assert.equal(notes.length, 2);
assert.match(notes[0], /04\.12\.2026/);
assert.match(notes[1], /остальные типы скрыты/);
assert.equal(ui.coverageNotes(report, {group: ''}, '2026-12-04').length, 0);
assert.equal(ui.coverageNotes({...report, last_sale: '2026-12-12'}, {group: ''}, '2026-12-13').length, 0);

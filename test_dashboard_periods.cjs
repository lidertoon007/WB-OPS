const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('app/static/dashboard.js', 'utf8').replace(
  'return {render};',
  'return {render, presets, iso, setState: x => { st = x; }, tileHtml};'
);

function dashboard(now) {
  const RealDate = Date;
  class Clock extends RealDate {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return new RealDate(now).getTime(); }
  }
  const ctx = {Date: Clock, window: {}, document: {createElement: () => ({}), head: {appendChild() {}}}};
  vm.runInNewContext(source, ctx);
  return ctx.window.WBOPSDashboard.create();
}

for (const [now, monthEnd, weekEnd] of [
  ['2026-12-13T12:00:00', '2026-12-12', '2026-12-12'],
  ['2026-12-01T12:00:00', '2026-12-01', '2026-11-30'],
  ['2027-01-01T12:00:00', '2027-01-01', '2026-12-31'],
]) {
  const d = dashboard(now), p = d.presets('2026-11-25');
  const current = p.find(x => x[0] === 'month:0');
  assert.equal(d.iso(current[2]), now.slice(0, 7) + '-01');
  assert.equal(d.iso(current[3]), monthEnd);
  assert.equal(d.iso(p.find(x => x[0] === 'week:0')[3]), weekEnd);
}

const d = dashboard('2026-12-13T12:00:00');
d.setState({preset: 'month:0', data: {options: {last_day: '2026-11-25'}, current: {revenue: 0}, previous: {revenue: 10}}});
const output = d.tileHtml({id: 'sales', title: 'Выручка', v: 'revenue', hint: '', good: 'up'});
assert.match(output, /—/);
assert.doesNotMatch(output, /-10/);

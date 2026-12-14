/* Targeted async controller tests: real drawPhotoForm function, controlled API promises. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../app/static/transfer.js'), 'utf8');
const begin = source.indexOf('  function drawPhotoForm() {');
const end = source.indexOf('  function drawForm() {', begin);
assert(begin >= 0 && end > begin);

function harness() {
  const output = {innerHTML: '', textContent: '', querySelector: () => null};
  const fields = Object.fromEntries(['source', 'target', 'article', 'offers'].map(name => [name, {value: name}]));
  const button = {disabled: false};
  const box = {
    innerHTML: '',
    querySelector(selector) {
      if (selector === '[data-photo-result]') return output;
      if (selector === '[data-photo-preview]') return button;
      return fields[selector.match(/data-photo-(\w+)/)[1]];
    },
    querySelectorAll: () => Object.values(fields),
  };
  const pending = [];
  const context = vm.createContext({
    root: {querySelector: () => box}, st: {cabinets: [{id: 'source', ready: true, marketplace: 'wildberries'}, {id: 'target', ready: true, marketplace: 'ozon'}]}, cabOption: () => '', esc: String,
    api: (...args) => new Promise((resolve, reject) => pending.push({resolve, reject, args})),
    encodeURIComponent,
  });
  vm.runInContext(`${source.slice(begin, end)}; drawPhotoForm();`, context);
  return {output, fields, button, pending, start: () => button.onclick({currentTarget: button})};
}

const preview = {
  id: 'preview-id', state: 'preview', results: [],
  snapshot: {nm_id: 1, vendor_code: 'source', title: 'Source', photos: [], targets: [], api_supported: true},
};

test('each editable field invalidates an in-flight preview before success arrives', async () => {
  for (const name of ['source', 'target', 'article', 'offers']) {
    const h = harness();
    const work = h.start();
    h.fields[name].value = 'changed';
    h.fields[name].oninput();
    h.pending[0].resolve(preview);
    await work;
    assert.equal(h.output.innerHTML, '', name);
    assert.equal(h.output.textContent, '', name);
    assert.equal(h.button.disabled, name === 'source' || name === 'target', name);
  }
});

test('change event also invalidates preview and stale errors stay hidden', async () => {
  const h = harness();
  const work = h.start();
  h.fields.target.onchange();
  h.pending[0].reject(new Error('stale error'));
  await work;
  assert.equal(h.output.textContent, '');
  assert.equal(h.button.disabled, false);
});

test('duplicate preview clicks produce one API request; current preview can render', async () => {
  const h = harness();
  const work = h.start();
  await h.start();
  assert.equal(h.pending.length, 1);
  h.pending[0].resolve(preview);
  await work;
  assert.match(h.output.innerHTML, /preview-id\/jpg.zip/);
  assert.match(h.output.innerHTML, /data-photo-confirm/);
});

test('WebP preview renders ZIP fallback without apply or confirmation', async () => {
  const h = harness();
  const work = h.start();
  h.pending[0].resolve({...preview, snapshot: {...preview.snapshot, api_supported: false, api_blockers: ['WebP needs public JPG']}});
  await work;
  assert.match(h.output.innerHTML, /preview-id\/jpg.zip/);
  assert.doesNotMatch(h.output.innerHTML, /data-photo-confirm|data-photo-apply/);
});

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let code = fs.readFileSync('app/static/reviews.js', 'utf8');
function stub(name) {
  const start = code.indexOf(`function ${name}(`), body = code.indexOf('{', start);
  assert(start >= 0, name);
  let depth = 1, end = body + 1;
  while (depth) { if (code[end] === '{') depth++; if (code[end] === '}') depth--; end++; }
  code = code.slice(0, body + 1) + code.slice(end - 1);
}
for (const name of ['drawFilters', 'drawCounters', 'drawList', 'drawBulk', 'redrawRow']) stub(name);
code = code.replace('return {render, reload: () => load(true)};', 'return {st, photos, query, readUrl, loadPhotos, rowHtml, syncAll, send, regenerate, groupAction, setRoot: value => root = value};');
const requests = [], banner = {}, button = {}, toast = {style: {}};
let fail = false, polls = 0, warnings = ['Карточки <Ozon> недоступны: нет названий и артикулов'];
const row = {id: 'ozon:oz1:remote', marketplace: 'ozon', product_id: 111, product_name: 'Брюки & джинсы <Ozon>', vendor_code: 'OZ-<001>', author_name: null, review_photos: [{url: 'https://ir.ozone.ru/s3/reviews/full.jpg?a=1&b=2', thumbnail_url: 'https://ir.ozone.ru/s3/reviews/thumbnail.jpg'}, {url: 'javascript:alert(1)'}], tags: [], answer: 'Спасибо за отзыв!', status: 'draft'};
const meta = {publishing: {enabled: true}, cabinets: [
  {id: 'wb1', name: 'WB', marketplace: 'wildberries', supported: true, token_configured: true, reviews: true},
  {id: 'oz1', name: 'Ozon', marketplace: 'ozon', supported: true, token_configured: true, reviews: true},
]};
const context = {window: {}, URL, URLSearchParams, setTimeout: (callback, delay) => { if (delay === 2000) callback(); return 1; }, clearTimeout() {},
  location: {pathname: '/reviews/ozon', search: '?marketplace=wildberries&answer=unanswered'}, history: {replaceState() {}},
  document: {createElement: () => ({}), getElementById: id => id === 'toast' ? toast : true},
  fetch: async (url, options = {}) => {
    requests.push({url, options});
    const result = (data, ok = true) => ({ok, status: ok ? 200 : 403, json: async () => data});
    if (url.startsWith('/api/ozon/sync/')) {
      if (options.method === 'POST') { polls = 0; return result({status: 'running', received: 0}); }
      assert(url.endsWith('/status')); polls++;
      if (polls === 1) return result({status: 'running', received: 2});
      return fail ? result({status: 'error', error: 'Ozon: доступ к отзывам не подключён'}) : result({status: 'completed', received: 3, warnings});
    }
    if (url.startsWith('/api/reviews?')) { assert.equal(new URLSearchParams(url.split('?')[1]).get('marketplace'), 'ozon'); return result({items: [row], meta, total: 1, counts: {draft: 1}}); }
    if (url.startsWith('/api/inbox?')) { assert.equal(new URLSearchParams(url.split('?')[1]).get('marketplace'), 'ozon'); return result([row]); }
    if (url.includes('/check/')) return result({ok: true});
    return result({});
  }
};
vm.runInNewContext(code, context);
const list = context.window.WBOPSOzonReviews;
list.setRoot({querySelector: selector => selector === '[data-sync]' ? button : selector === '[data-banner]' ? banner : {classList: {add() {}, remove() {}}}});
list.st.meta = meta; list.st.data = {items: [row]};
(async () => {
  list.readUrl();
  assert.equal(list.st.f.marketplace, 'ozon');
  assert.equal(new URLSearchParams(list.query()).get('marketplace'), 'ozon');
  // A matching WB product ID must never leak its cached image into Ozon.
  list.photos[111] = 'https://basket-01.wbbasket.ru/wb-product.jpg';
  const html = list.rowHtml(row);
  assert.match(html, /Брюки &amp; джинсы &lt;Ozon&gt;/);
  assert.match(html, /OZ-&lt;001&gt; · 111/);
  assert.match(html, /<b>Имя:<\/b> Аноним/);
  assert.match(html, /href="https:\/\/ir\.ozone\.ru\/s3\/reviews\/full\.jpg\?a=1&amp;b=2"/);
  assert.match(html, /src="https:\/\/ir\.ozone\.ru\/s3\/reviews\/thumbnail\.jpg"/);
  assert.doesNotMatch(html, /javascript:|wb-product\.jpg/);
  assert.match(list.rowHtml({...row, author_name: 'Ирина'}), /<b>Имя:<\/b> Ирина/);
  assert.doesNotMatch(list.rowHtml({...row, review_photos: []}), /rv-review-photos/);
  assert.doesNotMatch(html, /wildberries\.ru|data-photo="111"/);
  assert.match(html, /rv-mp ozon/);
  await list.loadPhotos();
  assert(!requests.some(r => r.url.startsWith('/api/wb/images')));
  for (const status of ['moderation', 'rejected', 'published']) {
    const locked = list.rowHtml({...row, status, status_title: status});
    assert.doesNotMatch(locked, /data-send|data-approve|data-regen|data-edit=/);
    assert.match(locked, /disabled aria-label="Выбрать запись"/);
  }
  await list.syncAll();
  assert.equal(polls, 2);
  assert.equal(requests.filter(r => r.url.startsWith('/api/ozon/sync/') && r.options.method === 'POST').length, 1);
  assert.equal(button.textContent, 'Обновить список');
  assert.match(banner.innerHTML, /Отзывы загружены с предупреждениями/);
  assert.match(banner.innerHTML, /Ozon: Карточки &lt;Ozon&gt; недоступны: нет названий и артикулов/);
  assert.doesNotMatch(banner.innerHTML, /role="alert"|Карточки <Ozon>/);
  assert.equal(list.st.syncError, '');
  warnings = []; await list.syncAll();
  assert.doesNotMatch(banner.innerHTML, /Отзывы загружены с предупреждениями/);
  assert(!requests.some(r => r.url.startsWith('/api/sync/')));
  fail = true; await list.syncAll();
  assert.match(banner.innerHTML, /role="alert".*Ozon: доступ к отзывам не подключён/);
  assert.equal(button.disabled, false);
  row.answer = ''; await list.regenerate(row.id);
  const draft = requests.find(r => r.url === '/api/replies/draft');
  assert.equal(JSON.parse(draft.options.body).marketplace, 'ozon');
  row.answer = 'Спасибо за отзыв!'; await list.send(row.id);
  assert(requests.some(r => r.url === '/api/replies/send/' + encodeURIComponent(row.id)));
  list.st.selected.add(row.id); await list.groupAction('confirm', 'Одобрено');
  const bulk = requests.find(r => r.url === '/api/replies/group-action');
  assert.deepEqual(JSON.parse(bulk.options.body).item_ids, [row.id]);
  row.status = 'moderation';
  const sendsBefore = requests.filter(r => r.url.includes('/api/replies/send/')).length;
  await list.send(row.id);
  assert.equal(requests.filter(r => r.url.includes('/api/replies/send/')).length, sendsBefore);
  const groupsBefore = requests.filter(r => r.url === '/api/replies/group-action').length;
  await list.groupAction('confirm', 'Одобрено');
  assert.equal(requests.filter(r => r.url === '/api/replies/group-action').length, groupsBefore);
  const router = fs.readFileSync('app/static/router.js', 'utf8');
  assert.match(router, /'reviews-ozon':\s*\{path: '\/reviews\/ozon'/);
  assert.match(router, /'reviews-ozon': ozonReviewsPage/);
  assert.match(router, /allReviews\.after\(sub\(ozon, 'Отзывы Ozon'\)\)/);
  console.log('PASS: Ozon route, fixed filters, background sync progress/errors/warnings and moderation guards, draft/send/bulk, and no WB image/link calls');
})().catch(error => { console.error(error); process.exitCode = 1; });

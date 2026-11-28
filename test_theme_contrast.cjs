const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('playwright');

// Load the real report styles after the theme, as happens during navigation.
const html = fs.readFileSync('app/static/dashboard.html', 'utf8').replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '');
const fixtures = `
<div class="rnp-kpi"><span data-check>Реклама</span><b data-check>2 762 647 ₽</b><small data-check>ДРР 4,2%</small></div>
<div class="rnp-kpi bad"><span data-check>Прогноз прибыли</span><b data-check>-2 762 647 ₽</b><small data-check>маржа —</small></div>
<div class="db-note" data-check>10 583 заказов без себестоимости <b data-check>Заполните цены</b></div>
<div class="f-run"><b data-check>Собираю отчёт…</b><pre data-check>Загрузка отчётов реализации…</pre></div>
<div class="f-kpi"><small data-check>Прибыль</small><strong data-check>1 000 ₽</strong><strong class="f-neg" data-check>-100 ₽</strong></div>
<div class="nav-group-title" data-check>Личный кабинет</div>
<div class="pf-hero"><div><span data-check>Ноябрь 2026</span><b data-check>Прошло 25 из 30 дней</b><p data-check>Прогноз — по среднему темпу</p></div></div>
${['bad', 'warn', 'good', ''].map((state) => `<article class="pf-card ${state}" style="--c:#e03131;--b:#fdecec"><div class="pf-card-h"><span data-check>Выручка, ₽</span><span class="pf-chip" style="--c:#${state === 'warn' ? 'e8590c' : state === 'good' ? '2f9e44' : 'e03131'};--b:#fdecec" data-check>Статус</span></div><div class="pf-nums"><div><small data-check>План</small><b data-check>50 839 461 ₽</b></div></div><div class="pf-foot muted" data-check>Нужно 11 167 892 ₽ в день</div><button class="pf-edit" data-check>Изменить план</button></article>`).join('')}
<section class="tr-box"><h3 data-check>Отклонения от плана</h3><button class="ad-ins-item bad"><b data-check>Весь бизнес</b><span data-check>Прогноз 192,6% от лимита</span></button></section>
<div class="pn-tip" data-check>Пояснение показателя</div><div class="fb-lost-hero"><b data-check>2 000 ₽</b><p data-check>Потери</p></div>
<table class="f-table"><tbody><tr class="f-profit"><td class="f-sticky" data-check>Прибыль</td><td data-check>2 000 ₽</td></tr><tr class="f-problem"><td data-check>Нет себестоимости</td></tr><tr class="f-total"><td class="f-sticky" data-check>Итого</td><td data-check>12 000 ₽</td></tr><tr class="f-section"><td data-check>Доходы</td></tr><tr class="f-detail"><td data-check>Расшифровка</td></tr></tbody></table>
<table class="rnp-table"><tbody><tr><th class="rnp-sticky" data-check>Заказы</th><td data-check>10 583</td><td class="warn" data-check>Нет данных</td><td class="neg" data-check>-50 ₽</td></tr></tbody></table>`;

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    await page.setContent(html);
    for (const file of ['dashboard', 'rnp', 'transfer', 'fbs', 'ads', 'planfact', 'finance', 'penalties']) {
      await page.addScriptTag({ path: `app/static/${file}.js` });
    }
    await page.evaluate(markup => {
      const section = document.createElement('section');
      section.id = 'contrast-fixtures';
      section.innerHTML = markup;
      document.body.append(section);
    }, fixtures);
    const measurements = () => page.evaluate(() => [...document.querySelectorAll('#contrast-fixtures [data-check]')].map(el => {
      const css = getComputedStyle(el);
      let node = el;
      let bg = css.backgroundColor;
      while (bg === 'rgba(0, 0, 0, 0)' && node.parentElement) { node = node.parentElement; bg = getComputedStyle(node).backgroundColor; }
      return { text: el.textContent, fg: css.color, bg };
    }));
    await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
    const light = await measurements();
    await page.evaluate(() => { document.getElementById('wbops-theme-style').disabled = true; });
    assert.deepEqual(await measurements(), light, 'Light report styling must stay unchanged');
    await page.evaluate(() => { document.getElementById('wbops-theme-style').disabled = false; document.documentElement.dataset.theme = 'dark'; });
    const ratio = ({ fg, bg }) => {
      const luminance = value => value.match(/[\d.]+/g).slice(0, 3).map(Number).map(c => c / 255).map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4).reduce((sum, c, i) => sum + c * [.2126, .7152, .0722][i], 0);
      const a = luminance(fg), b = luminance(bg);
      return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
    };
    const dark = await measurements();
    for (const item of dark) assert(ratio(item) >= 4.5, `${item.text}: contrast ${ratio(item).toFixed(2)} (${item.fg} on ${item.bg})`);
    await page.locator('#contrast-fixtures .nav-group-title').hover();
    const hover = (await measurements()).find(x => x.text === 'Личный кабинет');
    assert(ratio(hover) >= 4.5, 'Menu hover contrast');
    console.log(`PASS: ${dark.length} text samples >= 4.5:1; menu hover; light theme unchanged`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

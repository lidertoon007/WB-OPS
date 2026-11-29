window.WBOPSOzonMerges = {async render(root) {
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const endpoint = '/api/nomenclature/ozon-merges';
  const session = {}; root.ozonSession = session;
  const active = () => root.ozonSession === session;
  const el = q => root.querySelector(q);
  let rows = [], selected = new Set(), busy = false, loading = true, epoch = 0, previews = [], tasks = [];
  async function api(path, value, form = false) {
    const r = await fetch(endpoint + path, value ? {method:'POST', ...(form ? {} : {headers:{'Content-Type':'application/json'}}), body:form ? value : JSON.stringify(value)} : {});
    let data; try { data = await r.json(); } catch (_) { throw new Error(`Сервер вернул некорректный ответ (${r.status}). Повторите запрос.`); }
    if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Ошибка Ozon (${r.status})`);
    return data;
  }
  root.className = 'panel rv-page pr-page wm-page';
  root.innerHTML = `<style>
    #ozonMergesPage .wm-head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:16px}#ozonMergesPage h2{margin:0 0 6px}#ozonMergesPage .wm-head p{margin:0}
    #ozonMergesPage .wm-filters{display:grid;grid-template-columns:minmax(220px,2fr) minmax(180px,1fr);gap:10px;margin-bottom:14px}#ozonMergesPage .wm-filters>*{min-width:0}#ozonMergesPage .rv-search{display:block;grid-column:auto}#ozonMergesPage .wm-filters input,#ozonMergesPage select{width:100%;min-width:0}
    #ozonMergesPage .wm-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:12px 0}#ozonMergesPage .wm-secondary{background:#eef0f4;color:#1f2328}#ozonMergesPage .wm-model{display:flex;align-items:center;gap:10px;flex-wrap:wrap}#ozonMergesPage .wm-model input{border:1px solid #d8dce5;border-radius:8px;padding:10px 12px;min-width:240px;font:inherit}
    #ozonMergesPage .wm-actions a,#ozonMergesPage .wm-excel-import{display:inline-flex;align-items:center;text-decoration:none;cursor:pointer}#ozonMergesPage .wm-excel-import:has(input:disabled){opacity:.55;cursor:wait}
    #ozonMergesPage .table-wrap{overflow:auto;width:100%}#ozonMergesPage .wm-card-table{width:100%;min-width:850px;border-collapse:collapse}#ozonMergesPage th,#ozonMergesPage td{padding:10px;text-align:left;border-bottom:1px solid #e5e7eb;overflow-wrap:anywhere}#ozonMergesPage tr.sel{background:#f5f3ff}
    #ozonMergesPage .wm-preview{padding:14px;border:1px solid #c4b5fd;border-radius:10px;margin:14px 0}#ozonMergesPage .wm-preview p{overflow-wrap:anywhere}#ozonMergesPage .wm-preview-group{padding:12px;background:#f5f3ff;border-radius:8px;margin:10px 0}#ozonMergesPage pre{white-space:pre-wrap;overflow-wrap:anywhere}#ozonMergesPage button:disabled{opacity:.55;cursor:default}
    @media(max-width:600px){#ozonMergesPage .wm-head{flex-direction:column}#ozonMergesPage .wm-filters{grid-template-columns:1fr}#ozonMergesPage .wm-model input{min-width:0;width:100%}}
  </style><div class="wm-head"><div><h2>Склейки Ozon</h2><p class="muted">Объединение вариантов одного бренда, категории и типа по общей модели.</p></div><button type="button" class="rv-dark" data-load>Обновить товары Ozon</button></div>
  <div class="wm-filters"><label class="rv-search"><span class="sr">Поиск товаров</span><input type="search" data-q placeholder="Поиск по артикулу, названию, модели или бренду…"><span aria-hidden="true">⌕</span></label><label class="rv-select"><span class="sr">Кабинет Ozon</span><select data-cab aria-label="Кабинет Ozon"><option value="">Загрузка кабинетов…</option></select></label></div>
  <label class="wm-model">Общая модель<input data-model maxlength="256" placeholder="Введите новую модель объединения"></label>
  <div class="wm-actions"><button type="button" class="rv-dark" data-preview>Предпросмотр выбранных</button><button type="button" class="rv-dark wm-secondary" data-clear>Снять выбор</button></div>
  <div class="wm-actions"><button type="button" class="rv-dark" data-export>Скачать Excel</button><label class="rv-dark wm-excel-import" tabindex="0" role="button">Загрузить Excel<input type="file" data-excel accept=".xlsx" hidden></label><span class="muted" data-file></span><button type="button" class="rv-dark wm-secondary" data-excel-preview>Предпросмотр Excel</button><a href="https://seller.ozon.ru/app/products" target="_blank" rel="noopener" class="rv-dark wm-secondary">Ozon Seller ↗</a></div>
  <p class="muted">Изменяется только подтверждённый атрибут объединения категории (8292 или 9048). Одинаковая модель не подтверждает склейку на витрине: решение принимает Ozon после модерации. В Excel пустая новая модель пропускается, автоматическое разъединение не выполняется.</p>
  <p data-msg role="status" aria-live="polite"></p><p class="muted" data-count></p><section class="wm-preview" data-preview-box hidden></section><section data-tasks></section><div class="table-wrap"><table class="wm-card-table"><thead><tr><th><label class="rv-cb"><input type="checkbox" data-all aria-label="Выбрать найденные товары"></label></th><th>Артикул</th><th>Название</th><th>Бренд</th><th>Категория / тип</th><th>Модель объединения</th></tr></thead><tbody></tbody></table></div>`;
  const cabinet = () => el('[data-cab]').value;
  const message = (s, error = false) => { el('[data-msg]').textContent = s; el('[data-msg]').className = error ? 'rv-error' : ''; };
  const visible = () => { const q = el('[data-q]').value.trim().toLocaleLowerCase('ru').replace(/ё/g,'е'); return rows.filter(r => [r.offer_id,r.title,r.brand,r.model].join(' ').toLocaleLowerCase('ru').replace(/ё/g,'е').includes(q)); };
  function invalidate() { previews = []; el('[data-preview-box]').hidden = true; el('[data-preview-box]').innerHTML = ''; }
  function controls() {
    const blocked = busy || loading || !cabinet();
    root.querySelectorAll('button,input').forEach(e => { e.disabled = blocked; });
    el('[data-q]').disabled = false;
    root.querySelectorAll('[data-apply]').forEach(b => { const g=previews[Number(b.dataset.apply)]; b.disabled=blocked || !g?.preview_id || g.used; });
    el('[data-cab]').disabled = busy || !el('[data-cab]').options.length || !cabinet();
    el('[data-preview]').disabled = blocked || selected.size < 2 || selected.size > 100 || !el('[data-model]').value.trim();
    el('[data-clear]').disabled = blocked || !selected.size;
    el('[data-excel-preview]').disabled = blocked || !el('[data-excel]').files?.length;
    const list = visible(); const all = el('[data-all]'); all.disabled = blocked || !list.length;
    all.checked = !!list.length && list.every(r => selected.has(r.offer_id)); all.indeterminate = list.some(r => selected.has(r.offer_id)) && !all.checked;
  }
  function paint() {
    const list = visible();
    el('tbody').innerHTML = loading ? '<tr><td colspan="6"><div class="rv-empty">Загрузка товаров Ozon…</div></td></tr>' : list.map(r => `<tr class="${selected.has(r.offer_id)?'sel':''}"><td><label class="rv-cb"><input type="checkbox" data-offer="${esc(r.offer_id)}" aria-label="Выбрать ${esc(r.offer_id)}" ${selected.has(r.offer_id)?'checked':''}></label></td><td><b>${esc(r.offer_id)}</b></td><td>${esc(r.title || '—')}</td><td>${esc(r.brand || '—')}</td><td>${esc(r.category_id)} / ${esc(r.type_id)}</td><td>${esc(r.model || 'Не заполнена')}</td></tr>`).join('') || `<tr><td colspan="6"><div class="rv-empty"><b>${rows.length?'Ничего не найдено':'Нет загруженных товаров'}</b><p class="muted">${rows.length?'Измените поисковый запрос.':'Обновите товары или выберите другой кабинет.'}</p></div></td></tr>`;
    el('[data-count]').textContent = `Показано: ${list.length} из ${rows.length} · Выбрано: ${selected.size} (от 2 до 100). Выбор сохраняется при поиске.`;
    el('tbody').querySelectorAll('[data-offer]').forEach(c => c.onchange = () => { if (busy || loading) return; if(c.checked && selected.size >= 100) { c.checked=false; message('Можно выбрать максимум 100 товаров.',true); return; } c.checked ? selected.add(c.dataset.offer) : selected.delete(c.dataset.offer); invalidate(); paint(); });
    controls();
  }
  async function run(fn) {
    if (busy || loading || !cabinet()) return;
    busy = true; controls();
    try { await fn(); } catch(e) { if(active()) message(e.message,true); }
    finally { if(active()) { busy = false; controls(); } }
  }
  async function load() {
    const id = cabinet(), request = ++epoch; rows=[]; selected.clear(); invalidate(); tasks=[]; el('[data-tasks]').innerHTML='';
    el('[data-excel]').value=''; el('[data-file]').textContent=''; loading=!!id; paint();
    if(!id) return;
    message('Загрузка товаров Ozon…');
    try { const d=await api('?cabinet_id='+encodeURIComponent(id)); if(!active() || request!==epoch) return; rows=d.cards || []; message(`Загружено товаров: ${rows.length}`); }
    catch(e) { if(active() && request===epoch) message(e.message,true); }
    finally { if(active() && request===epoch) { loading=false; paint(); } }
  }
  function drawTasks() {
    el('[data-tasks]').innerHTML=tasks.map((t,i)=>`<div class="wm-preview"><b>Задача Ozon: ${esc(t.task_id)}</b><p>${esc(t.message)}</p><button type="button" class="rv-dark" data-status="${i}">Проверить статус</button><pre data-result="${i}"></pre></div>`).join('');
    root.querySelectorAll('[data-status]').forEach(b=>b.onclick=()=>run(async()=>{ const t=tasks[Number(b.dataset.status)]; const s=await api('/status',{cabinet_id:t.cabinet_id,task_id:t.task_id}); if(active()) el(`[data-result="${b.dataset.status}"]`).textContent=JSON.stringify(s,null,2); }));
  }
  function showPreviews(groups) {
    previews=groups.map(g=>({...g, used:false})); const box=el('[data-preview-box]'); box.hidden=false;
    box.innerHTML='<h3>Проверьте изменения перед отправкой</h3><p>Выбранные товары могут выйти из прежних групп. Варианты должны отличаться цветом, размером или другой характеристикой. Дождитесь завершения задачи перед повторной правкой.</p>'+previews.map((g,i)=>`<div class="wm-preview-group"><b>Модель: ${esc(g.model)} · атрибут ${esc(g.model_attribute_id)}</b><p>${(g.cards||[]).map(c=>esc(c.offer_id)+' ('+esc(c.model || 'пусто')+' → '+esc(g.model)+')').join(', ')}</p><p>Другие товары с этой моделью: ${(g.existing_members||[]).map(c=>esc(c.offer_id)).join(', ') || 'нет'}</p><button type="button" class="rv-dark" data-apply="${i}" ${g.preview_id?'':'disabled'}>Подтвердить эту группу в Ozon</button></div>`).join('');
    if(!groups.length) box.innerHTML='<p>В файле нет групп для изменения. Заполните новую модель для нужных товаров.</p>';
    box.querySelectorAll('[data-apply]').forEach(b=>b.onclick=()=>run(async()=>{
      const g=previews[Number(b.dataset.apply)]; if(!g || g.used || !g.preview_id) throw new Error('Подготовьте новый предпросмотр.');
      g.used=true; b.remove(); const result=await api('/apply',{preview_id:g.preview_id,confirmed:true}); if(!active()) return;
      tasks.push(result); drawTasks(); message(`${result.message} Задача: ${result.task_id}`);
    }));
  }
  el('[data-q]').oninput=paint;
  el('[data-model]').oninput=()=>{invalidate();controls();};
  el('[data-cab]').onchange=load;
  el('[data-load]').onclick=load;
  el('[data-clear]').onclick=()=>{selected.clear();invalidate();paint();};
  el('[data-all]').onchange=e=>{const list=visible(); if(e.target.checked && new Set([...selected,...list.map(r=>r.offer_id)]).size>100) { message('Можно выбрать максимум 100 товаров. Уточните поиск.',true); controls(); return; } list.forEach(r=>e.target.checked?selected.add(r.offer_id):selected.delete(r.offer_id));invalidate();paint();};
  el('[data-export]').onclick=()=>{if(!busy && !loading && cabinet()) location.href=endpoint+'/export?cabinet_id='+encodeURIComponent(cabinet());};
  el('[data-excel]').onchange=()=>{invalidate();el('[data-file]').textContent=el('[data-excel]').files?.[0]?.name || '';controls();};
  el('.wm-excel-import').onkeydown=e=>{if((e.key==='Enter'||e.key===' ')&&!el('[data-excel]').disabled){e.preventDefault();el('[data-excel]').click();}};
  el('[data-excel-preview]').onclick=()=>run(async()=>{invalidate();const file=el('[data-excel]').files?.[0];if(!file || !/\.xlsx$/i.test(file.name))throw new Error('Выберите Excel .xlsx'); const body=new FormData();body.append('file',file);message('Подготовка предпросмотра Excel…');const d=await api('/excel-preview?cabinet_id='+encodeURIComponent(cabinet()),body,true);if(active()){showPreviews(d.groups||[]);message('Проверьте состав каждой группы и подтвердите нужные изменения.');}});
  el('[data-preview]').onclick=()=>run(async()=>{invalidate();if(selected.size<2 || selected.size>100 || !el('[data-model]').value.trim()) throw new Error('Выберите от 2 до 100 товаров и укажите общую модель.');message('Подготовка предпросмотра…');const d=await api('/preview',{cabinet_id:cabinet(),offers:[...selected],model:el('[data-model]').value});if(active()){showPreviews([d]);message('Предпросмотр готов. Проверьте состав перед подтверждением.');}});
  paint();message('Загрузка кабинетов Ozon…');
  try {const d=await api('');if(!active())return;el('[data-cab]').innerHTML=(d.cabinets||[]).map(c=>`<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');if(d.cabinets?.length)await load();else {loading=false;paint();message('Нет активных кабинетов Ozon с Client ID и API-ключом',true);}}
  catch(e){if(active()){loading=false;paint();message(e.message,true);}}
}};



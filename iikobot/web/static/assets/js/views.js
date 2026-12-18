// Экраны. Все цифры приходят готовыми из тех же отчётов iiko, что использует бот (/api/data/<инструмент>).
import {
  api, args, copyText, data, deltaHTML, deps, download, errorHTML, esc, fmt, fmtDateShort, fmtDay, fmtRange, fmtTime,
  haptic, icon, load, moneyHTML, openLink, prevRange, range, scopeLabel, shown, skeleton, src, state, today, toast,
} from './core.js';

const C = () => window.Charts;
const $ = (root, sel) => root.querySelector(sel);
const pct = (v) => (v == null ? '<span class="dash">—</span>' : fmt.pct(v));
const n0 = (v) => (v == null ? '<span class="dash">—</span>' : fmt.int(v));
const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

export function head(title, sub = '', right = '') {
  return `<header class="page-head"><div class="title-row"><h1>${esc(title)}</h1>${right}</div>${sub ? `<p class="finding" id="finding">${sub}</p>` : ''}</header>`;
}

function changeCell(v, goodUp = true) {
  if (v == null) return '<span class="dash">—</span>';
  const r = Math.sign(v) * Math.round(Math.abs(v) * 10) / 10;   // −57,5 → −5,8, как в тексте (а не −5,7)
  const cls = r === 0 ? '' : (r > 0) === goodUp ? 'pos' : 'neg';
  return `<span class="${cls}">${r > 0 ? '+' : r < 0 ? '−' : ''}${fmt.dec(Math.abs(r), 1)}%</span>`;
}

// таблица с сортировкой по клику на заголовок
function table(el, cols, rows, { sort, limit = 100, empty = 'Нет данных за этот период' } = {}) {
  let s = sort || null, shown = limit, emptyNow = empty;
  const cc = (c) => `${c.num ? 'n' : ''} ${c.cls || ''} ${c.m === false ? 'm-hide' : ''}`;   // m:false — на телефоне скрыта
  const draw = () => {
    if (!rows.length) { el.innerHTML = `<p class="empty">${esc(emptyNow)}</p>`; return; }
    const sorted = s ? [...rows].sort((a, b) => {
      const x = cols.find((c) => c.key === s.key), va = x.sortVal ? x.sortVal(a) : a[s.key], vb = x.sortVal ? x.sortVal(b) : b[s.key];
      const r = (typeof va === 'number' || typeof vb === 'number') ? (va ?? -Infinity) - (vb ?? -Infinity) : String(va ?? '').localeCompare(String(vb ?? ''), 'ru');
      return s.dir === 'asc' ? r : -r;
    }) : rows;
    const part = sorted.slice(0, shown);
    el.innerHTML = `<div class="table-wrap"><table><thead><tr>${cols.map((c) => `<th class="${cc(c)}" ${s?.key === c.key ? `aria-sort="${s.dir === 'asc' ? 'ascending' : 'descending'}"` : ''}><button data-k="${c.key}">${esc(c.title)}${s?.key === c.key ? (s.dir === 'asc' ? ' ↑' : ' ↓') : ''}</button></th>`).join('')}</tr></thead><tbody>${part.map((r) => `<tr>${cols.map((c) => `<td class="${cc(c)}">${c.html ? c.html(r) : esc(r[c.key] ?? '—')}</td>`).join('')}</tr>`).join('')}</tbody></table></div>${sorted.length > shown ? `<div class="more-rows"><button class="link-btn" data-more>Показать ещё ${Math.min(100, sorted.length - shown)} из ${sorted.length - shown}</button></div>` : ''}`;
    el.querySelectorAll('th button').forEach((b) => b.addEventListener('click', () => {
      const k = b.dataset.k, c = cols.find((x) => x.key === k);
      s = s?.key === k ? { key: k, dir: s.dir === 'asc' ? 'desc' : 'asc' } : { key: k, dir: c.num ? 'desc' : 'asc' };
      haptic('select'); draw();
    }));
    el.querySelector('[data-more]')?.addEventListener('click', () => { shown += 100; draw(); });
  };
  draw();
  // set(rows, «почему пусто»): при поиске — «Ничего не найдено», а не «нет данных за период»
  return { set(r, why) { rows = r; shown = limit; emptyNow = why || empty; draw(); } };
}

// выгрузка одного или нескольких сохранённых результатов iiko в Excel
export async function exportXlsx(title, sections, btn) {
  const was = btn?.innerHTML;
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spin"></span>Готовлю…'; }
  try {
    const r = await api('/api/export/xlsx', { title, sections });
    await download(r.url, r.name);
    toast('Файл готов', 'success');
  } catch (e) { toast(e.message, 'error'); } finally { if (btn) { btn.disabled = false; btn.innerHTML = was; } }
}
function xlsxBtn(id) { return `<button class="icon-btn" id="${id}" title="Скачать в Excel" aria-label="Скачать в Excel">${icon('download', 18)}</button>`; }
function bindXlsx(root, id, title, getRid) {
  root.querySelector('#' + id)?.addEventListener('click', (e) => { const rid = getRid(); if (rid) exportXlsx(title, [{ title, result_id: rid }], null); else toast('Данные ещё загружаются'); e.stopPropagation(); });
}
function staleNote(d) { return d?.__stale ? `<div class="notice">Нет связи с сервером. Показаны данные, загруженные ${new Date(d.__at).toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}.</div>` : ''; }

// ================================================================ СВОДКА
export async function overview(root) {
  const r = range(), pr = prevRange(r), multi = deps().length > 1, single = r.days === 1;
  const t = today(), todayISO = iso(t);
  root.innerHTML = `
    ${head('Сводка', '<span class="skel line" style="display:block;width:60%"></span>')}
    <div id="kpis" class="kpis" aria-live="polite"></div>
    <div class="grid main-side" style="margin-top:var(--gap)">
      <section class="panel"><div class="panel-head"><h2>${single ? 'Выручка по часам' : 'Выручка по дням'}</h2><div class="meta" id="trend-legend"></div></div><div id="trend"></div></section>
      <section class="panel"><div class="panel-head"><h2>Требует внимания</h2></div><ul class="alerts" id="alerts"></ul></section>
    </div>
    <div class="grid three" style="margin-top:var(--gap)">
      <section class="panel"><div class="panel-head"><h2>${single ? 'Оплаты' : 'Ритм зала'}</h2><div class="meta">${single ? 'доля выручки' : 'выручка по часам'}</div></div><div id="rhythm"></div></section>
      <section class="panel"><div class="panel-head"><h2>Группы блюд</h2><div class="meta">доля выручки</div></div><div id="groups"></div></section>
      <section class="panel"><div class="panel-head"><h2>Топ блюд</h2><a class="link-btn" href="#/sales?by=dish">Все</a></div><div id="dishes"></div></section>
    </div>
    <section class="panel" style="margin-top:var(--gap)"><div class="panel-head"><h2>Официанты</h2><a class="link-btn" href="#/waiters">Подробнее</a></div><div id="waiters"></div></section>
    ${multi ? '<section class="panel" style="margin-top:var(--gap)"><div class="panel-head"><h2>По ресторанам</h2></div><div id="by-dep"></div></section>' : ''}`;

  // 1. итоги и сравнение
  const kpis = $(root, '#kpis');
  kpis.innerHTML = Array.from({ length: 5 }, () => `<div class="kpi">${skeleton(2)}</div>`).join('');
  let summary;
  try {
    summary = await data('sales_summary', args({ compare_previous: true }));
  } catch (e) {
    kpis.innerHTML = `<div class="kpi" style="grid-column:1/-1">${errorHTML(e)}</div>`;
    kpis.querySelector('[data-retry]')?.addEventListener('click', () => overview(root));
    $(root, '#finding').textContent = '';
    root.querySelectorAll('section.panel').forEach((n) => { n.hidden = true; });   // без данных — без пустых карточек
    return;
  }
  const s = summary.итого || {};
  let ch = summary['изменение_%'] || {}, prev = summary.предыдущий_период?.итого || {};
  let base = `к ${fmtRange(pr)}`, prevName = fmtRange(pr);
  // «Сегодня» сравниваем не с целым вчерашним днём (иначе днём всегда «−50%»), а со вчера к этому же времени
  if (r.from === r.to && r.to === todayISO) {
    const now = new Date(), h = now.getHours() + now.getMinutes() / 60;
    try {
      const y = await data('sales_breakdown', args({ group_by: 'hour' }, pr));
      const sum = (k) => (y.строки || []).reduce((a, x) => a + (x[k] || 0) * Math.max(0, Math.min(1, h - Number(x.hour))), 0);
      const p = { выручка_со_скидкой: sum('выручка_со_скидкой'), чеков: sum('чеков'), гостей: sum('гостей'), себестоимость: sum('себестоимость') };
      p.средний_чек = p.чеков ? p.выручка_со_скидкой / p.чеков : null;
      p['фудкост_%'] = p.выручка_со_скидкой ? (p.себестоимость / p.выручка_со_скидкой) * 100 : null;
      const pc = (a, b) => (a != null && b ? ((a - b) / b) * 100 : null);
      ch = { выручка_со_скидкой: pc(s.выручка_со_скидкой, p.выручка_со_скидкой), чеков: pc(s.чеков, p.чеков), гостей: pc(s.гостей, p.гостей), средний_чек: pc(s.средний_чек, p.средний_чек) };
      prev = p; base = `к вчера до ${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`; prevName = 'вчера к этому времени';
    } catch { ch = {}; prev = {}; base = ''; }
  }
  kpis.innerHTML = `
    <div class="kpi"><div class="kpi-label">Выручка со скидкой</div><div class="kpi-value">${moneyHTML(s.выручка_со_скидкой)}</div>${deltaHTML(ch.выручка_со_скидкой, true, base)}</div>
    <div class="kpi"><div class="kpi-label">Чеков</div><div class="kpi-value">${n0(s.чеков)}</div>${deltaHTML(ch.чеков, true)}</div>
    <div class="kpi"><div class="kpi-label">Средний чек</div><div class="kpi-value">${moneyHTML(s.средний_чек)}</div>${deltaHTML(ch.средний_чек, true)}</div>
    <div class="kpi"><div class="kpi-label">Гостей</div><div class="kpi-value">${n0(s.гостей)}</div>${deltaHTML(ch.гостей, true)}</div>
    <div class="kpi"><div class="kpi-label">Фудкост</div><div class="kpi-value">${s['фудкост_%'] == null ? '<span class="dash">—</span>' : fmt.dec(s['фудкост_%'], 1) + '<span class="unit">%</span>'}</div>${deltaHTML(s['фудкост_%'] != null && prev['фудкост_%'] != null ? s['фудкост_%'] - prev['фудкост_%'] : null, false, '', ' п.п.')}</div>`;
  const rc = ch.выручка_со_скидкой;
  let finding = `${esc(scopeLabel())}, ${esc(fmtRange(r))}: выручка <b>${fmt.money(s.выручка_со_скидкой)}</b>`;
  if (rc != null && prev.выручка_со_скидкой) finding += Math.round(Math.abs(rc) * 10) === 0 ? `, как ${esc(prevName)}` : ` — на ${fmt.dec(Math.round(Math.abs(rc) * 10) / 10, 1)}% ${rc > 0 ? 'больше' : 'меньше'}, чем ${esc(prevName)}`;
  if (s.средний_чек != null) finding += `; средний чек ${fmt.money(s.средний_чек)}`;
  finding += '.';
  if (r.from <= todayISO && r.to >= todayISO) finding += ' День ещё идёт — сегодняшние цифры неполные.';
  $(root, '#finding').innerHTML = staleNote(summary) + finding;

  // 2. динамика: текущий период против прошлого той же длины
  load($(root, '#trend'), async (el) => {
    const by = single ? 'hour' : 'day';
    const [cur1, prev1] = [await data('sales_breakdown', args({ group_by: by, limit: 300 })),
      await data('sales_breakdown', args({ group_by: by, limit: 300 }, pr))];
    const rows = cur1.строки || [], prows = prev1.строки || [];
    if (!rows.length) { el.innerHTML = '<p class="empty">Продаж за этот период нет.</p>'; return; }
    let labels, a, b;
    if (by === 'day') {
      labels = []; a = []; b = [];
      const map = Object.fromEntries(rows.map((x) => [x.day, x.выручка_со_скидкой]));
      const pmap = Object.fromEntries(prows.map((x) => [x.day, x.выручка_со_скидкой]));
      for (let i = 0; i < r.days; i++) {
        const d = new Date(r.from + 'T00:00'); d.setDate(d.getDate() + i);
        const pd = new Date(pr.from + 'T00:00'); pd.setDate(pd.getDate() + i);
        labels.push(fmtDateShort(iso(d))); a.push(iso(d) > todayISO ? null : (map[iso(d)] ?? 0)); b.push(pmap[iso(pd)] ?? 0);
      }
    } else {
      const hours = [...new Set([...rows, ...prows].map((x) => String(x.hour).padStart(2, '0')))].sort();
      const map = Object.fromEntries(rows.map((x) => [String(x.hour).padStart(2, '0'), x.выручка_со_скидкой]));
      const pmap = Object.fromEntries(prows.map((x) => [String(x.hour).padStart(2, '0'), x.выручка_со_скидкой]));
      labels = hours.map((h) => h); a = hours.map((h) => map[h] ?? 0); b = hours.map((h) => pmap[h] ?? 0);
    }
    el.innerHTML = '';
    const res = C().line(el, {
      labels, height: 230, format: fmt.money, tickFormat: fmt.compact,
      series: [{ name: fmtRange(r), values: a }, { name: fmtRange(pr), values: b, colour: 'var(--chart-muted)', dash: true }],
      xAt: labels.length > 10 ? labels.map((_, i) => i).filter((i) => i % Math.ceil(labels.length / (r.from === r.to ? 6 : 7)) === 0) : null,
    });
    if (res?.legend) $(root, '#trend-legend').replaceChildren(res.legend);
  }, { lines: 0, block: true });

  // 3. требует внимания — только факты из iiko, без оценок модели
  load($(root, '#alerts'), async (el) => {
    const items = [];
    const push = (level, what, sub, href, go = 'Открыть') => items.push(`<li class="${level}"><span class="dot"></span><span class="what">${what}${sub ? `<small>${sub}</small>` : ''}</span>${href ? `<a class="go" href="${href}">${go}</a>` : ''}</li>`);
    const skip = Promise.reject(new Error('нет у этой кассы'));
    skip.catch(() => {});
    const [cash, del, neg, att] = await Promise.allSettled([
      shown('cash') ? data('cash_shifts', args()) : skip, shown('deleted') ? data('deleted_items', args()) : skip,
      shown('stock') ? data('store_balances', { departments: deps(), only_negative: true }) : skip,
      shown('shifts') ? data('employee_attendance', args({}, { from: todayISO, to: todayISO, days: 1 })) : skip,
    ]);
    if (cash.status === 'fulfilled') {
      const c = cash.value, bad = (c.смены || []).filter((x) => Math.abs(x.расхождение || 0) >= 0.01);
      // «не приняты» — только если в сети смены вообще принимают (иначе это их обычная практика, а не сигнал)
      const una = (c.смены || []).some((x) => x.статус === 'ACCEPTED') ? (c.смены || []).filter((x) => x.статус === 'UNACCEPTED') : [];
      const nUnc = c.итого?.смен_без_пересчёта_наличных || 0;
      if (bad.length) {
        const sh = bad.filter((x) => x.расхождение < 0), ov = bad.filter((x) => x.расхождение > 0);
        const parts = [sh.length && `недостача ${fmt.money(sh.reduce((a, x) => a + x.расхождение, 0))}`, ov.length && `излишек +${fmt.money(ov.reduce((a, x) => a + x.расхождение, 0))}`].filter(Boolean);
        push(sh.length ? 'bad' : 'warn', `Расхождения в кассе: ${bad.length} ${plural(bad.length, 'смена', 'смены', 'смен')}`, parts.join(', '), '#/cash');
      }
      if (una.length) push('warn', `Не приняты смены: ${una.length}`, 'закрытые, но не принятые в iiko', '#/cash');
      if (nUnc) push('', `Наличные не пересчитаны: ${nUnc} ${plural(nUnc, 'смена', 'смены', 'смен')}`, 'остаток в кассе не введён — расхождение по ним неизвестно', '#/cash');
      if (!bad.length && !una.length && (c.итого?.смен ?? 0) === 0) push('', 'Кассовых смен за период нет', '', '#/cash');
      else if (!bad.length && !una.length && !nUnc) push('ok', 'Касса без расхождений', `${c.итого?.смен ?? 0} ${plural(c.итого?.смен ?? 0, 'смена', 'смены', 'смен')} за период`, '#/cash');
    } else if (shown('cash')) push('', 'Кассовые смены не загрузились', esc(cash.reason?.message || ''), '#/cash');
    if (del.status === 'fulfilled') {
      const d = del.value;
      if ((d.итого_шт || 0) > 0) push('warn', `Удаления: ${fmt.money(d.итого_сумма)}`, `${fmt.int(d.итого_шт)} поз. после заказа`, '#/deleted');
      else push('ok', 'Удалений после заказа нет', '', '#/deleted');
    }
    if (neg.status === 'fulfilled') {
      const n = neg.value.всего || 0;
      if (n) push('bad', `Минус на складе: ${n} ${plural(n, 'позиция', 'позиции', 'позиций')}`, 'проверьте приходы и списания', '#/stock?neg=1');
      else push('ok', 'Отрицательных остатков нет', '', '#/stock');
    }
    if (s['фудкост_%'] != null && prev['фудкост_%'] != null && s['фудкост_%'] - prev['фудкост_%'] >= 1) push('warn', `Фудкост вырос до ${fmt.pct(s['фудкост_%'])}`, `было ${fmt.pct(prev['фудкост_%'])}`, '#/menu');
    if (att.status === 'fulfilled') {
      const open = (att.value.явки || []).filter(isOpenShift);
      push('', `Сейчас на смене: ${open.length}`, open.slice(0, 4).map((x) => esc(x.сотрудник.split(' ')[0])).join(', ') + (open.length > 4 ? ' и др.' : ''), '#/shifts', 'Кто');
    }
    el.innerHTML = items.join('') || '<li><span class="what">Всё спокойно</span></li>';
  }, { lines: 5 });

  // 4. ритм зала (или оплаты за один день)
  load($(root, '#rhythm'), async (el) => {
    if (single) {
      const d = await data('sales_breakdown', args({ group_by: 'pay_type' }));
      rankList(el, (d.строки || []).map((x) => ({ label: x.pay_type, value: x.выручка_со_скидкой, note: fmt.pct(x['доля_выручки_%'], 0) })));
      return;
    }
    const d = await data('sales_breakdown', args({ group_by: 'hour', limit: 48 }));
    const rows = (d.строки || []).filter((x) => x.выручка_со_скидкой > 0);
    if (!rows.length) { el.innerHTML = '<p class="empty">Продаж нет.</p>'; return; }
    const vals = rows.map((x) => x.выручка_со_скидкой), peak = vals.indexOf(Math.max(...vals));
    el.innerHTML = '';
    C().bars(el, {
      labels: rows.map((x) => String(x.hour).padStart(2, '0')), values: vals, height: 190, format: fmt.money, tickFormat: fmt.compact,
      highlight: peak, annotations: [{ at: peak, label: `пик в ${String(rows[peak].hour).padStart(2, '0')}:00` }],
      xAt: rows.map((_, i) => i).filter((i) => i % 2 === 0),
    });
  }, { lines: 0, block: true });

  load($(root, '#groups'), async (el) => {
    const d = await data('sales_breakdown', args({ group_by: 'dish_group' }));
    rankList(el, (d.строки || []).slice(0, 7).map((x) => ({ label: x.dish_group || '(без группы)', value: x.выручка_со_скидкой, note: fmt.pct(x['доля_выручки_%'], 0) })));
  }, { lines: 6 });

  load($(root, '#dishes'), async (el) => {
    const d = await data('sales_breakdown', args({ group_by: 'dish', limit: 7 }));
    rankList(el, (d.строки || []).slice(0, 7).map((x) => ({ label: x.dish, value: x.выручка_со_скидкой, note: `${fmt.int(x.блюд_шт)} шт` })));
  }, { lines: 6 });

  load($(root, '#waiters'), async (el) => {
    const d = await data('waiter_performance', args());
    const rows = (d.официанты || []).slice(0, 6);
    table(el, [
      { key: 'официант', title: 'Официант', cls: 'name' },
      { key: 'выручка_со_скидкой', title: 'Выручка', num: true, html: (x) => moneyHTML(x.выручка_со_скидкой) },
      { key: 'чеков', title: 'Чеков', num: true, html: (x) => n0(x.чеков) },
      { key: 'средний_чек', title: 'Ср. чек', num: true, html: (x) => fmt.money(x.средний_чек) },
      { key: 'допродажи_доля_выручки_%', title: 'Допродажи', num: true, html: (x) => pct(x['допродажи_доля_выручки_%']) },
    ], rows, { empty: 'Нет продаж с официантами за период' });
  }, { lines: 5 });

  if (multi) {
    const el = $(root, '#by-dep');
    table(el, [
      { key: 'подразделение', title: 'Ресторан', cls: 'name' },
      { key: 'выручка_со_скидкой', title: 'Выручка', num: true, html: (x) => moneyHTML(x.выручка_со_скидкой) },
      { key: 'чеков', title: 'Чеков', num: true, html: (x) => n0(x.чеков) },
      { key: 'средний_чек', title: 'Ср. чек', num: true, html: (x) => fmt.money(x.средний_чек) },
      { key: 'гостей', title: 'Гостей', num: true, m: false, html: (x) => n0(x.гостей) },
      { key: 'фудкост_%', title: 'Фудкост', num: true, html: (x) => pct(x['фудкост_%']) },
    ], summary.по_подразделениям || [], { sort: { key: 'выручка_со_скидкой', dir: 'desc' } });
  }
}

function plural(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  return m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? few : many;
}

function rankList(el, rows) {
  if (!rows.length) { el.innerHTML = '<p class="empty">Нет данных за этот период.</p>'; return; }
  const max = Math.max(...rows.map((r) => r.value || 0)) || 1;
  el.innerHTML = `<ol class="rank">${rows.map((r) => `<li><span class="bar"><i style="width:${Math.max(2, (r.value / max) * 100)}%"></i><span>${esc(r.label)}</span></span><b>${fmt.money(r.value)}${r.note ? `<em>${esc(r.note)}</em>` : ''}</b></li>`).join('')}</ol>`;
}

// ================================================================ АНАЛИТИКА
const ANALYTICS_TABS = [['sales', 'Продажи', 'chart'], ['menu', 'Меню', 'menu'], ['waiters', 'Официанты', 'users'], ['shifts', 'Явки', 'clock'], ['deleted', 'Удаления', 'trash']];
function tabs(active) {
  return `<nav class="tabs pills" aria-label="Разделы аналитики">${ANALYTICS_TABS.filter(([k]) => shown(k)).map(([k, t, i]) => `<a href="#/${k}" ${k === active ? 'aria-current="page"' : ''}>${icon(i, 16)}${t}</a>`).join('')}</nav>`;
}

// незакрытая явка: в iiko нет даты конца (у нас — текст «на смене…» вместо даты)
const isOpenShift = (x) => !x.конец || !/^\d{4}-\d\d-\d\d/.test(String(x.конец));
const WD_SHORT = { Понедельник: 'Пн', Вторник: 'Вт', Среда: 'Ср', Четверг: 'Чт', Пятница: 'Пт', Суббота: 'Сб', Воскресенье: 'Вс' };
// расхождение кассы: недостача — красным, излишек — цветом предупреждения
const diffCell = (v) => (v == null ? '<span class="dash">не пересчит.</span>' : Math.abs(v || 0) < 0.01 ? '<span class="dash">0</span>' : `<span class="${v < 0 ? 'neg' : 'warn-text'}">${v > 0 ? '+' : ''}${fmt.money(v)}</span>`);
const DIMS = [['dish', 'Блюда'], ['dish_group', 'Группы'], ['dish_category', 'Категории'], ['waiter', 'Официанты'], ['day', 'По дням'],
  ['hour', 'По часам'], ['weekday', 'Дни недели'], ['pay_type', 'Оплаты'], ['order_type', 'Тип заказа'], ['discount_type', 'Скидки'], ['department', 'Рестораны']];

export async function sales(root, q) {
  const by = DIMS.some(([k]) => k === q.get('by')) ? q.get('by') : 'dish';
  const r = range(), pr = prevRange(r);
  root.innerHTML = `${head('Аналитика')}${tabs('sales')}
    <div class="seg" role="group" aria-label="Разрез" style="margin-bottom:12px">${DIMS.map(([k, t]) => `<button data-by="${k}" aria-pressed="${k === by}">${t}</button>`).join('')}</div>
    <section class="panel"><div class="panel-head"><h2>${esc(DIMS.find(([k]) => k === by)[1])}</h2><div class="actions"><span class="meta" id="tot"></span>${xlsxBtn('x-sales')}</div></div>
      <div id="chart"></div>
      <div class="toolbar no-print" ${['hour', 'day', 'weekday', 'pay_type', 'order_type', 'department'].includes(by) ? 'hidden' : ''}><label class="search">${icon('search', 18)}<input type="search" placeholder="Найти" id="q" aria-label="Найти в таблице"></label></div>
      <div id="tbl"></div></section>`;
  root.querySelectorAll('[data-by]').forEach((b) => b.addEventListener('click', () => { haptic('select'); location.hash = '#/sales?by=' + b.dataset.by; }));
  let rid = null;
  bindXlsx(root, 'x-sales', `Продажи — ${DIMS.find(([k]) => k === by)[1]}`, () => rid);
  const compare = by !== 'day';
  await load($(root, '#tbl'), async (el) => {
    const d = await data('sales_breakdown', args({ group_by: by, compare_previous: compare, limit: 300 }));
    rid = d.result_id;
    const rows = d.строки || [];
    const t = d.итого_по_всем_строкам || {};
    $(root, '#tot').innerHTML = `${fmt.money(t.выручка_со_скидкой)}`;
    const labelKey = by;
    const label = (x) => {
      const v = x[labelKey];
      if (by === 'day') return fmtDay(v);
      if (by === 'hour') return `${String(v).padStart(2, '0')}:00`;
      if (by === 'weekday') return String(v).replace(/^\d+\.\s*/, '');
      return v || '(не указано)';
    };
    // график для времени
    const chart = $(root, '#chart');
    if (['hour', 'day', 'weekday'].includes(by) && rows.length) {
      const sorted = [...rows].filter((x) => x.выручка_со_скидкой > 0 || by === 'day');
      chart.style.marginBottom = '14px';
      if (by === 'day') C().line(chart, { labels: sorted.map((x) => fmtDateShort(x.day)), series: [{ name: 'Выручка', values: sorted.map((x) => x.выручка_со_скидкой) }], height: 220, format: fmt.money, tickFormat: fmt.compact });
      else C().bars(chart, { labels: sorted.map((x) => by === 'hour' ? String(x.hour).padStart(2, '0') : WD_SHORT[String(x.weekday).replace(/^\d+\.\s*/, '')] || String(x.weekday).slice(0, 2)), values: sorted.map((x) => x.выручка_со_скидкой), height: 200, format: fmt.money, tickFormat: fmt.compact });
    }
    const maxRev = Math.max(...rows.map((x) => x.выручка_со_скидкой || 0)) || 1;
    const cols = [
      { key: labelKey, title: { day: 'День', hour: 'Час', weekday: 'День недели' }[by] || DIMS.find(([k]) => k === by)[1], cls: 'name', html: (x) => esc(label(x)), sortVal: (x) => (by === 'hour' ? +x.hour : x[labelKey]) },
      { key: 'выручка_со_скидкой', title: 'Выручка', num: true, html: (x) => `${moneyHTML(x.выручка_со_скидкой)}<span class="cell-bar" style="width:${Math.max(1, (x.выручка_со_скидкой / maxRev) * 100)}%;margin-left:auto"></span>` },
      { key: 'доля_выручки_%', title: 'Доля', num: true, html: (x) => pct(x['доля_выручки_%']) },
      { key: 'блюд_шт', title: 'Блюд', num: true, m: false, html: (x) => n0(x.блюд_шт) },
      { key: 'чеков', title: 'Чеков', num: true, m: false, html: (x) => n0(x.чеков) },
    ];
    if (compare) cols.push({ key: 'изменение_выручки_%', title: 'К прошлому', num: true, html: (x) => changeCell(x['изменение_выручки_%']) });
    const tbl = table(el, cols, rows, { sort: ['hour', 'day', 'weekday'].includes(by) ? null : { key: 'выручка_со_скидкой', dir: 'desc' } });
    const qi = $(root, '#q');
    qi?.addEventListener('input', () => { const s = qi.value.trim().toLowerCase(); tbl.set(s ? rows.filter((x) => String(label(x)).toLowerCase().includes(s)) : rows, s && `Ничего не найдено по «${qi.value.trim()}»`); });
    if (d.примечание_чеки) el.insertAdjacentHTML('beforeend', `<p class="more-rows">${esc(d.примечание_чеки)}</p>`);
  }, { lines: 8 });
}

export async function menu(root) {
  root.innerHTML = `${head('Аналитика')}${tabs('menu')}
    <p class="finding" id="abc-lead" style="margin-bottom:12px"></p>
    <section class="panel"><div class="panel-head"><h2>ABC-анализ меню</h2><div class="actions"><div class="seg" role="group" aria-label="Класс по выручке" id="cls">${['Все', 'A', 'B', 'C'].map((c, i) => `<button data-c="${c}" aria-pressed="${i === 0}">${c}</button>`).join('')}</div>${xlsxBtn('x-abc')}</div></div>
    <div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-abc', 'ABC-анализ меню', () => rid);
  await load($(root, '#tbl'), async (el) => {
    const d = await data('menu_abc', args({ limit: 500 }));
    rid = d.result_id;
    const rows = d.блюда || [];
    const a = rows.filter((x) => x.ABC_выручка === 'A');
    const share = a.reduce((s, x) => s + (x['доля_выручка_%'] || 0), 0);
    $(root, '#abc-lead').innerHTML = rows.length ? `${a.length} из ${rows.length} блюд дают <b>${fmt.pct(share, 0)}</b> выручки.` + (d.худшие_CC?.length ? ` Слабее всего продаются: ${d.худшие_CC.slice(0, 5).map(esc).join(', ')}.` : '') : '';
    const tag = (v) => `<span class="tag ${v === 'A' ? 'a' : v === 'C' ? 'c' : ''}">${esc(v)}</span>`;
    const tbl = table(el, [
      { key: 'блюдо', title: 'Блюдо', cls: 'name', html: (x) => `${esc(x.блюдо)}<span class="sub">${esc(x.группа || '')}</span>` },
      { key: 'класс', title: 'Класс', cls: 'tags', sortVal: (x) => `${x.ABC_выручка}${x.ABC_количество}${x.ABC_прибыль ?? ''}`, html: (x) => `${tag(x.ABC_выручка)} ${tag(x.ABC_количество)} ${tag(x.ABC_прибыль ?? '—')}` },
      { key: 'выручка', title: 'Выручка', num: true, html: (x) => moneyHTML(x.выручка) },
      { key: 'продано_шт', title: 'Продано', num: true, m: false, html: (x) => n0(x.продано_шт) },
      { key: 'фудкост_%', title: 'Фудкост', num: true, html: (x) => `<span class="${(x['фудкост_%'] || 0) > 40 ? 'neg' : ''}">${pct(x['фудкост_%'])}</span>` },
      { key: 'валовая_прибыль', title: 'Прибыль', num: true, html: (x) => moneyHTML(x.валовая_прибыль) },
    ], rows, { sort: { key: 'выручка', dir: 'desc' } });
    el.insertAdjacentHTML('beforeend', `<p class="more-rows">Три буквы класса — по выручке, по количеству и по прибыли. A — блюда, которые дают первые 80% показателя, B — следующие 15%, C — последние 5%.</p>`);
    root.querySelectorAll('#cls button').forEach((b) => b.addEventListener('click', () => {
      root.querySelectorAll('#cls button').forEach((x) => x.setAttribute('aria-pressed', x === b));
      haptic('select');
      tbl.set(b.dataset.c === 'Все' ? rows : rows.filter((x) => x.ABC_выручка === b.dataset.c));
    }));
  }, { lines: 8 });
}

export async function waiters(root) {
  root.innerHTML = `${head('Аналитика')}${tabs('waiters')}
    <p class="finding" id="lead" style="margin-bottom:12px"></p>
    <section class="panel"><div class="panel-head"><h2>Официанты</h2><div class="actions"><span class="meta" id="ug"></span>${xlsxBtn('x-w')}</div></div><div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-w', 'Официанты и допродажи', () => rid);
  await load($(root, '#tbl'), async (el) => {
    const d = await data('waiter_performance', args());
    rid = d.result_id;
    const rows = d.официанты || [];
    $(root, '#ug').textContent = d.группы_допродаж?.length ? `допродажи: ${d.группы_допродаж.join(', ').toLowerCase()}` : '';
    const hasUpsell = d.группы_допродаж?.length && rows.some((r) => r['допродажи_доля_выручки_%'] != null);
    if (rows.length && !hasUpsell) {
      // допродажи не настроены (у каждого ресторана свои группы) — говорим о выручке и подсказываем, где включить
      const top = [...rows].sort((a, b) => (b.выручка_со_скидкой || 0) - (a.выручка_со_скидкой || 0))[0];
      $(root, '#lead').innerHTML = `Больше всех продал <b>${esc(top.официант)}</b>: ${fmt.money(top.выручка_со_скидкой)}. ${state.me.saas?.director ? '<a href="#/company">Отметьте группы допродаж</a>, чтобы видеть, кто лучше допродаёт.' : 'Чтобы видеть допродажи, директор отмечает их группы в настройках.'}`;
    } else if (rows.length) {
      const best = [...rows].sort((a, b) => (b['допродажи_доля_выручки_%'] || 0) - (a['допродажи_доля_выручки_%'] || 0));
      $(root, '#lead').innerHTML = `Лучше всех допродаёт <b>${esc(best[0].официант)}</b> — ${fmt.pct(best[0]['допродажи_доля_выручки_%'])} выручки; меньше всех — ${esc(best.at(-1).официант)}, ${fmt.pct(best.at(-1)['допродажи_доля_выручки_%'])}.`;
    }
    table(el, [
      { key: 'официант', title: 'Официант', cls: 'name' },
      { key: 'выручка_со_скидкой', title: 'Выручка', num: true, html: (x) => moneyHTML(x.выручка_со_скидкой) },
      { key: 'чеков', title: 'Чеков', num: true, html: (x) => n0(x.чеков) },
      { key: 'гостей', title: 'Гостей', num: true, html: (x) => n0(x.гостей) },
      { key: 'средний_чек', title: 'Ср. чек', num: true, html: (x) => fmt.money(x.средний_чек) },
      { key: 'блюд_на_чек', title: 'Блюд на чек', num: true, m: false, html: (x) => fmt.dec(x.блюд_на_чек, 1) },
      { key: 'допродажи_доля_выручки_%', title: 'Допродажи', num: true, html: (x) => pct(x['допродажи_доля_выручки_%']) },
      { key: 'допродажи_выручка', title: 'Допродажи, ₸', num: true, m: false, html: (x) => fmt.money(x.допродажи_выручка) },
      { key: 'допродажи_шт_на_чек', title: 'Доп. на чек', num: true, m: false, html: (x) => fmt.dec(x.допродажи_шт_на_чек, 2) },
      { key: 'скидки', title: 'Скидки', num: true, m: false, html: (x) => fmt.money(x.скидки) },
    ], rows, { sort: { key: 'выручка_со_скидкой', dir: 'desc' } });
  }, { lines: 6 });
}

export async function shifts(root) {
  const r = range(), todayISO = iso(today());
  root.innerHTML = `${head('Аналитика')}${tabs('shifts')}
    ${r.to >= todayISO ? '<section class="panel" style="margin-bottom:var(--gap)"><div class="panel-head"><h2>Сейчас на смене</h2></div><div id="now"></div></section>' : ''}
    <section class="panel"><div class="panel-head"><h2>Явки за ${esc(fmtRange(r))}</h2><div class="actions"><span class="meta" id="tot"></span>${xlsxBtn('x-att')}</div></div><div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-att', 'Явки и часы', () => rid);
  await load($(root, '#tbl'), async (el) => {
    const d = await data('employee_attendance', args());
    rid = d.result_id;
    const t = d.итого || {};
    $(root, '#tot').textContent = `${fmt.int(t.смен)} ${plural(t.смен || 0, 'смена', 'смены', 'смен')}, ${fmt.hours(t.часов)}`;
    const now = $(root, '#now');
    if (now) {
      const open = (d.явки || []).filter(isOpenShift);
      now.innerHTML = open.length ? `<ol class="rank">${open.map((x) => `<li><span class="bar"><span>${esc(x.сотрудник)} <small>${esc(x.должность || '')}</small></span></span><b>с ${esc(fmtTime(x.начало))}</b></li>`).join('')}</ol>` : '<p class="empty">Открытых смен нет.</p>';
    }
    table(el, [
      { key: 'сотрудник', title: 'Сотрудник', cls: 'name', html: (x) => `${esc(x.сотрудник)}<span class="sub">${esc(x.должность || '')}</span>` },
      { key: 'смен', title: 'Смен', num: true, html: (x) => n0(x.смен) },
      { key: 'часов', title: 'Часов', num: true, html: (x) => fmt.dec(x.часов, 1) },
      { key: 'открытых_смен', title: 'Открыто', num: true, m: false, html: (x) => (x.открытых_смен ? `<span class="tag warn">${x.открытых_смен}</span>` : '0') },
      { key: 'начислено', title: 'Начислено', num: true, html: (x) => moneyHTML(x.начислено) },
    ], d.по_сотрудникам || [], { sort: { key: 'часов', dir: 'desc' } });
    if (d.примечание) el.insertAdjacentHTML('beforeend', `<p class="more-rows">${esc(d.примечание)}</p>`);
  }, { lines: 6 });
}

export async function deleted(root) {
  root.innerHTML = `${head('Аналитика')}${tabs('deleted')}
    <section class="panel"><div class="panel-head"><h2>Удаления после заказа</h2><div class="actions"><span class="meta" id="tot"></span>${xlsxBtn('x-del')}</div></div><div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-del', 'Удаления', () => rid);
  await load($(root, '#tbl'), async (el) => {
    const d = await data('deleted_items', args());
    rid = d.result_id;
    $(root, '#tot').textContent = `${fmt.money(d.итого_сумма)}, ${fmt.int(d.итого_шт)} шт`;
    const type = (v) => (v === 'DELETED_WITH_WRITEOFF' ? '<span class="tag">со списанием</span>' : v === 'DELETED_WITHOUT_WRITEOFF' ? '<span class="tag warn">без списания</span>' : esc(v));
    const rows = d.строки || [];
    const first = rows[0] || {};
    const who = Object.keys(first).find((k) => !['тип_удаления', 'сумма', 'шт'].includes(k)) || 'waiter';
    table(el, [
      { key: who, title: who === 'waiter' ? 'Официант' : who, cls: 'name' },
      { key: 'тип_удаления', title: 'Тип', html: (x) => type(x.тип_удаления) },
      { key: 'сумма', title: 'Сумма', num: true, html: (x) => moneyHTML(x.сумма) },
      { key: 'шт', title: 'Шт', num: true, html: (x) => n0(x.шт) },
    ], rows, { sort: { key: 'сумма', dir: 'desc' }, empty: 'Удалений за период нет' });
  }, { lines: 5 });
}

// ================================================================ КАССА, СКЛАД, СОТРУДНИКИ
export async function cash(root) {
  root.innerHTML = `${head('Касса', 'Кассовые смены из iiko: выручка, наличные, изъятия и расхождения.')}
    <div id="k" class="kpis"></div>
    <section class="panel" style="margin-top:var(--gap)"><div class="panel-head"><h2>Смены</h2>${xlsxBtn('x-cash')}</div><div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-cash', 'Кассовые смены', () => rid);
  $(root, '#k').innerHTML = Array.from({ length: 5 }, () => `<div class="kpi">${skeleton(2)}</div>`).join('');
  await load($(root, '#tbl'), async (el) => {
    const d = await data('cash_shifts', args());
    rid = d.result_id;
    const t = d.итого || {};
    // недостача и излишек — раздельно: в общей сумме −2 866 и +2 750 выглядели бы как «−116»
    const ds = (d.смены || []).map((x) => x.расхождение || 0);
    const short = ds.filter((v) => v <= -0.01).reduce((a, v) => a + v, 0), over = ds.filter((v) => v >= 0.01).reduce((a, v) => a + v, 0);
    const nShort = ds.filter((v) => v <= -0.01).length, nOver = ds.filter((v) => v >= 0.01).length;
    $(root, '#k').innerHTML = `
      <div class="kpi"><div class="kpi-label">Сумма заказов по кассе</div><div class="kpi-value">${moneyHTML(t.заказы_со_скидкой)}</div><div class="delta">${fmt.int(t.смен)} ${plural(t.смен || 0, 'смена', 'смены', 'смен')}</div></div>
      <div class="kpi"><div class="kpi-label">Наличные</div><div class="kpi-value">${moneyHTML(t.наличные)}</div></div>
      <div class="kpi"><div class="kpi-label">Безнал (карты, QR)</div><div class="kpi-value">${moneyHTML(t.карты)}</div></div>
      <div class="kpi"><div class="kpi-label">Изъятия</div><div class="kpi-value">${moneyHTML(t.изъятия)}</div></div>
      <div class="kpi"><div class="kpi-label">Недостача</div><div class="kpi-value ${short ? 'neg' : ''}">${moneyHTML(short)}</div><div class="delta">${nShort ? `${nShort} ${plural(nShort, 'смена', 'смены', 'смен')}` : 'нет'}</div></div>
      <div class="kpi"><div class="kpi-label">Излишек</div><div class="kpi-value">${moneyHTML(over)}</div><div class="delta">${nOver ? `${nOver} ${plural(nOver, 'смена', 'смены', 'смен')}` : 'нет'}</div></div>
      ${t.смен_без_пересчёта_наличных ? `<p class="kpi-note"><b>В ${t.смен_без_пересчёта_наличных} ${plural(t.смен_без_пересчёта_наличных, 'смене', 'сменах', 'сменах').replace(/^\d+ /, '')} наличные при закрытии не пересчитаны</b> (остаток в iiko — 0): расхождение по ним неизвестно и в недостачу не входит.</p>` : ''}<p class="kpi-note">Расхождение = наличные, пересчитанные при закрытии смены, минус ожидаемые по iiko. Недостача и излишек считаются отдельно: в сумме они гасили бы друг друга. Сумма по кассе может немного отличаться от выручки в «Продажах»: касса считает по сменам и способам оплаты, а не по проданным блюдам.</p>`;
    const st = { OPEN: '<span class="tag a">открыта</span>', UNACCEPTED: '<span class="tag warn">не принята</span>', ACCEPTED: '<span class="tag">принята</span>', CLOSED: '<span class="tag">закрыта</span>' };
    table(el, [
      { key: 'открыта', title: 'Смена', cls: 'name', html: (x) => `${esc(fmtDay(x.открыта))}<span class="sub">№${esc(x['смена_№'])} · касса ${esc(x['касса_№'])}${x.кассир ? ' · ' + esc(x.кассир) : ''}</span>` },
      { key: 'заказы_со_скидкой', title: 'Заказы', num: true, m: false, html: (x) => moneyHTML(x.заказы_со_скидкой) },
      { key: 'статус', title: 'Статус', m: false, html: (x) => st[x.статус] || esc(x.статус) },
      { key: 'расхождение', title: 'Расхождение', num: true, html: (x) => diffCell(x.расхождение) },
      { key: 'наличные', title: 'Наличные', num: true, m: false, html: (x) => moneyHTML(x.наличные) },
      { key: 'карты', title: 'Безнал', num: true, m: false, html: (x) => moneyHTML(x.карты) },
    ], d.смены || [], { sort: { key: 'открыта', dir: 'desc' }, empty: 'Смен за период нет' });
  }, { lines: 6 });
}

export async function stock(root, q) {
  const onlyNeg = q.get('neg') === '1';
  root.innerHTML = `${head('Склад', 'Остатки на складах ваших ресторанов на этот момент.')}
    <section class="panel"><div class="toolbar"><label class="search">${icon('search', 18)}<input type="search" id="q" placeholder="Товар" aria-label="Найти товар"></label>
      <label class="check"><input type="checkbox" id="neg" ${onlyNeg ? 'checked' : ''}> Только минус</label>${xlsxBtn('x-st')}</div>
      <div class="meta" id="tot" style="margin-bottom:8px;font-size:13px;color:var(--muted)"></div><div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-st', 'Остатки на складах', () => rid);
  await load($(root, '#tbl'), async (el) => {
    const d = await data('store_balances', { departments: deps(), limit: 500 });
    rid = d.result_id;
    const all = d.остатки || [];
    const tbl = table(el, [
      { key: 'товар', title: 'Товар', cls: 'name', html: (x) => `${esc(x.товар)}<span class="sub">${esc(x.склад)}</span>` },
      { key: 'остаток', title: 'Остаток', num: true, html: (x) => `<span class="${x.остаток < 0 ? 'neg' : ''}">${fmt.dec(x.остаток, 2)}</span>${x.ед ? ` <span class="dash">${esc(x.ед)}</span>` : ''}` },
      { key: 'сумма', title: 'Сумма', num: true, html: (x) => `<span class="${x.сумма < 0 ? 'neg' : ''}">${fmt.money(x.сумма)}</span>` },
    ], [], { sort: { key: 'остаток', dir: 'asc' }, empty: 'Ничего не найдено' });
    const apply = () => {
      const s = $(root, '#q').value.trim().toLowerCase(), neg = $(root, '#neg').checked;
      const rows = all.filter((x) => (!neg || x.остаток < 0) && (!s || String(x.товар).toLowerCase().includes(s)));
      $(root, '#tot').textContent = `${rows.length} ${plural(rows.length, 'позиция', 'позиции', 'позиций')} на ${fmt.money(rows.reduce((a, x) => a + (x.сумма || 0), 0))}${(() => { const m = new Date(String(d.на_момент).replace(' ', 'T')); return isNaN(m) ? '' : ', на ' + m.toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }); })()}`;
      tbl.set(rows);
    };
    $(root, '#q').addEventListener('input', apply); $(root, '#neg').addEventListener('change', apply); apply();
  }, { lines: 8 });
}

export async function staff(root) {
  root.innerHTML = `${head('Сотрудники', `Список из ${src()} по вашим ресторанам. PIN-коды и пароли не показываются.`)}
    <section class="panel"><div class="toolbar"><label class="search">${icon('search', 18)}<input type="search" id="q" placeholder="Имя или должность" aria-label="Найти сотрудника"></label>${xlsxBtn('x-emp')}</div><div id="tbl"></div></section>`;
  let rid = null;
  bindXlsx(root, 'x-emp', 'Сотрудники', () => rid);
  await load($(root, '#tbl'), async (el) => {
    const d = await data('list_employees', { departments: deps() });
    rid = d.result_id;
    const all = d.сотрудники || [];
    const tbl = table(el, [
      { key: 'name', title: 'Сотрудник', cls: 'name' },
      { key: 'должность', title: 'Должность' },
      { key: 'подразделения', title: 'Ресторан', html: (x) => esc([].concat(x.подразделения || []).join(', ')) },
    ], all, { sort: { key: 'name', dir: 'asc' } });
    $(root, '#q').addEventListener('input', (e) => { const s = e.target.value.trim().toLowerCase(); tbl.set(all.filter((x) => `${x.name} ${x.должность}`.toLowerCase().includes(s)), s && `Ничего не найдено по «${e.target.value.trim()}»`); });
  }, { lines: 8 });
}

// ================================================================ ОТЧЁТЫ
const SECTIONS = {
  summary: ['Итоги по ресторанам', 'sales_summary', () => args({ compare_previous: true })],
  days: ['Выручка по дням', 'sales_breakdown', () => args({ group_by: 'day', limit: 300 })],
  groups: ['Группы блюд', 'sales_breakdown', () => args({ group_by: 'dish_group', compare_previous: true, limit: 300 })],
  dishes: ['Продажи по блюдам', 'sales_breakdown', () => args({ group_by: 'dish', compare_previous: true, limit: 300 })],
  hours: ['Выручка по часам', 'sales_breakdown', () => args({ group_by: 'hour', limit: 48 })],
  waiters: ['Официанты и допродажи', 'waiter_performance', () => args()],
  abc: ['ABC-анализ меню', 'menu_abc', () => args({ limit: 500 })],
  attendance: ['Явки и часы', 'employee_attendance', () => args()],
  cash: ['Кассовые смены', 'cash_shifts', () => args()],
  deleted: ['Удаления', 'deleted_items', () => args()],
  stock: ['Остатки на складах', 'store_balances', () => ({ departments: deps(), limit: 500 })],
  paytypes: ['Типы оплат', 'sales_breakdown', () => args({ group_by: 'pay_type' })],
};
const TEMPLATES = [
  ['chain', 'Отчёт руководителю сети', 'Итоги по ресторанам, динамика, блюда, официанты, касса, удаления', ['summary', 'days', 'groups', 'dishes', 'waiters', 'cash', 'deleted']],
  ['sales', 'Продажи', 'Итоги, дни, часы, группы, блюда и оплаты', ['summary', 'days', 'hours', 'groups', 'dishes', 'paytypes']],
  ['menu', 'Меню', 'ABC-анализ, фудкост и прибыль по блюдам', ['abc', 'groups']],
  ['team', 'Команда', 'Официанты, допродажи, явки и начисления', ['waiters', 'attendance', 'deleted']],
  ['money', 'Касса и склад', 'Смены, расхождения, остатки', ['cash', 'stock']],
  ['custom', 'Свой набор', 'Выберите разделы сами', []],
];

export async function reports(root, q) {
  const me = state.me, r = range();
  const tab = q?.get('tab') || 'ready';
  const tabsHTML = `<nav class="tabs" aria-label="Отчёты">${[['ready', 'Готовые', ''], ['builder', 'Конструктор', '?tab=builder'], ['mailing', 'Рассылка', '?tab=mailing']].map(([k, t, h]) => `<a href="#/reports${h}" ${k === tab ? 'aria-current="page"' : ''}>${t}</a>`).join('')}</nav>`;
  if (tab === 'builder' || tab === 'mailing') {
    const sub = tab === 'builder' ? 'Строки, показатели и фильтры — как сводные отчёты в iiko. Собирается кодом, без ИИ: быстро и бесплатно.' : 'Отчёты сами приходят в Telegram по расписанию.';
    root.innerHTML = `${head('Отчёты', esc(sub))}${tabsHTML}<div id="sub">${skeleton(4, true)}</div>`;
    const R = await import('./reports.js');
    try { await R[tab]($(root, '#sub'), q); } catch (e) { $(root, '#sub').innerHTML = errorHTML(e); }
    return;
  }
  let tpl = sessionStorage.getItem('iikobot.tpl') || 'chain';
  root.innerHTML = `${head('Отчёты', `${esc(scopeLabel())}, ${esc(fmtRange(r))} — данные берутся из ${src()} в момент формирования`)}${tabsHTML}
    <div class="grid two no-print">
      <section><h2 class="section-title" style="margin-top:0">Что собрать</h2><div class="choice" id="tpls">${TEMPLATES.map(([k, t, s]) => `<label><input type="radio" name="tpl" value="${k}" ${k === tpl ? 'checked' : ''}><span><b>${esc(t)}</b><small>${esc(s)}</small></span></label>`).join('')}</div></section>
      <section><details id="secs-box" class="secs-box"><summary class="section-title" style="margin-top:0;cursor:pointer">Разделы: <span id="secs-n"></span></summary><div class="choice" id="secs"></div></details></section>
    </div>
    <div class="actions no-print" style="margin-top:var(--gap)"><button class="btn primary" id="build">${icon('doc', 18)}Сформировать</button></div>
    <div id="out" style="margin-top:var(--gap)"></div>`;
  const secsEl = $(root, '#secs');
  const drawSecs = () => {
    const chosen = TEMPLATES.find(([k]) => k === tpl)[3];
    secsEl.innerHTML = Object.entries(SECTIONS).map(([k, [t]]) => `<label><input type="checkbox" value="${k}" ${chosen.includes(k) ? 'checked' : ''}><span><b>${esc(t)}</b></span></label>`).join('');
    const count = () => { const n = secsEl.querySelectorAll('input:checked').length; $(root, '#secs-n').textContent = n ? `${n} из ${Object.keys(SECTIONS).length}, изменить` : 'выберите'; };
    secsEl.querySelectorAll('input').forEach((i) => i.addEventListener('change', count)); count();
    if (tpl === 'custom' || matchMedia('(min-width: 720px)').matches) $(root, '#secs-box').open = true;
  };
  drawSecs();
  root.querySelectorAll('#tpls input').forEach((i) => i.addEventListener('change', () => { tpl = i.value; sessionStorage.setItem('iikobot.tpl', tpl); drawSecs(); haptic('select'); }));
  $(root, '#build').addEventListener('click', async () => {
    const keys = [...secsEl.querySelectorAll('input:checked')].map((i) => i.value);
    if (!keys.length) { toast('Выберите хотя бы один раздел'); return; }
    const title = `${TEMPLATES.find(([k]) => k === tpl)[1]}: ${scopeLabel()}, ${fmtRange(r)}`;
    const out = $(root, '#out'), btn = $(root, '#build');
    btn.disabled = true;
    out.innerHTML = `<section class="panel"><div class="panel-head"><h2>Собираю из ${src()}</h2></div><ol class="steps">${keys.map((k) => `<li data-k="${k}">${icon('clock', 16)}${esc(SECTIONS[k][0])}</li>`).join('')}</ol></section>`;
    const done = [];
    for (const k of keys) {
      const li = out.querySelector(`[data-k="${k}"]`);
      try {
        const [t, tool, a] = SECTIONS[k];
        const d = await data(tool, a());
        done.push({ key: k, title: t, d });
        li.className = 'done'; li.innerHTML = icon('check', 16) + esc(t);
      } catch (e) { li.className = 'fail'; li.innerHTML = icon('x', 16) + `${esc(SECTIONS[k][0])}: ${esc(e.message)}`; }
    }
    btn.disabled = false;
    if (!done.length) return;
    haptic('success');
    const secs = done.map((x) => ({ title: x.title, result_id: x.d.result_id }));
    out.innerHTML = `<header class="page-head"><h1 style="font-size:20px">${esc(title)}</h1><p class="finding">Сформировано ${new Date().toLocaleString('ru-RU', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })}${state.me?.demo ? '. Демо-данные.' : ''}</p></header>
      <div class="report-actions actions">
        <button class="btn primary" id="x">${icon('download', 18)}Excel</button>
        ${me.features.sheets ? `<button class="btn" id="gs">${icon('table', 18)}Google Таблица</button>` : ''}
        ${me.features.telegram_send ? `<button class="btn" id="tgsend">${icon('plane', 18)}В Telegram</button>` : ''}
        <button class="btn" id="pr">${icon('print', 18)}PDF</button>
        ${me.features.assistant ? `<button class="btn wide" id="aitext">${icon('spark', 18)}Текст для руководителя</button>` : ''}
      </div>
      <div class="panel" id="ai" hidden><div class="panel-head"><h2>Текст для руководителя</h2><button class="link-btn" id="ai-copy" hidden>${icon('copy', 16)}Копировать</button></div><div class="ai-text selectable" id="ai-text"></div></div>
      ${done.map((x) => `<section class="panel report-sec"><div class="panel-head"><h2>${esc(x.title)}</h2><span class="meta">${esc(prettyPeriod(x.d.период) || (x.d.на_момент ? `на ${cellText('', x.d.на_момент)}` : ''))}</span></div><div data-prev="${x.key}"></div></section>`).join('')}`;
    let salesTotals = false;
    for (const x of done) {
      const sales = ['sales_summary', 'sales_breakdown'].includes(SECTIONS[x.key][1]);
      preview(out.querySelector(`[data-prev="${x.key}"]`), x.d, !(sales && salesTotals));
      if (sales) salesTotals = true;
    }
    out.querySelector('#x').addEventListener('click', (e) => exportXlsx(title, secs, e.currentTarget));
    out.querySelector('#gs')?.addEventListener('click', async (e) => {
      const b = e.currentTarget, was = b.innerHTML; b.disabled = true; b.innerHTML = '<span class="spin"></span>Выгружаю…';
      try { const res = await api('/api/export/sheets', { title, sections: secs }); toast('Таблица готова', 'success'); openLink(res.url); } catch (er) { toast(er.message, 'error'); } finally { b.disabled = false; b.innerHTML = was; }
    });
    out.querySelector('#tgsend')?.addEventListener('click', async (e) => {
      const b = e.currentTarget; b.disabled = true;
      try { await api('/api/export/telegram', { title, sections: secs }); toast('Отправил файл вам в Telegram', 'success'); } catch (er) { toast(er.message, 'error'); } finally { b.disabled = false; }
    });
    out.querySelector('#pr').addEventListener('click', () => window.print());
    out.querySelector('#aitext')?.addEventListener('click', async (e) => {
      const b = e.currentTarget, was = b.innerHTML; b.disabled = true; b.innerHTML = '<span class="spin"></span>Пишу…';
      const box = out.querySelector('#ai'); box.hidden = false; out.querySelector('#ai-text').innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
      try {
        // текст пишется по уже собранным цифрам отчёта — одним запросом, за секунды
        const res = await api('/api/report/text', { title, sections: secs });
        const t = out.querySelector('#ai-text'); t.classList.remove('error'); box.classList.remove('no-print'); t.textContent = res.text;
        out.querySelector('#ai-copy').hidden = false;
      } catch (er) {
        const t = out.querySelector('#ai-text'); t.classList.add('error'); box.classList.add('no-print'); out.querySelector('#ai-copy').hidden = true;
        t.textContent = `Не получилось написать текст: ${er.message} Таблицы, Excel и PDF работают и без этого.`;
      } finally { b.disabled = false; b.innerHTML = was; }
    });
    out.querySelector('#ai-copy').addEventListener('click', () => copyText(out.querySelector('#ai-text').textContent));
    out.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
}

function prettyPeriod(p) {
  const m = String(p || '').match(/(\d{4}-\d{2}-\d{2})\s*—\s*(\d{4}-\d{2}-\d{2})/);
  return m ? fmtRange({ from: m[1], to: m[2] }) : (p || '');
}

// краткий предпросмотр любого результата: итоги + первые строки главной таблицы
const COL_NAMES = {
  day: 'Дата', hour: 'Час', dish: 'Блюдо', dish_group: 'Группа', waiter: 'Официант', pay_type: 'Тип оплаты', department: 'Ресторан',
  подразделение: 'Ресторан', выручка_со_скидкой: 'Выручка', сумма_без_скидки: 'Без скидки', блюд_шт: 'Блюд, шт', шт: 'Шт',
  'фудкост_%': 'Фудкост', 'доля_выручки_%': 'Доля выручки', 'изменение_выручки_%': 'К прошлому периоду', выручка_прошлый_период: 'Выручка раньше',
  блюд_шт_прошлый_период: 'Блюд раньше', выручка_на_гостя: 'На гостя', допродажи_выручка: 'Допродажи', 'допродажи_доля_выручки_%': 'Доля допродаж',
  допродажи_шт: 'Допродажи, шт', допродажи_шт_на_чек: 'Допродаж на чек', блюд_на_чек: 'Блюд на чек', 'смена_№': 'Смена', 'касса_№': 'Касса',
  заказы_со_скидкой: 'Заказы', тип_удаления: 'Тип', 'доля_выручка_%': 'Доля выручки', продано_шт: 'Продано, шт', валовая_прибыль: 'Прибыль',
  итого_сумма: 'Сумма', итого_шт: 'Позиций, шт', сумма_по_всем: 'Сумма остатков', всего: 'Позиций',
};
const VAL_NAMES = {
  DELETED_WITH_WRITEOFF: 'со списанием', DELETED_WITHOUT_WRITEOFF: 'без списания',
  OPEN: 'открыта', CLOSED: 'закрыта', ACCEPTED: 'принята', UNACCEPTED: 'не принята', HASWARNINGS: 'с предупреждениями',
};
const MONEY_KEY = /^(выручк|сумм|скидк|себест|средний_чек|начисл|налич|карт|изъят|внесен|расхожд|заказы|допродажи_выручка|валовая|в_кредит|за_счёт|итого_сумма)/;
const SKIP_COLS = ['id', 'code', 'departmentCodes', 'mainRoleCode', 'deleted', 'employee', 'тип'];
// главная таблица раздела: сводка по людям понятнее, чем каждая явка
const PREFER = ['по_сотрудникам', 'смены', 'официанты', 'блюда', 'строки', 'остатки'];
const colName = (k) => COL_NAMES[k] || (k.charAt(0).toUpperCase() + k.slice(1)).replace(/_%$/, ', %').replace(/_/g, ' ');
function cellText(k, v) {
  if (v == null || v === '') return '—';
  if (typeof v === 'number') {
    if (k.includes('%')) return fmt.pct(v);
    if (MONEY_KEY.test(k) || k === 'выручка_на_гостя') return fmt.money(v);
    return fmt.dec(v, v % 1 ? (Math.abs(v) < 1 ? 2 : 1) : 0);
  }
  if (Array.isArray(v)) return v.join(', ');
  const t = String(v);
  if (VAL_NAMES[t]) return VAL_NAMES[t];
  if (k === 'hour' && /^\d{1,2}$/.test(t)) return `${t.padStart(2, '0')}:00`;
  let m = t.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (m) return `${m[3]}.${m[2]} ${m[4]}:${m[5]}`;
  m = t.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (m) return new Date(+m[1], m[2] - 1, +m[3]).toLocaleDateString('ru-RU', { day: 'numeric', month: 'short', weekday: 'short' }).replace('.', '');
  return t;
}
// showTotals: итоги продаж одинаковы во всех разделах — показываем их один раз
function preview(el, d, showTotals = true) {
  const lists = Object.entries(d).filter(([k, v]) => Array.isArray(v) && v.length && typeof v[0] === 'object' && !k.startsWith('__') && k !== 'параметры');
  let totals = d.итого || d.итого_по_всем_строкам;
  if (!totals || typeof totals !== 'object') {
    totals = Object.fromEntries(Object.entries(d).filter(([k, v]) => typeof v === 'number' && /^(итого_|сумма_по_всем)/.test(k)));
    if (!Object.keys(totals).length) totals = null;
  }
  const main = lists.sort((a, b) => (PREFER.indexOf(a[0]) + 1 || 99) - (PREFER.indexOf(b[0]) + 1 || 99) || b[1].length - a[1].length)[0];
  // в разрезе блюд/групп/оплат «чеков» = чеки с позицией, в итогах это сбивает
  if (totals && main && ['dish', 'dish_group', 'pay_type'].some((c) => c in main[1][0])) {
    totals = Object.fromEntries(Object.entries(totals).filter(([k]) => !['чеков', 'средний_чек'].includes(k)));
  }
  let html = '';
  if (showTotals && totals) {
    html += `<div class="table-wrap"><table class="kv"><tbody>${Object.entries(totals).slice(0, 10).map(([k, v]) => `<tr><td>${esc(colName(k))}</td><td class="n">${esc(cellText(k, v))}</td></tr>`).join('')}</tbody></table></div>`;
  }
  if (main) {
    const [, rows] = main;
    const r0 = rows[0], perItem = ['dish', 'dish_group', 'pay_type'].some((c) => c in r0);
    // в превью — самое полезное; всё остальное есть в Excel
    const drop = (c) => SKIP_COLS.includes(c) || c === 'сумма_без_скидки' || c.endsWith('_прошлый_период')
      || ('фудкост_%' in r0 && ['скидки', 'себестоимость'].includes(c)) || (perItem && ['чеков', 'средний_чек'].includes(c));
    const cols = Object.keys(r0).filter((c) => typeof r0[c] !== 'object' && !drop(c)).slice(0, 6);
    const isNum = (c) => typeof rows[0][c] === 'number';
    html += `<div class="table-wrap" style="margin-top:${html ? 12 : 0}px"><table><thead><tr>${cols.map((c) => `<th class="${isNum(c) ? 'n' : ''}">${esc(colName(c))}</th>`).join('')}</tr></thead><tbody>${rows.slice(0, 8).map((r) => `<tr>${cols.map((c) => `<td class="${isNum(c) ? 'n' : ['day', 'hour', 'открыта', 'закрыта', 'начало', 'конец'].includes(c) ? 'nw' : ''}">${c.startsWith('изменение_') && typeof r[c] === 'number' ? changeCell(r[c]) : esc(cellText(c, r[c]))}</td>`).join('')}</tr>`).join('')}</tbody></table></div>${rows.length > 8 ? `<p class="more-rows">И ещё ${rows.length - 8} ${plural(rows.length - 8, 'строка', 'строки', 'строк')} — все в файле.</p>` : ''}`;
  }
  el.innerHTML = html || '<p class="empty">Нет данных за этот период.</p>';
}

// ================================================================ АССИСТЕНТ
const SUGGEST = ['Сколько сделали вчера и что это по сравнению с прошлой неделей?', 'Кто из официантов лучше допродаёт десерты и напитки?',
  'Что упало в продажах за неделю?', 'Отчёт руководителю за прошлую неделю с графиком'];
const chatLog = JSON.parse(sessionStorage.getItem('iikobot.chat') || '[]');
function saveChat() { try { sessionStorage.setItem('iikobot.chat', JSON.stringify(chatLog.slice(-40).map((m) => ({ ...m, images: [] })))); } catch { /* */ } }

export async function assistant(root) {
  const me = state.me;
  root.innerHTML = `${head('Ассистент', '', `<button class="btn" id="new">${icon('new', 18)}Новый разговор</button>`)}
    ${me.features.assistant ? '' : '<div class="notice">Ассистент пока не подключён — обратитесь к администратору. Сводка, аналитика и отчёты работают и без него.</div>'}
    <div class="chat" id="chat" aria-live="polite"></div>
    <form class="composer" id="form" autocomplete="off">
      <button type="button" class="round ghost" id="mic" aria-label="Сказать голосом">${icon('mic', 20)}</button>
      <div class="rec-bar" id="recbar" hidden><span class="red"></span><span id="rectime">0:00</span><span class="lvl"><i id="lvl"></i></span><button type="button" class="link-btn" id="reccancel">Отмена</button></div>
      <textarea id="text" rows="1" placeholder="Вопрос по данным ${src()}" aria-label="Вопрос"></textarea>
      <button class="round" id="send" aria-label="Отправить">${icon('send', 20)}</button>
    </form>`;
  const chat = $(root, '#chat'), ta = $(root, '#text');
  const render = () => {
    if (!chatLog.length) {
      chat.innerHTML = `<p class="finding">Отвечаю только по данным из ${src()}: сам запрашиваю нужные отчёты и показываю, откуда цифры. Можно говорить голосом.</p><div class="suggest">${SUGGEST.map((s) => `<button type="button">${esc(s)}</button>`).join('')}</div>`;
      chat.querySelectorAll('.suggest button').forEach((b) => b.addEventListener('click', () => ask(b.textContent)));
      return;
    }
    chat.innerHTML = chatLog.map(msgHTML).join('');
    chat.querySelectorAll('[data-copy]').forEach((b) => b.addEventListener('click', () => copyText(chatLog[+b.dataset.copy].text)));
    bindActions();
  };
  const msgHTML = (m, i) => {
    if (m.role === 'me') return `<div class="msg me">${m.voice ? `<div class="voice">${icon('mic', 14)}голосом</div>` : ''}${esc(m.text)}</div>`;
    if (m.pending) return '<div class="msg bot"><span class="typing" aria-label="Думаю"><i></i><i></i><i></i></span></div>';
    return `<div class="msg bot selectable">${linkify(esc(m.text))}${(m.images || []).map((im) => `<img src="${im.src}" alt="${esc(im.caption || 'График')}">`).join('')}${(m.actions || []).map((a) => `<div class="act" data-i="${i}" data-a="${esc(a.id)}">${esc(a.summary)}${a.done ? `<div style="margin-top:6px"><b>${esc(a.done)}</b></div>` : `<div class="actions"><button class="btn primary" data-yes>Выполнить</button><button class="btn" data-no>Отмена</button></div>`}</div>`).join('')}${m.sources ? `<details class="sources"><summary>${m.source_errors ? 'Откуда данные (есть ошибки)' : 'Откуда данные'}</summary><div>${linkify(esc(m.sources))}</div></details>` : ''}${(m.links || []).length ? `<div class="sources">${m.links.map((l) => linkify(esc(l))).join('<br>')}</div>` : ''}${m.text ? `<button type="button" class="msg-copy" data-copy="${i}" aria-label="Копировать ответ">${icon('copy', 15)}Копировать</button>` : ''}</div>`;
  };
  const bindActions = () => chat.querySelectorAll('.act').forEach((box) => {
    const go = async (confirm) => {
      const m = chatLog[+box.dataset.i], a = m.actions.find((x) => x.id === box.dataset.a);
      try { const res = await api('/api/action/' + a.id, { confirm }); a.done = (confirm ? (res.ok ? '✓ ' : '⚠ ') : '✕ ') + res.message; haptic(res.ok ? 'success' : 'error'); } catch (e) { a.done = e.message; haptic('error'); }
      saveChat(); render();
    };
    box.querySelector('[data-yes]')?.addEventListener('click', () => go(true));
    box.querySelector('[data-no]')?.addEventListener('click', () => go(false));
  });
  const scroll = () => requestAnimationFrame(() => window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' }));
  // длинный ответ показываем с начала, а не с конца
  const scrollToAnswer = () => requestAnimationFrame(() => {
    const last = chat.lastElementChild;
    if (last && last.offsetHeight > innerHeight * 0.5) last.scrollIntoView({ behavior: 'smooth', block: 'start' }); else scroll();
  });
  // высота поля ввода меняется — чат снизу отступает ровно на неё
  const composer = root.querySelector('.composer');
  const ro = new ResizeObserver(() => document.documentElement.style.setProperty('--composer-h', `${composer.offsetHeight}px`));
  ro.observe(composer);
  let busy = false;
  async function ask(text, voice = false) {
    text = text.trim();
    if (!text || busy) return;
    if (!me.features.assistant) { toast('Ассистент не настроен'); return; }
    busy = true; $(root, '#send').disabled = true; haptic('light');
    chatLog.push({ role: 'me', text, voice }, { role: 'bot', pending: true });
    render(); scroll();
    try {
      const res = await api('/api/chat', { text, voice });
      chatLog[chatLog.length - 1] = { role: 'bot', text: res.text, sources: res.sources, source_errors: res.source_errors, links: res.links, images: res.images, actions: res.actions };
      haptic('success');
    } catch (e) {
      chatLog[chatLog.length - 1] = { role: 'bot', text: e.message };
      haptic('error');
    }
    busy = false; $(root, '#send').disabled = false; saveChat(); render(); scrollToAnswer();
  }
  render(); scroll();
  ta.addEventListener('input', () => { ta.style.height = 'auto'; ta.style.height = Math.min(140, ta.scrollHeight) + 'px'; });
  ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $(root, '#form').requestSubmit(); } });
  // пока поле в фокусе, панель ввода опущена (таббар скрыт): кнопки не должны забирать фокус,
  // иначе панель прыгает вверх между нажатием и отпусканием и тап уходит мимо
  ['#send', '#mic'].forEach((sel) => $(root, sel).addEventListener('pointerdown', (e) => { if (document.activeElement === ta) e.preventDefault(); }));
  $(root, '#form').addEventListener('submit', (e) => {
    e.preventDefault();
    if (matchMedia('(pointer: coarse)').matches) ta.blur();
    if (busy) { toast('Дождитесь ответа на предыдущий вопрос — текст останется в поле'); return; }
    const t = ta.value; ta.value = ''; ta.style.height = ''; ask(t);
  });
  $(root, '#new').addEventListener('click', async () => { chatLog.length = 0; saveChat(); render(); try { await api('/api/chat/reset', {}); } catch { /* */ } toast('Начали заново'); });

  // голос: запись в браузере → распознавание на сервере (тот же движок, что для голосовых в боте)
  const mic = $(root, '#mic'), bar = $(root, '#recbar');
  let rec = null, chunks = [], timer = null, started = 0, stream = null, cancelled = false, raf = null;
  const stopUi = () => { clearInterval(timer); cancelAnimationFrame(raf); bar.hidden = true; ta.hidden = false; $(root, '#send').hidden = false; mic.classList.remove('rec'); mic.innerHTML = icon('mic', 20); mic.setAttribute('aria-label', 'Сказать голосом'); stream?.getTracks().forEach((t) => t.stop()); };
  mic.addEventListener('click', async () => {
    if (rec && rec.state === 'recording') { rec.stop(); return; }
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) { toast('Запись голоса здесь недоступна — отправьте голосовое боту в чате'); return; }
    try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); } catch { toast('Нет доступа к микрофону — разрешите его в настройках'); return; }
    const type = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'].find((t) => MediaRecorder.isTypeSupported?.(t)) || '';
    rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined); chunks = []; cancelled = false;
    rec.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    rec.onstop = async () => {
      stopUi();
      if (cancelled || !chunks.length) return;
      const blob = new Blob(chunks, { type: rec.mimeType || 'audio/webm' });
      const ext = (rec.mimeType || '').includes('mp4') ? 'm4a' : (rec.mimeType || '').includes('ogg') ? 'ogg' : 'webm';
      const fd = new FormData(); fd.append('audio', blob, 'voice.' + ext);
      ta.placeholder = 'Распознаю…'; ta.disabled = true;
      try { const r2 = await api('/api/voice', fd); ask(r2.text, true); } catch (e) { toast(e.message, 'error'); } finally { ta.disabled = false; ta.placeholder = `Вопрос по данным ${src()}`; }
    };
    // уровень громкости — чтобы было видно, что микрофон слышит
    try {
      const ac = new (window.AudioContext || window.webkitAudioContext)(), an = ac.createAnalyser(); an.fftSize = 256;
      ac.createMediaStreamSource(stream).connect(an); const buf = new Uint8Array(an.frequencyBinCount);
      const tick = () => { an.getByteTimeDomainData(buf); let m = 0; for (const v of buf) m = Math.max(m, Math.abs(v - 128)); $(root, '#lvl').style.width = Math.min(100, m * 1.6) + '%'; raf = requestAnimationFrame(tick); };
      tick(); rec.addEventListener('stop', () => ac.close());
    } catch { /* без индикатора */ }
    rec.start(); started = Date.now(); haptic('medium');
    bar.hidden = false; ta.hidden = true; $(root, '#send').hidden = true;
    mic.classList.add('rec'); mic.innerHTML = icon('stop', 20); mic.setAttribute('aria-label', 'Остановить и отправить');
    timer = setInterval(() => { const s = Math.floor((Date.now() - started) / 1000); $(root, '#rectime').textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; if (s >= 300) rec.stop(); }, 250);
  });
  $(root, '#reccancel').addEventListener('click', () => { cancelled = true; rec?.stop(); });
  return () => { ro.disconnect(); if (rec?.state === 'recording') { cancelled = true; rec.stop(); } };
}
function linkify(s) { return s.replace(/https?:\/\/[^\s<]+/g, (u) => `<a href="${u}" target="_blank" rel="noopener">${u.length > 60 ? u.slice(0, 57) + '…' : u}</a>`); }

// ================================================================ ЕЩЁ
export async function more(root, q, ctx) {
  const me = state.me;
  // у каждого пункта — что внутри: человек выбирает по задаче, а не угадывает по названию
  const item = (href, ico, title, sub, tone = '') => `<a href="${href}"><span class="tile-ico ${tone}">${icon(ico)}</span><span>${esc(title)}<small>${esc(sub)}</small></span><span class="chev">${icon('chevron', 18)}</span></a>`;
  const manage = [
    me.user.admin && item('#/access', 'shield', 'Доступ', 'Пригласить управляющих, роли и рестораны', 'violet'),
    me.saas?.director && item('#/company', 'gear', 'Компания', me.pos === 'poster' ? 'Рестораны, планы, допродажи, подключение Poster' : 'Рестораны, планы, допродажи, подключение iiko', 'slate'),
    me.saas && item('#/subscription', 'card', 'Подписка', me.saas.tenants.length > 1 ? 'Тариф, срок и мои компании' : 'Тариф и срок', 'green'),
    me.saas?.super && item('#/admin', 'briefcase', 'Клиенты сервиса', 'Все компании, продление и тарифы', 'amber'),
  ].filter(Boolean);
  root.innerHTML = `${head('Ещё', 'Остальные разделы и настройки')}
    <h2 class="section-title">${me.pos === 'poster' ? 'Команда' : 'Деньги и склад'}</h2>
    <div class="menu-list rich">
      ${shown('cash') ? item('#/cash', 'cash', 'Касса', 'Кассовые смены и расхождения', 'green') : ''}
      ${shown('stock') ? item('#/stock', 'box', 'Склад', 'Остатки и минусы на складах', 'amber') : ''}
      ${item('#/staff', 'users', 'Сотрудники', me.pos === 'poster' ? 'Команда из Poster' : 'Команда из iiko: должности и ставки', 'blue')}
    </div>
    ${manage.length ? `<h2 class="section-title">Управление</h2><div class="menu-list rich">${manage.join('')}</div>` : ''}
    <h2 class="section-title">Приложение</h2>
    <div class="menu-list">
      ${ctx.canInstall() ? `<button id="install">${icon('install')}Установить на экран «Домой»</button>` : ''}
      ${ctx.iosHint() ? `<div class="hint-row">${icon('install')} Чтобы установить на iPhone: «Поделиться» → «На экран Домой».</div>` : ''}
      <button id="refresh">${icon('refresh')}Обновить данные из ${src()}</button>
      <button id="logout" class="danger-row">${icon('logout')}Выйти</button>
    </div>
    <p class="section-title">${esc(me.user.name)}${me.demo ? ' · демо-данные' : ''}. ${esc(me.user.role_title || me.org.role)}: ${esc(me.org.departments.length > 1 && !me.org.restaurant ? 'все рестораны' : me.org.departments.join(', '))}.</p>`;
  $(root, '#install')?.addEventListener('click', () => ctx.install());
  $(root, '#refresh').addEventListener('click', () => { ctx.refresh(); toast('Данные будут загружены заново'); });
  $(root, '#logout').addEventListener('click', () => ctx.logout());
}

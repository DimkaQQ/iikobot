// Конструктор отчётов (строки × показатели × фильтры, как сводные отчёты iiko) и рассылка по расписанию.
// Отчёт собирает сервер кодом из тех же данных iiko — ИИ не участвует, поэтому это бесплатно и быстро.
import { exportXlsx } from './views.js';
import { api, deps, esc, fmt, fmtRange, haptic, icon, openLink, range, sheet, state, toast } from './core.js';

const $ = (root, sel) => root.querySelector(sel);
let META = null;
async function meta() { if (!META) META = await api('/api/reports/meta'); return META; }

function val(kind, v) {
  if (v == null) return '<span class="dash">—</span>';
  if (kind === 'money') return esc(fmt.money(v));
  if (kind === 'pct') return esc(fmt.pct(v));
  if (kind === 'change') {
    const cls = v > 0 ? 'pos' : v < 0 ? 'neg' : '';
    return `<span class="${cls}">${v > 0 ? '+' : v < 0 ? '−' : ''}${fmt.dec(Math.abs(v), 1)}%</span>`;
  }
  return esc(fmt.int(v));
}

// ---------------------------------------------------------------- таблица результата
function pivotTable(el, p) {
  const ms = p.metrics, nested = p.groups.some((g) => g.key != null);
  let sort = null;
  const draw = () => {
    const ord = (rows) => (sort ? [...rows].sort((a, b) => {
      const x = a.values[sort.k] ?? -Infinity, y = b.values[sort.k] ?? -Infinity;
      return sort.dir === 'asc' ? x - y : y - x;
    }) : rows);
    const head = `<tr><th><button data-k="">${esc(p.dims.map((d) => d.title).join(' → '))}</button></th>${ms.map((m) => `<th class="n"><button data-k="${m.key}">${esc(m.title)}${sort?.k === m.key ? (sort.dir === 'asc' ? ' ↑' : ' ↓') : ''}</button></th>`).join('')}</tr>`;
    const cells = (v, b) => ms.map((m) => `<td class="n">${b ? '<b>' : ''}${val(m.kind, v[m.key])}${b ? '</b>' : ''}</td>`).join('');
    let body = '';
    for (const g of (nested ? ord(p.groups) : p.groups)) {
      if (g.key != null) body += `<tr class="pv-group"><td><b>${esc(g.key)}</b></td>${cells(g.values, true)}</tr>`;
      for (const r of ord(g.rows)) body += `<tr><td class="${g.key != null ? 'pv-sub' : ''}">${esc((g.key != null ? r.keys.slice(1) : r.keys).join(' · '))}</td>${cells(r.values)}</tr>`;
    }
    body += `<tr class="pv-total"><td><b>Итого</b></td>${cells(p.total, true)}</tr>`;
    el.innerHTML = `<div class="table-wrap pivot"><table><thead>${head}</thead><tbody>${body}</tbody></table></div>`;
    el.querySelectorAll('th button').forEach((b) => b.addEventListener('click', () => {
      const k = b.dataset.k;
      sort = !k ? null : sort?.k === k ? { k, dir: sort.dir === 'asc' ? 'desc' : 'asc' } : { k, dir: 'desc' };
      haptic('select'); draw();
    }));
  };
  draw();
}

// ---------------------------------------------------------------- конструктор
const BLANK = { name: '', rows: ['dish_group'], metrics: ['revenue', 'qty', 'share'], filters: {}, period: 'last7', sort: '', top: 0 };

export async function builder(root, q) {
  const M = await meta();
  let list = (await api('/api/reports/templates')).templates;
  let cur = null;               // выбранный сохранённый шаблон
  let spec = structuredClone(BLANK);
  const want = q?.get('id');
  if (want) { const t = list.find((x) => x.id === want); if (t) { cur = t; spec = pick(t); } }

  root.innerHTML = `<div class="grid builder">
      <section><div class="panel-head"><h2 class="section-title" style="margin:0">Шаблоны</h2><button class="link-btn" id="new">${icon('new', 16)} Новый</button></div><div class="tpl-list" id="list"></div></section>
      <section class="panel" id="editor"></section>
    </div>
    <div id="result" style="margin-top:var(--gap)"></div>`;

  function pick(t) { return { name: t.name, rows: [...t.rows], metrics: [...t.metrics], filters: structuredClone(t.filters || {}), period: t.period, sort: t.sort || '', top: t.top || 0, shared: !!t.shared }; }

  const drawList = () => {
    const grp = [['Мои', list.filter((t) => t.mine)], ['Общие', list.filter((t) => !t.mine)]];
    $(root, '#list').innerHTML = grp.filter(([, ts]) => ts.length).map(([h, ts]) => `<p class="tpl-h">${h}</p>${ts.map((t) => `<button class="tpl ${cur?.id === t.id ? 'on' : ''}" data-id="${t.id}"><b>${esc(t.name)}${t.shared && t.mine ? ' <span class="tag a">для всех</span>' : ''}</b><small>${esc(t.summary)}</small></button>`).join('')}`).join('')
      || '<p class="empty">Шаблонов пока нет</p>';
    root.querySelectorAll('.tpl').forEach((b) => b.addEventListener('click', () => {
      cur = list.find((t) => t.id === b.dataset.id); spec = pick(cur); haptic('select'); drawList(); drawEditor();
      history.replaceState(null, '', `#/reports?tab=builder&id=${encodeURIComponent(cur.id)}`);
      run().then(() => { if (!matchMedia('(min-width: 900px)').matches) $(root, '#result').scrollIntoView({ behavior: 'smooth', block: 'start' }); });
    }));
  };

  const checks = (name, items, on) => Object.entries(items).map(([k, t]) => `<label class="chip"><input type="checkbox" name="${name}" value="${esc(k)}" ${on.includes(k) ? 'checked' : ''}><span>${esc(t)}</span></label>`).join('');
  const multi = (key, title, values) => {
    const on = spec.filters[key] || [];
    if (!values.length && !on.length) return '';
    const all = [...new Set([...on, ...values])];
    return `<details class="flt"><summary>${esc(title)}: <span>${on.length ? esc(on.slice(0, 3).join(', ')) + (on.length > 3 ? ` и ещё ${on.length - 3}` : '') : 'все'}</span></summary>
      <div class="flt-box">${all.map((v) => `<label class="check"><input type="checkbox" data-f="${key}" value="${esc(v)}" ${on.includes(v) ? 'checked' : ''}>${esc(v)}</label>`).join('')}</div></details>`;
  };

  const drawEditor = () => {
    const ed = $(root, '#editor');
    const editable = !cur || cur.editable;
    const left = Object.entries(M.dimensions).filter(([k]) => !spec.rows.includes(k));
    ed.innerHTML = `<div class="form">
      <label class="field"><span>Название</span><input id="f-name" value="${esc(spec.name)}" maxlength="60" placeholder="Например: Бар по часам"></label>
      <div class="field"><span>Строки — группировка, по порядку</span>
        <div class="rows">${spec.rows.map((r, i) => `<span class="row-chip">${i + 1}. ${esc(M.dimensions[r])}${i ? `<button data-up="${i}" title="Выше" aria-label="Выше">↑</button>` : ''}<button data-rm="${i}" title="Убрать" aria-label="Убрать">${icon('x', 14)}</button></span>`).join('')}
        ${spec.rows.length < 3 ? `<select id="f-add" aria-label="Добавить группировку"><option value="">+ добавить</option>${left.map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join('')}</select>` : ''}</div></div>
      <div class="field"><span>Показатели</span><div class="chips" id="f-metrics">${checks('m', Object.fromEntries(Object.entries(M.metrics).map(([k, v]) => [k, v.title])), spec.metrics)}</div></div>
      <div class="field"><span>Фильтры</span>
        <div class="chips" id="f-deps">${state.me.org.departments.length > 1 ? checks('d', Object.fromEntries(state.me.org.departments.map((d) => [d, d])), spec.filters.departments || []) : ''}</div>
        <small class="hint">${state.me.org.departments.length > 1 ? 'Рестораны: ничего не отмечено — как выбрано вверху приложения. ' : ''}</small>
        ${multi('dish_groups', 'Группы блюд', M.values.dish_groups)}${multi('waiters', 'Официанты', M.values.waiters)}${multi('dishes', 'Блюда', M.values.dishes)}
      </div>
      <div class="field-row">
        <label class="field"><span>Период</span><select id="f-period">${Object.entries(M.periods).map(([k, t]) => `<option value="${k}" ${spec.period === k ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select></label>
        <label class="field"><span>Сортировка</span><select id="f-sort"><option value="">Обычная</option>${spec.metrics.map((m) => `<option value="${m}" ${spec.sort === m ? 'selected' : ''}>${esc(M.metrics[m].title)}</option>`).join('')}</select></label>
        <label class="field"><span>Топ строк в группе</span><input id="f-top" type="number" min="0" max="500" value="${spec.top || ''}" placeholder="все"></label>
      </div>
      ${M.admin && editable ? `<label class="check"><input type="checkbox" id="f-shared" ${spec.shared ? 'checked' : ''}>Общий — виден всем пользователям</label>` : ''}
      ${cur && !editable ? `<p class="notice info">${cur.builtin ? 'Встроенный шаблон' : 'Общий шаблон'} — изменить нельзя, но можно сохранить свою копию.</p>` : ''}
      <div class="actions">
        <button class="btn primary" id="b-run">${icon('table', 18)}Показать</button>
        ${editable ? `<button class="btn" id="b-save">${icon('check', 18)}${cur ? 'Сохранить' : 'Сохранить шаблон'}</button>` : ''}
        ${cur ? `<button class="btn" id="b-copy">${icon('new', 18)}${editable ? 'Копия' : 'Сохранить как свой'}</button>` : ''}
        ${cur && editable ? `<button class="btn" id="b-del">${icon('trash', 18)}Удалить</button>` : ''}
        <button class="link-btn" id="b-range">или за период вверху: ${esc(fmtRange(range()))}</button>
      </div></div>`;
    const read = () => {
      spec.name = $(ed, '#f-name').value.trim();
      spec.metrics = [...ed.querySelectorAll('input[name=m]:checked')].map((i) => i.value);
      const ds = [...ed.querySelectorAll('input[name=d]:checked')].map((i) => i.value);
      const f = {}; if (ds.length) f.departments = ds;
      for (const k of ['dish_groups', 'waiters', 'dishes']) { const v = [...ed.querySelectorAll(`input[data-f=${k}]:checked`)].map((i) => i.value); if (v.length) f[k] = v; }
      spec.filters = f;
      spec.period = $(ed, '#f-period').value; spec.sort = $(ed, '#f-sort').value; spec.top = +$(ed, '#f-top').value || 0;
      if ($(ed, '#f-shared')) spec.shared = $(ed, '#f-shared').checked;
    };
    ed.querySelectorAll('[data-rm]').forEach((b) => b.addEventListener('click', () => { read(); spec.rows.splice(+b.dataset.rm, 1); drawEditor(); }));
    ed.querySelectorAll('[data-up]').forEach((b) => b.addEventListener('click', () => { read(); const i = +b.dataset.up; [spec.rows[i - 1], spec.rows[i]] = [spec.rows[i], spec.rows[i - 1]]; drawEditor(); }));
    $(ed, '#f-add')?.addEventListener('change', (e) => { if (!e.target.value) return; read(); spec.rows.push(e.target.value); drawEditor(); });
    $(ed, '#f-metrics').addEventListener('change', () => { read(); drawEditor(); });
    ed.querySelectorAll('.flt input').forEach((i) => i.addEventListener('change', () => { read(); const open = i.closest('details'); const k = i.dataset.f; drawEditor(); const d = $(ed, `input[data-f=${k}]`)?.closest('details'); if (d && open) d.open = true; }));
    $(ed, '#b-run').addEventListener('click', () => { read(); run(); });
    $(ed, '#b-range').addEventListener('click', () => { read(); run(range()); });
    $(ed, '#b-save')?.addEventListener('click', async () => { read(); await save(cur?.id); });
    $(ed, '#b-copy')?.addEventListener('click', async () => { read(); if (cur && spec.name === cur.name) spec.name = `${spec.name} (копия)`.slice(0, 60); spec.shared = false; await save(null); });
    $(ed, '#b-del')?.addEventListener('click', async () => {
      if (!confirm(`Удалить шаблон «${cur.name}»? Он пропадёт и из рассылок.`)) return;
      try { await api(`/api/reports/templates/${cur.id}`, undefined, { method: 'DELETE' }); toast('Удалён'); cur = null; spec = structuredClone(BLANK); await reload(); } catch (e) { toast(e.message, 'error'); }
    });
  };

  async function save(id) {
    try {
      if (!spec.name) { toast('Дайте шаблону название'); $(root, '#f-name').focus(); return; }
      const r = await api(id ? `/api/reports/templates/${id}` : '/api/reports/templates', spec, { method: id ? 'PUT' : 'POST' });
      cur = r.template; spec = pick(cur); toast('Шаблон сохранён. Его можно вызвать в боте: /reports', 'success'); haptic('success');
      await reload();
    } catch (e) { toast(e.message, 'error'); }
  }
  async function reload() { list = (await api('/api/reports/templates')).templates; if (cur) cur = list.find((t) => t.id === cur.id) || null; drawList(); drawEditor(); }

  async function run(r) {
    const out = $(root, '#result');
    if (!spec.metrics.length) { toast('Отметьте хотя бы один показатель'); return; }
    out.innerHTML = '<section class="panel"><div class="skel line"></div><div class="skel line" style="width:70%"></div><div class="skel block"></div></section>';
    const body = { spec: { ...spec, name: spec.name || 'Отчёт' } };
    if (r) { body.date_from = r.from; body.date_to = r.to; }
    if (!(spec.filters.departments || []).length) body.departments = deps();
    try {
      const d = await api('/api/reports/run', body);
      const p = d._pivot, title = `${p.name}: ${fmtRange({ from: p.period[0], to: p.period[1] })}`;
      out.innerHTML = `<section class="panel"><div class="panel-head"><h2>${esc(title)}</h2><span class="meta">${p.compare ? `сравнение с ${esc(fmtRange({ from: p.compare[0], to: p.compare[1] }))}` : ''}</span></div>
        ${(p.notes || []).map((n) => `<p class="notice info">${esc(n)}</p>`).join('')}<div id="pv"></div>
        <div class="actions" style="margin-top:12px">
          <button class="btn" id="x">${icon('download', 18)}Excel</button>
          ${state.me.features.sheets ? `<button class="btn" id="gs">${icon('table', 18)}Google Таблица</button>` : ''}
          ${state.me.features.telegram_send ? `<button class="btn" id="tg">${icon('plane', 18)}В Telegram</button>` : ''}
        </div></section>`;
      if (!p.groups.some((g) => (g.rows || []).length)) {
        $(out, '#pv').innerHTML = '<p class="empty">По выбранным фильтрам за этот период ничего не продано. Проверьте фильтры (официант или блюдо могут быть из другого ресторана) или период.</p>';
        $(out, '.actions').hidden = true;
        return;
      }
      pivotTable($(out, '#pv'), p);
      const secs = [{ title: p.name, result_id: d.result_id }];
      $(out, '#x').addEventListener('click', (e) => exportXlsx(title, secs, e.currentTarget));
      $(out, '#gs')?.addEventListener('click', async (e) => { const b = e.currentTarget; b.disabled = true; try { const f = await api('/api/export/sheets', { title, sections: secs }); toast('Таблица готова', 'success'); openLink(f.url); } catch (er) { toast(er.message, 'error'); } finally { b.disabled = false; } });
      $(out, '#tg')?.addEventListener('click', async (e) => { const b = e.currentTarget; b.disabled = true; try { await api('/api/export/telegram', { title, sections: secs }); toast('Отправил файл в Telegram', 'success'); } catch (er) { toast(er.message, 'error'); } finally { b.disabled = false; } });
    } catch (e) { out.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
  }

  $(root, '#new').addEventListener('click', () => { cur = null; spec = structuredClone(BLANK); $(root, '#result').innerHTML = ''; drawList(); drawEditor(); $(root, '#f-name').focus(); });
  drawList(); drawEditor();
  if (cur) run();
}

// ---------------------------------------------------------------- рассылка
const DAYS = ['понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье'];

export async function mailing(root) {
  const M = await meta();
  const tpls = (await api('/api/reports/templates')).templates;
  const partName = (p) => (M.parts[p] || (p.startsWith('tpl:') ? '📋 ' + (tpls.find((t) => t.id === p.slice(4))?.name || 'шаблон') : p));
  let subs = [];
  const load = async () => { subs = (await api('/api/reports/subscriptions')).subscriptions; draw(); };

  const draw = () => {
    root.innerHTML = `${M.can_mail ? '' : '<p class="notice">Рассылка приходит в Telegram. Чтобы получать её, откройте приложение из бота или войдите через Telegram.</p>'}
      <p class="finding" style="margin-bottom:12px">Выберите, что присылать (выручку, кассовые смены, кто на смене, полный отчёт или свои шаблоны), в какие дни и во сколько. Время — ${esc(tzName(M.tz))}. То же самое — в боте командой /mailing.</p>
      <div class="sub-list">${subs.map((s) => `<section class="panel sub ${s.enabled ? '' : 'off'}" data-id="${s.id}">
        <div class="panel-head"><h2>${esc(s.name)}</h2><label class="switch" title="${s.enabled ? 'Выключить' : 'Включить'}"><input type="checkbox" data-toggle ${s.enabled ? 'checked' : ''}><span></span></label></div>
        <p class="sub-when">${icon('clock', 16)} ${esc(s.schedule)}</p>
        <p class="sub-parts">${s.parts.length ? s.parts.map((p) => `<span class="tag">${esc(partName(p))}</span>`).join(' ') : '<span class="tag warn">ничего не выбрано</span>'}</p>
        <div class="panel-foot"><span>${/^не придёт/.test(s.next) ? 'Не придёт: рассылка выключена или пустая' : `Следующая: ${esc(s.next)}`}</span><span class="actions"><button class="link-btn" data-edit>Изменить</button>${M.can_mail ? '<button class="link-btn" data-send>Прислать сейчас</button>' : ''}</span></div>
      </section>`).join('') || '<p class="empty">Рассылок пока нет.</p>'}</div>
      <div class="actions" style="margin-top:var(--gap)"><button class="btn primary" id="add">${icon('new', 18)}Новая рассылка</button></div>`;
    $(root, '#add').addEventListener('click', () => edit(null));
    root.querySelectorAll('.sub').forEach((el) => {
      const s = subs.find((x) => x.id === el.dataset.id);
      $(el, '[data-toggle]').addEventListener('change', async (e) => {
        try { await api(`/api/reports/subscriptions/${s.id}`, { enabled: e.target.checked }, { method: 'PUT' }); haptic('select'); await load(); } catch (er) { toast(er.message, 'error'); }
      });
      $(el, '[data-edit]').addEventListener('click', () => edit(s));
      $(el, '[data-send]')?.addEventListener('click', async (e) => {
        const b = e.currentTarget; b.disabled = true; b.textContent = 'Отправляю…';
        try { await api(`/api/reports/subscriptions/${s.id}/send`, {}); toast('Отправил в Telegram', 'success'); } catch (er) { toast(er.message, 'error'); } finally { b.disabled = false; b.textContent = 'Прислать сейчас'; }
      });
    });
  };

  const edit = (s) => {
    const v = s ? structuredClone(s) : { name: subs.length ? `Рассылка ${subs.length + 1}` : 'Утренний отчёт', enabled: true, when: 'daily', weekday: 0, time: '09:30', period: 'yesterday', parts: ['report'], departments: [], excel: false, sheets: false };
    sheet(s ? 'Рассылка' : 'Новая рассылка', (body, close) => {
      const allDeps = state.me.org.departments;
      body.innerHTML = `<div class="form">
        <label class="field"><span>Название</span><input id="s-name" value="${esc(v.name)}" maxlength="60"></label>
        <div class="field-row">
          <label class="field"><span>Когда</span><select id="s-when">${Object.entries(M.when).map(([k, t]) => `<option value="${k}" ${v.when === k ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select></label>
          <label class="field" id="s-wd-box" ${v.when === 'weekly' ? '' : 'hidden'}><span>День</span><select id="s-wd">${DAYS.map((d, i) => `<option value="${i}" ${v.weekday === i ? 'selected' : ''}>${d}</option>`).join('')}</select></label>
          <label class="field"><span>Время</span><input id="s-time" type="time" value="${esc(v.time)}"></label>
        </div>
        <label class="field"><span>За какой период</span><select id="s-period">${Object.entries(M.periods).map(([k, t]) => `<option value="${k}" ${v.period === k ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select></label>
        <div class="field"><span>Что присылать</span><div class="chips">${Object.entries(M.parts).map(([k, t]) => `<label class="chip"><input type="checkbox" name="p" value="${k}" ${v.parts.includes(k) ? 'checked' : ''}><span>${esc(t)}</span></label>`).join('')}</div>
          ${tpls.length ? `<small class="hint">Шаблоны из конструктора — отдельными таблицами:</small><div class="chips">${tpls.map((t) => `<label class="chip"><input type="checkbox" name="p" value="tpl:${t.id}" ${v.parts.includes('tpl:' + t.id) ? 'checked' : ''}><span>📋 ${esc(t.name)}</span></label>`).join('')}</div>` : ''}</div>
        ${allDeps.length > 1 ? `<div class="field"><span>Рестораны</span><div class="chips">${allDeps.map((d) => `<label class="chip"><input type="checkbox" name="d" value="${esc(d)}" ${v.departments.includes(d) ? 'checked' : ''}><span>${esc(d)}</span></label>`).join('')}</div><small class="hint">Ничего не отмечено — вся сеть.</small></div>` : ''}
        <label class="check"><input type="checkbox" id="s-excel" ${v.excel ? 'checked' : ''}>Excel-файл к шаблонам</label>
        ${state.me.features.sheets ? `<label class="check"><input type="checkbox" id="s-sheets" ${v.sheets ? 'checked' : ''}>Выгружать шаблоны в Google Таблицу</label>` : ''}
        <label class="check"><input type="checkbox" id="s-on" ${v.enabled ? 'checked' : ''}>Включена</label>
        <div class="actions"><button class="btn primary" id="s-save">Сохранить</button>${s ? `<button class="btn" id="s-del">${icon('trash', 18)}Удалить</button>` : ''}</div></div>`;
      const when = $(body, '#s-when');
      when.addEventListener('change', () => {
        $(body, '#s-wd-box').hidden = when.value !== 'weekly';
        const per = $(body, '#s-period');
        per.value = { weekly: 'prev_week', monthly: 'prev_month' }[when.value] || 'yesterday';
      });
      $(body, '#s-save').addEventListener('click', async () => {
        const out = {
          name: $(body, '#s-name').value.trim(), when: when.value, weekday: +$(body, '#s-wd').value, time: $(body, '#s-time').value,
          period: $(body, '#s-period').value, parts: [...body.querySelectorAll('input[name=p]:checked')].map((i) => i.value),
          departments: [...body.querySelectorAll('input[name=d]:checked')].map((i) => i.value),
          excel: $(body, '#s-excel').checked, sheets: !!$(body, '#s-sheets')?.checked, enabled: $(body, '#s-on').checked,
        };
        if (!out.parts.length) { toast('Отметьте, что присылать'); return; }
        try {
          await api(s ? `/api/reports/subscriptions/${s.id}` : '/api/reports/subscriptions', out, { method: s ? 'PUT' : 'POST' });
          toast('Рассылка сохранена', 'success'); haptic('success'); close(); await load();
        } catch (e) { toast(e.message, 'error'); }
      });
      $(body, '#s-del')?.addEventListener('click', async () => {
        if (!confirm(`Удалить рассылку «${s.name}»?`)) return;
        try { await api(`/api/reports/subscriptions/${s.id}`, undefined, { method: 'DELETE' }); close(); toast('Удалена'); await load(); } catch (e) { toast(e.message, 'error'); }
      });
    });
  };

  await load();
}

function tzName(tz) {
  const by = { 'Asia/Almaty': 'по Алматы', 'Asia/Qostanay': 'по Костанаю', 'Asia/Aqtobe': 'по Актобе', 'Asia/Aqtau': 'по Актау',
    'Asia/Oral': 'по Уральску', 'Asia/Qyzylorda': 'по Кызылорде', 'Europe/Moscow': 'по Москве', 'Asia/Tashkent': 'по Ташкенту',
    'Asia/Bishkek': 'по Бишкеку', UTC: 'по UTC' }[tz];
  return by || `по часовому поясу ${tz}`;
}

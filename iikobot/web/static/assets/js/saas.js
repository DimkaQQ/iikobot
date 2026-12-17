// Режим сервиса: регистрация ресторана, подписка, настройки компании, панель владельца сервиса.
import { api, clearData, esc, haptic, icon, logout, mark, state, toast } from './core.js';

const $ = (root, sel) => root.querySelector(sel);
const money = (v) => `${Math.round(v || 0).toLocaleString('ru-RU')} ₸`;
const fmtDate = (s) => (s ? new Date(s + 'T00:00:00').toLocaleDateString('ru-RU', { day: 'numeric', month: 'long', year: 'numeric' }) : '—');
const lines = (v) => String(v || '').split('\n').map((x) => x.trim()).filter(Boolean);
const chips = (name, all, picked) => all.map((d) => `<label class="chip"><input type="checkbox" name="${name}" value="${esc(d)}" ${picked.includes(d) ? 'checked' : ''}><span>${esc(d)}</span></label>`).join('');
const picked = (root, name) => [...root.querySelectorAll(`input[name="${name}"]:checked`)].map((i) => i.value);
const busy = (b, text) => { b.disabled = true; b.dataset.label = b.innerHTML; b.innerHTML = `<span class="spin"></span>${text}`; };
const done = (b) => { b.disabled = false; if (b.dataset.label) b.innerHTML = b.dataset.label; };

function plansHTML(plans) {
  return `<div class="plans">${plans.filter((p) => p.price).map((p) => `<div class="plan-card">
    <b>${esc(p.title)}</b><span class="price">${money(p.price)}<small> / ресторан в месяц</small></span>
    <ul>${(p.features || []).map((f) => `<li>${esc(f)}</li>`).join('')}</ul></div>`).join('')}</div>`;
}

function shellBox(app, body) {
  app.innerHTML = `<main class="login"><div class="login-box wide"><span class="wordmark">${mark(32)}iikobot</span>${body}</div></main>`;
}

// ---------------------------------------------------------------- регистрация
export function onboarding(app, onDone) {
  const S = state.me.saas;
  const f = { name: '', contact: '', iiko_url: '', login: '', password: '', departments: [], found: null };
  let step = 1;
  const draw = () => {
    if (step === 1) {
      shellBox(app, `<h1>Подключите свой ресторан</h1>
        <p>Отчёты, аналитика и ассистент по вашим данным из iiko. ${S.trial_days} дней бесплатно, без карты.</p>
        <div class="form">
          <label class="field"><span>Название ресторана или сети</span><input id="name" maxlength="80" autocomplete="organization" placeholder="Например: Кафе «Ромашка»" value="${esc(f.name)}"></label>
          <label class="field"><span>Телефон или e-mail для связи</span><input id="contact" maxlength="120" autocomplete="tel" placeholder="+7 700 000 00 00" value="${esc(f.contact)}"></label>
          <button class="btn primary full" id="next">${icon('store', 18)}Подключить iiko</button>
          <button class="btn full" id="demo">Сначала посмотреть на демо-данных</button>
        </div>
        ${S.plans.length ? `<h2 class="section-title">Тарифы после пробного периода</h2>${plansHTML(S.plans)}` : ''}
        ${foot()}`);
      $(app, '#next').addEventListener('click', () => {
        f.name = $(app, '#name').value.trim(); f.contact = $(app, '#contact').value.trim();
        if (!f.name) return toast('Укажите название');
        if (!f.contact) return toast('Укажите телефон или e-mail — чтобы мы могли связаться по подписке');
        step = 2; draw();
      });
      $(app, '#demo').addEventListener('click', async (e) => { const B = e.currentTarget;
        busy(B, 'Создаю…');
        try {
          await api('/api/signup', { demo: true, name: $(app, '#name').value.trim() || 'Демо-ресторан', contact: $(app, '#contact').value.trim() });
          haptic('success'); onDone();
        } catch (er) { toast(er.message, 'error'); done(B); }
      });
    } else {
      shellBox(app, `<h1>Вход в iiko</h1>
        <p>Адрес сервера iiko и пользователь, под которым вы заходите в iikoOffice. Лучше создать отдельного пользователя с правом просмотра отчётов.</p>
        <div class="form">
          <label class="field"><span>Адрес сервера iiko</span><input id="url" inputmode="url" autocomplete="url" placeholder="https://ваш-ресторан.iiko.it" value="${esc(f.iiko_url)}"></label>
          <label class="field"><span>Логин</span><input id="login" autocomplete="username" value="${esc(f.login)}"></label>
          <label class="field"><span>Пароль</span><input id="password" type="password" autocomplete="current-password" value="${esc(f.password)}"></label>
          <button class="btn ${f.found ? '' : 'primary'} full" id="check">${icon('refresh', 18)}${f.found ? 'Проверить снова' : 'Проверить подключение'}</button>
          ${f.found ? `<div class="field"><span>Какие рестораны подключить</span><div class="chips">${chips('dep', f.found, f.departments)}</div></div>
            <button class="btn primary full" id="create">${icon('check', 18)}Готово — начать пробный период</button>` : ''}
          <button class="link-btn" id="back">← Назад</button>
        </div>
        <p class="hint">Пароль хранится на сервере в зашифрованном виде и используется только для чтения отчётов.</p>
        ${foot()}`);
      const read = () => { f.iiko_url = $(app, '#url').value.trim(); f.login = $(app, '#login').value.trim(); f.password = $(app, '#password').value; };
      $(app, '#back').addEventListener('click', () => { read(); step = 1; draw(); });
      $(app, '#check').addEventListener('click', async (e) => { const B = e.currentTarget;
        read();
        if (!f.iiko_url || !f.login || !f.password) return toast('Заполните адрес, логин и пароль');
        busy(B, 'Подключаюсь к iiko…');
        try {
          const r = await api('/api/signup/check', { iiko_url: f.iiko_url, login: f.login, password: f.password });
          f.iiko_url = r.iiko_url; f.found = r.departments;
          f.departments = r.departments.length === 1 ? [...r.departments] : f.departments.filter((d) => r.departments.includes(d));
          haptic('success'); draw();
        } catch (er) { toast(er.message, 'error'); done(B); }
      });
      $(app, '#create')?.addEventListener('click', async (e) => { const B = e.currentTarget;
        read(); f.departments = picked(app, 'dep');
        if (!f.departments.length) return toast('Выберите хотя бы один ресторан');
        busy(B, 'Создаю…');
        try {
          await api('/api/signup', { name: f.name, contact: f.contact, iiko_url: f.iiko_url, login: f.login, password: f.password, departments: f.departments });
          haptic('success'); onDone();
        } catch (er) { toast(er.message, 'error'); done(B); }
      });
    }
    bindFoot();
  };
  const foot = () => `<div class="actions" style="justify-content:space-between">
      <span class="hint">${esc(state.me.user.name)}${S.support ? ` · Вопросы: ${esc(S.support)}` : ''}</span>
      <span>${S.tenants.length ? '<button class="link-btn" id="cancel">К моей компании</button> · ' : ''}${S.super ? '<a class="link-btn" href="#/admin" id="to-admin">Панель сервиса</a> · ' : ''}<button class="link-btn" id="out">Выйти</button></span></div>`;
  const bindFoot = () => {
    $(app, '#out')?.addEventListener('click', () => logout());
    $(app, '#cancel')?.addEventListener('click', () => onDone());
    $(app, '#to-admin')?.addEventListener('click', (e) => { e.preventDefault(); adminStandalone(app, () => onboarding(app, onDone)); });
  };
  draw();
}

// ---------------------------------------------------------------- подписка закончилась
export function expiredScreen(app, onSwitch) {
  const S = state.me.saas, t = S.tenant;
  shellBox(app, `<h1>${t.status === 'suspended' ? 'Доступ приостановлен' : t.status === 'trial' ? 'Пробный период закончился' : 'Подписка закончилась'}</h1>
    <p>Компания «${esc(t.name)}». Данные и настройки сохранены — после продления всё заработает как раньше.</p>
    ${S.support ? `<div class="notice info"><span>Чтобы продлить, напишите нам: <b>${esc(S.support)}</b></span></div>` : ''}
    ${S.plans.length ? plansHTML(S.plans) : ''}
    ${S.tenants.length > 1 ? `<div class="field"><span>Другие компании</span><div class="chips">${S.tenants.filter((x) => x.id !== t.id).map((x) => `<button class="btn" data-sw="${esc(x.id)}">${esc(x.name)}</button>`).join('')}</div></div>` : ''}
    <div class="actions">${S.super ? '<button class="btn" id="to-admin">Панель сервиса</button>' : ''}<button class="btn" id="out">${icon('logout', 18)}Выйти</button></div>`);
  app.querySelectorAll('[data-sw]').forEach((b) => b.addEventListener('click', async () => { await switchTenant(b.dataset.sw); onSwitch(); }));
  $(app, '#out').addEventListener('click', () => logout());
  $(app, '#to-admin')?.addEventListener('click', () => adminStandalone(app, () => expiredScreen(app, onSwitch)));
}

export async function switchTenant(id) {
  await api('/api/tenants/switch', { id });
  clearData();
  for (const k of Object.keys(localStorage)) if (k.startsWith('iikobot.off') || k === 'iikobot.state' || k === 'iikobot.boot') localStorage.removeItem(k);
  for (const k of Object.keys(sessionStorage)) if (k.startsWith('iikobot.')) sessionStorage.removeItem(k);
  state.deps = null;
}

// полоска «пробный период: осталось N дней» над разделами
export function trialBanner() {
  const t = state.me?.saas?.tenant;
  if (!t || !t.active || t.days_left == null) return '';
  if (t.status === 'trial') return `<a class="trial-bar" href="#/subscription">${t.demo ? 'Демо-данные · ' : ''}Пробный период: ${t.days_left} ${days(t.days_left)}</a>`;
  if (t.days_left <= 5) return `<a class="trial-bar" href="#/subscription">Подписка заканчивается через ${t.days_left} ${days(t.days_left)}</a>`;
  return '';
}
function days(n) {
  const m10 = n % 10, m100 = n % 100;
  return m10 === 1 && m100 !== 11 ? 'день' : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? 'дня' : 'дней';
}

// ---------------------------------------------------------------- «Подписка»
export async function subscription(root) {
  const S = state.me.saas, t = S.tenant;
  root.innerHTML = `<header class="page-head"><h1>Подписка</h1><p class="finding">Компания «${esc(t.name)}»</p></header>
    <section class="panel">
      <div class="kv"><span>Тариф</span><b>${esc(t.plan_title)}</b></div>
      ${t.status !== 'trial' ? `<div class="kv"><span>Статус</span><b>${esc(t.status_title)}</b></div>` : ''}
      <div class="kv"><span>${t.status === 'trial' ? 'Пробный период до' : 'Оплачено до'}</span><b>${t.paid_until ? fmtDate(t.paid_until) : 'без срока'}</b></div>
      ${t.days_left != null ? `<div class="kv"><span>Осталось</span><b>${Math.max(0, t.days_left)} ${days(Math.max(0, t.days_left))}</b></div>` : ''}
      <div class="kv"><span>Ресторанов</span><b>${t.departments.length}</b></div>
    </section>
    ${S.support ? `<div class="notice info" style="margin-top:12px"><span>Оплата и продление — напишите нам: <b>${esc(S.support)}</b>. Укажите название компании.</span></div>` : ''}
    ${S.plans.length ? `<h2 class="section-title">Тарифы</h2>${plansHTML(S.plans)}<p class="hint" style="margin:8px 4px">Цена — за каждый подключённый ресторан в месяц.</p>` : ''}
    ${S.tenants.length > 1 ? `<h2 class="section-title">Мои компании</h2><div class="menu-list">${S.tenants.map((x) => `<button data-sw="${esc(x.id)}">${icon('store')}${esc(x.name)}${x.id === t.id ? `<span class="chev">${icon('check', 18)}</span>` : ''}</button>`).join('')}</div>` : ''}
    <div class="actions" style="margin-top:14px"><button class="btn" id="new-co">${icon('new', 18)}Подключить ещё одну компанию</button></div>`;
  root.querySelectorAll('[data-sw]').forEach((b) => b.addEventListener('click', async () => {
    if (b.dataset.sw === t.id) return;
    try { await switchTenant(b.dataset.sw); location.hash = '#/'; location.reload(); } catch (e) { toast(e.message, 'error'); }
  }));
  $(root, '#new-co').addEventListener('click', () => {
    state.me = { ...state.me, saas: { ...S, tenant: null } };
    window.dispatchEvent(new Event('iikobot:onboarding'));
  });
}

// ---------------------------------------------------------------- «Компания» (директор)
export async function company(root) {
  root.innerHTML = '<header class="page-head"><h1>Компания</h1><p class="finding">Загружаю…</p></header>';
  let C;
  try { C = await api('/api/tenant'); } catch (e) { root.innerHTML = `<header class="page-head"><h1>Компания</h1></header><p class="empty">${esc(e.message)}</p>`; return; }
  const t = C.tenant, st = C.settings;
  const months = (() => { const d = new Date(state.me.today + 'T00:00:00'); const a = []; for (let i = 0; i < 3; i++) { const x = new Date(d.getFullYear(), d.getMonth() + i, 1); a.push(`${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}`); } return a; })();
  const monthName = (m) => new Date(m + '-01T00:00:00').toLocaleDateString('ru-RU', { month: 'long', year: 'numeric' });
  root.innerHTML = `<header class="page-head"><h1>Компания</h1><p class="finding">Настройки видит и меняет только директор.</p></header>
    <section class="panel form">
      <div class="panel-head"><h2>Основное</h2></div>
      <label class="field"><span>Название</span><input id="c-name" maxlength="80" value="${esc(t.name)}"></label>
      <label class="field"><span>Контакт для связи</span><input id="c-contact" maxlength="120" value="${esc(t.contact || '')}"></label>
      <div class="field"><span>Рестораны</span><div class="chips">${chips('c-dep', C.available_departments, t.departments)}</div></div>
      <div class="field-row">
        <label class="field"><span>Валюта</span><input id="c-cur" maxlength="5" value="${esc(st.currency)}"></label>
        <label class="field"><span>Кухня / бар — по</span><select id="c-kb"><option value="DishCategory" ${st.kitchen_bar_field === 'DishCategory' ? 'selected' : ''}>категории блюда</option><option value="CookingPlaceType" ${st.kitchen_bar_field === 'CookingPlaceType' ? 'selected' : ''}>месту приготовления</option></select></label>
      </div>
    </section>
    <section class="panel form">
      <div class="panel-head"><h2>Планы выручки</h2><span class="meta">${esc(st.currency || '₸')} в месяц</span></div>
      ${months.map((m) => `<div class="field"><span>${esc(monthName(m))}</span><div class="field-row">${t.departments.map((d) => `<label class="field"><span style="font-weight:400">${esc(d)}</span><input type="number" min="0" step="1000" inputmode="numeric" data-plan="${m}" data-dep="${esc(d)}" value="${st.plans?.[m]?.[d] ?? ''}"></label>`).join('')}</div></div>`).join('')}
      <p class="hint">Нужен для прогноза месяца и «план/факт» в ежедневном отчёте.</p>
    </section>
    <section class="panel form">
      <div class="panel-head"><h2>Допродажи и меню</h2></div>
      <label class="field"><span>Группы допродаж (по одной в строке)</span><textarea id="c-ug" rows="3" placeholder="Десерты&#10;Напитки">${esc((st.upsell_groups || []).join('\n'))}</textarea></label>
      <label class="field"><span>Отдельные блюда допродаж</span><textarea id="c-ud" rows="3">${esc((st.upsell_dishes || []).join('\n'))}</textarea></label>
      <label class="field"><span>Группы сетов / комбо</span><textarea id="c-sg" rows="2">${esc((st.set_groups || []).join('\n'))}</textarea></label>
      <label class="field"><span>Короткие названия ресторанов (Название в iiko = Как показывать)</span><textarea id="c-al" rows="2" placeholder="PLV 1 - Bogenbai Batyr = Богенбай">${esc(Object.entries(st.aliases || {}).map(([k, v]) => `${k} = ${v}`).join('\n'))}</textarea></label>
      <div class="field-row">
        <label class="field"><span>ABC: граница A, %</span><input id="c-a" type="number" min="1" max="99" value="${st.abc_a}"></label>
        <label class="field"><span>ABC: граница B, %</span><input id="c-b" type="number" min="2" max="100" value="${st.abc_b}"></label>
      </div>
    </section>
    <div class="actions" style="margin:12px 0"><button class="btn primary" id="c-save">${icon('check', 18)}Сохранить</button></div>
    ${t.demo ? '<p class="notice"><span>Это демо-компания. Чтобы подключить свой iiko, создайте новую компанию в разделе «Подписка».</span></p>' : `
    <section class="panel form">
      <div class="panel-head"><h2>Подключение к iiko</h2></div>
      <label class="field"><span>Адрес сервера</span><input id="i-url" inputmode="url" value="${esc(t.iiko_url || '')}"></label>
      <label class="field"><span>Логин</span><input id="i-login" autocomplete="off" value="${esc(t.iiko_login || '')}"></label>
      <label class="field"><span>Новый пароль</span><input id="i-pass" type="password" autocomplete="new-password" placeholder="Оставьте пустым, чтобы не менять"></label>
      <div class="actions"><button class="btn" id="i-save">${icon('refresh', 18)}Проверить и сохранить</button></div>
    </section>`}`;
  $(root, '#c-save').addEventListener('click', async (e) => { const B = e.currentTarget;
    const plans = { ...(st.plans || {}) };
    for (const m of months) {
      const per = {};
      root.querySelectorAll(`[data-plan="${m}"]`).forEach((i) => { if (i.value !== '') per[i.dataset.dep] = Number(i.value); });
      if (Object.keys(per).length) plans[m] = per; else delete plans[m];
    }
    const aliases = {};
    for (const l of lines($(root, '#c-al').value)) { const [k, ...v] = l.split('='); if (k && v.length) aliases[k.trim()] = v.join('=').trim(); }
    busy(B, 'Сохраняю…');
    try {
      await api('/api/tenant', {
        name: $(root, '#c-name').value, contact: $(root, '#c-contact').value, departments: picked(root, 'c-dep'),
        settings: { currency: $(root, '#c-cur').value, kitchen_bar_field: $(root, '#c-kb').value, plans, aliases,
          upsell_groups: lines($(root, '#c-ug').value), upsell_dishes: lines($(root, '#c-ud').value), set_groups: lines($(root, '#c-sg').value),
          abc_a: Number($(root, '#c-a').value), abc_b: Number($(root, '#c-b').value) },
      });
      clearData(); state.me = await api('/api/me'); haptic('success'); toast('Сохранено', 'success');
    } catch (er) { toast(er.message, 'error'); }
    done(B);
  });
  $(root, '#i-save')?.addEventListener('click', async (e) => { const B = e.currentTarget;
    busy(B, 'Подключаюсь к iiko…');
    try {
      await api('/api/tenant/iiko', { iiko_url: $(root, '#i-url').value, login: $(root, '#i-login').value, password: $(root, '#i-pass').value });
      clearData(); haptic('success'); toast('Подключение сохранено', 'success'); $(root, '#i-pass').value = '';
    } catch (er) { toast(er.message, 'error'); }
    done(B);
  });
}

// ---------------------------------------------------------------- панель владельца сервиса
function adminStandalone(app, back) {
  app.innerHTML = `<main class="view admin-page" id="adm"></main>`;
  admin($(app, '#adm'), back);
}

export async function admin(root, back) {
  root.innerHTML = '<header class="page-head"><h1>Клиенты сервиса</h1><p class="finding">Загружаю…</p></header>';
  let A, open = null;
  const load = async () => { A = await api('/api/admin/tenants'); };
  try { await load(); } catch (e) { root.innerHTML = `<header class="page-head"><h1>Клиенты сервиса</h1></header><p class="empty">${esc(e.message)}</p>`; return; }
  const draw = () => {
    const s = A.summary;
    root.innerHTML = `<header class="page-head"><div class="title-row"><h1>Клиенты сервиса</h1>${back ? '<button class="link-btn" id="adm-back">← Назад</button>' : ''}</div>
      <p class="finding">Оплату пока принимаете сами — здесь продлеваете подписку и меняете тариф.</p></header>
      <div class="tiles">
        <div class="tile"><span>Компаний</span><b>${s['всего']}</b></div>
        <div class="tile"><span>Платящих</span><b>${s['платящих']}</b></div>
        <div class="tile"><span>На пробном</span><b>${s['на_пробном']}</b></div>
        <div class="tile"><span>В месяц</span><b>${money(s['выручка_в_месяц'])}</b></div>
        <div class="tile"><span>ИИ за 30 дней</span><b>$${s['ии_usd_30д']}</b></div>
      </div>
      <div class="people">${A.tenants.map((t) => card(t)).join('') || '<p class="empty">Пока никто не зарегистрировался.</p>'}</div>`;
    bind();
  };
  const card = (t) => `<div class="person tenant ${open === t.id ? 'editing' : ''}" data-id="${esc(t.id)}">
    <div class="who"><b>${esc(t.name)}${t.demo ? ' · демо' : ''}</b>
      <span class="${t.active ? '' : 'neg'}">${esc(t.status_title)}${t.plan !== 'trial' ? ' · ' + esc(t.plan_title) : ''} · ${t.paid_until ? 'до ' + fmtDate(t.paid_until) : 'без срока'}${t.days_left != null && t.active ? ` (${t.days_left} ${days(t.days_left)})` : ''}</span>
      <span>${t.restaurants} рест. · ${t.members} чел. · ${t.price_month ? money(t.price_month) + '/мес' : 'бесплатно'} · ИИ $${t.ai_usd_30d}${t.last_activity ? ' · был ' + new Date(t.last_activity * 1000).toLocaleDateString('ru-RU') : ''}</span>
      ${open === t.id ? `<span>Контакт: ${esc(t.contact || '—')} · Telegram id владельца: ${t.owner} · id ${esc(t.id)}</span>
        <span>${esc(t.departments.join(', '))}${t.iiko_url ? ' · ' + esc(t.iiko_url) : ''}</span>` : ''}
    </div>
    ${open === t.id ? `<div class="form adm-edit">
      <div class="actions"><button class="btn primary" data-act="extend" data-days="30">+30 дней</button><button class="btn" data-act="extend" data-days="90">+90</button><button class="btn" data-act="extend" data-days="365">+год</button></div>
      <div class="field-row">
        <label class="field"><span>Оплачено до</span><input type="date" class="a-date" value="${esc(t.paid_until)}"></label>
        <label class="field"><span>Тариф</span><select class="a-plan">${Object.entries(A.plans).map(([k, v]) => `<option value="${esc(k)}" ${k === t.plan ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select></label>
        <label class="field"><span>Статус</span><select class="a-status">${['trial', 'active', 'suspended'].map((k) => `<option value="${k}" ${k === t.status ? 'selected' : ''}>${esc(A.statuses[k])}</option>`).join('')}</select></label>
      </div>
      <label class="field"><span>Заметка</span><input class="a-note" maxlength="500" value="${esc(t.note || '')}" placeholder="Например: оплатил наличными 15.12"></label>
      <div class="actions"><button class="btn primary" data-save>Сохранить</button><button class="btn" data-close>Закрыть</button><button class="btn danger" data-act="delete">${icon('trash', 18)}Удалить</button></div>
    </div>` : '<button class="link-btn" data-open>Управлять</button>'}</div>`;
  const act = async (id, body) => {
    try { await api(`/api/admin/tenants/${encodeURIComponent(id)}`, body); await load(); haptic('success'); toast('Готово', 'success'); draw(); }
    catch (e) { toast(e.message, 'error'); }
  };
  const bind = () => {
    $(root, '#adm-back')?.addEventListener('click', () => back());
    root.querySelectorAll('[data-open]').forEach((b) => b.addEventListener('click', () => { open = b.closest('[data-id]').dataset.id; draw(); }));
    const ed = root.querySelector('.tenant.editing');
    if (!ed) return;
    const id = ed.dataset.id, t = A.tenants.find((x) => x.id === id);
    ed.querySelector('[data-close]').addEventListener('click', () => { open = null; draw(); });
    ed.querySelectorAll('[data-act="extend"]').forEach((b) => b.addEventListener('click', () => act(id, { action: 'extend', days: +b.dataset.days })));
    ed.querySelector('[data-act="delete"]').addEventListener('click', () => {
      if (confirm(`Удалить компанию «${t.name}»? Люди потеряют доступ. Данные на сервере останутся.`)) { open = null; act(id, { action: 'delete' }); }
    });
    ed.querySelector('[data-save]').addEventListener('click', async () => {
      const steps = [];
      const plan = ed.querySelector('.a-plan').value, status = ed.querySelector('.a-status').value;
      const until = ed.querySelector('.a-date').value, note = ed.querySelector('.a-note').value;
      if (plan !== t.plan) steps.push({ action: 'plan', plan });
      if (status !== t.status) steps.push({ action: 'status', status });
      if (until && until !== t.paid_until) steps.push({ action: 'paid_until', date: until });
      if (note !== (t.note || '')) steps.push({ action: 'note', note });
      try { for (const b of steps) await api(`/api/admin/tenants/${encodeURIComponent(id)}`, b); await load(); toast('Сохранено', 'success'); draw(); }
      catch (e) { toast(e.message, 'error'); }
    });
  };
  draw();
}

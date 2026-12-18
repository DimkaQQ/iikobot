// Оболочка: вход, навигация, период и рестораны, установка PWA.
import {
  PRESETS, allDeps, api, backButton, clearData, deps, esc, fmtRange, haptic, icon, inTelegram, initTelegram,
  logout, mark, openLink, parseISO, persist, range, scopeLabel, setToken, sheet, shown, src, state, tg, toast,
} from './core.js';
import * as V from './views.js';
import { access } from './access.js';
import { admin, company, expiredScreen, firstSteps, onboarding, subscription, trialBanner } from './saas.js';

const app = document.getElementById('app');

// разделы: [заголовок, иконка, вид, нужен период, что внутри — подсказка в меню]
const ROUTES = {
  overview: ['Сводка', 'home', V.overview, true, 'Главные цифры и что требует внимания'],
  sales: ['Продажи', 'chart', V.sales, true, 'Блюда, группы, дни, часы и оплаты'],
  menu: ['Меню', 'menu', V.menu, true, 'ABC-анализ, фудкост и прибыль блюд'],
  waiters: ['Официанты', 'users', V.waiters, true, 'Рейтинг, средний чек и допродажи'],
  shifts: ['Явки', 'clock', V.shifts, true, 'Кто и сколько часов работал'],
  deleted: ['Удаления', 'trash', V.deleted, true, 'Что удалили из заказов и кто'],
  cash: ['Касса', 'cash', V.cash, true, 'Кассовые смены и расхождения'],
  stock: ['Склад', 'box', V.stock, false, 'Остатки и минусы на складах'],
  staff: ['Сотрудники', 'users', V.staff, false, 'Команда из iiko: должности и ставки'],
  reports: ['Отчёты', 'doc', V.reports, true, 'Готовые отчёты, конструктор и рассылка'],
  assistant: ['Ассистент', 'spark', V.assistant, false, 'Спросите текстом или голосом'],
  more: ['Ещё', 'more', V.more, false, ''],
  access: ['Доступ', 'shield', access, false, 'Кто видит данные: директор и управляющие'],
  company: ['Компания', 'gear', company, false, 'Рестораны, планы и допродажи'],
  subscription: ['Подписка', 'card', subscription, false, 'Тариф, срок и мои компании'],
  admin: ['Клиенты сервиса', 'briefcase', admin, false, 'Все компании, продление и тарифы'],
};
const TABS = [['overview', 'Сводка', 'home'], ['sales', 'Аналитика', 'chart'], ['assistant', 'Ассистент', 'spark'], ['reports', 'Отчёты', 'doc'], ['more', 'Ещё', 'more']];
const ANALYTICS = ['sales', 'menu', 'waiters', 'shifts', 'deleted'];
const MORE = ['more', 'cash', 'stock', 'staff', 'access', 'company', 'subscription', 'admin'];
const NO_SCOPE = ['assistant', 'more', 'access', 'company', 'subscription', 'admin'];
const ROOT_TABS = ['overview', 'sales', 'assistant', 'reports', 'more'];
const NAV = [
  ['Ресторан', ['overview', 'sales', 'menu', 'waiters', 'shifts', 'deleted']],
  ['Деньги и склад', ['cash', 'stock', 'staff']],
  ['Работа', ['reports', 'assistant']],
];
// «Управление» — только то, что этому человеку доступно
function manageItems(me) {
  return [me.user.admin && 'access', me.saas?.director && 'company', me.saas && 'subscription', me.saas?.super && 'admin'].filter(Boolean);
}
const initials = (n) => String(n || '?').split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join('').toUpperCase();

function route() {
  const h = location.hash.replace(/^#\/?/, '');
  const [name, qs] = h.split('?');
  return { name: ROUTES[name] && shown(name) ? name : 'overview', q: new URLSearchParams(qs || '') };
}

// ---------------------------------------------------------------- вход
async function boot() {
  initTelegram(() => history.length > 1 ? history.back() : (location.hash = '#/'));
  // без сети: открываем с сохранённым профилем — экраны покажут последние данные с пометкой «нет связи»
  const saved = (() => { try { return JSON.parse(localStorage.getItem('iikobot.boot') || 'null'); } catch { return null; } })();
  try { state.config = await api('/api/config'); } catch (e) {
    if (e.status === 0 && saved && state.token) { state.config = saved.config; state.me = saved.me; toast('Нет связи — показываю сохранённые данные'); shell(); return; }
    return offline(e.message);
  }
  if (inTelegram && !state.token) {
    try { const r = await api('/api/auth/telegram', { init_data: tg.initData }); setToken(r.token); }
    catch (e) { app.innerHTML = loginShell(`<p>${esc(e.message)}</p>`); return; }
  }
  if (!state.token) return login();
  try { state.me = await api('/api/me'); } catch (e) {
    if (e.status === 401 || e.status === 403) return login(e.status === 403 ? e.message : '');
    if (e.status === 0 && saved) { state.me = saved.me; toast('Нет связи — показываю сохранённые данные'); shell(); return; }
    return offline(e.message);
  }
  const S = state.me.saas;
  if (S && !S.tenant) return onboarding(app, restart);          // сервис: компании ещё нет — регистрация
  if (S && !S.tenant.active) return expiredScreen(app, restart); // подписка закончилась
  try { localStorage.setItem('iikobot.boot', JSON.stringify({ config: state.config, me: state.me })); } catch { /* */ }
  shell();
}
function restart() { clearData(); state.deps = null; location.hash = '#/'; boot(); }
window.addEventListener('iikobot:onboarding', () => onboarding(app, restart));
// сервер ответил «подписка закончилась» / «нет компании» посреди работы — перерисовать с начала
window.addEventListener('iikobot:tenant', () => boot());
function offline(msg) {
  app.innerHTML = loginShell(`<p class="error">Сервер недоступен: ${esc(msg)}</p><button class="btn primary block" id="retry">${icon('refresh', 18)}Повторить</button>`);
  document.getElementById('retry').addEventListener('click', () => boot());
  window.addEventListener('online', () => boot(), { once: true });
}
window.addEventListener('iikobot:logout', () => { state.me = null; login(); });

function loginShell(body) {
  return `<main class="login"><div class="login-box"><span class="wordmark">${mark(32)}iikobot</span>${body}</div></main>`;
}

function login(msg = '') {
  backButton(false);
  const c = state.config || {};
  app.innerHTML = loginShell(`
    <h1>Цифры ресторана из iiko — в одном месте</h1>
    <p>Сводка, продажи, команда, касса и склад. Отчёты в Excel и Google Таблицы. Ассистент, которому можно сказать голосом.</p>
    ${c.saas ? '<p>Войдите через Telegram и подключите свой iiko или Poster — это займёт пару минут. Первые две недели бесплатно.</p>' : ''}
    ${msg ? `<div class="notice">${esc(msg)}</div>` : ''}
    <div class="actions" style="display:grid;gap:10px">
      ${c.bot ? `<button class="btn primary block" id="tg">${icon('plane', 18)}Войти через Telegram</button>` : ''}
      ${c.dev_login ? `<button class="btn block" id="dev">Демо-вход</button>` : ''}
    </div>
    <p class="hint" id="hint">${c.bot ? 'Откроется бот — нажмите «Start», и вход подтвердится здесь.' + (c.saas ? ' Нет аккаунта — он создастся сам.' : '') : c.dev_login ? 'Бот не запущен: доступен демо-вход.' : 'Откройте приложение из бота кнопкой «Приложение» или командой /app.'}</p>
    ${c.demo ? '<p class="demo-badge" style="justify-self:start">Демо-режим: данные выдуманные</p>' : ''}`);
  document.getElementById('dev')?.addEventListener('click', async () => {
    try { const r = await api('/api/auth/dev', {}); setToken(r.token); boot(); } catch (e) { toast(e.message, 'error'); }
  });
  document.getElementById('tg')?.addEventListener('click', async (ev) => {
    const b = ev.currentTarget;
    let link;
    try { link = await api('/api/auth/link', {}); } catch (e) { toast(e.message, 'error'); return; }
    openLink(link.url);
    b.disabled = true; b.innerHTML = '<span class="spin"></span>Жду подтверждения в Telegram…';
    document.getElementById('hint').innerHTML = `Не открылось? <a href="${esc(link.url)}" target="_blank" rel="noopener">Откройте бота по ссылке</a> и нажмите «Start».`;
    const t0 = Date.now();
    const poll = async () => {
      if (Date.now() - t0 > 600000) { b.disabled = false; b.textContent = 'Войти через Telegram'; return; }
      try {
        const r = await api('/api/auth/link/' + link.code);
        if (r.status === 'ok') { setToken(r.token); haptic('success'); boot(); return; }
        if (r.status === 'denied') { login('Вход не подтверждён: в боте нажали «Нет» или у этого аккаунта нет доступа. Если доступа нет — попросите директора прислать приглашение.'); return; }
        if (r.status === 'expired') { login('Ссылка устарела — попробуйте ещё раз.'); return; }
      } catch { /* сеть — пробуем дальше */ }
      setTimeout(poll, 2000);
    };
    poll();
  });
}

// ---------------------------------------------------------------- оболочка
function shell() {
  const me = state.me;
  const navLink = (k) => `<a class="nav" href="#/${k}" data-r="${k}" title="${esc(ROUTES[k][4])}">${icon(ROUTES[k][1], 18)}${ROUTES[k][0]}</a>`;
  const groups = [...NAV.map(([g, ks]) => [g, ks.filter(shown)]).filter(([, ks]) => ks.length), ...(manageItems(me).length ? [['Управление', manageItems(me)]] : [])];
  const company = me.saas?.tenant?.name || me.org.chain || me.org.restaurant || '';
  app.innerHTML = `
    <div class="shell">
      <aside class="sidebar" aria-label="Разделы">
        <a class="wordmark" href="#/">${mark(28)}iikobot</a>
        ${groups.map(([g, items]) => `<div class="group">${g}</div>${items.map(navLink).join('')}`).join('')}
        <button class="account" id="account" aria-haspopup="dialog">
          <span class="avatar" aria-hidden="true">${esc(initials(me.user.name))}</span>
          <span class="who"><b>${esc(me.user.name)}</b><small>${esc(company || me.user.role_title || '')}</small></span>${icon('down', 16)}
        </button>
      </aside>
      <div class="main">
        <div class="topbar">
          <a class="mark" href="#/" aria-label="На главную">${mark(28)}</a>
          <button class="chip-select" id="scope" aria-haspopup="dialog">${icon('store', 18)}<span id="scope-label"></span>${icon('down', 16)}</button>
          <button class="chip-select period-chip" id="period-btn" aria-haspopup="dialog">${icon('calendar', 18)}<span id="period-label"></span>${icon('down', 16)}</button>
          <span class="spacer"></span>
          ${me.demo && !me.saas ? '<span class="demo-badge">Демо</span>' : ''}
          <button class="icon-btn" id="reload" aria-label="Обновить данные" title="Обновить данные из ${src()}">${icon('refresh', 20)}</button>
        </div>
        <div id="banner"></div>
        <div id="period"></div>
        <main id="view"></main>
      </div>
      <nav class="tabbar" aria-label="Разделы">${TABS.map(([k, t, i]) => `<a href="#/${k}" data-t="${k}"><span class="tab-ico">${icon(i, 22)}</span><span>${t}</span></a>`).join('')}</nav>
    </div>`;
  document.getElementById('scope').addEventListener('click', openScope);
  document.getElementById('period-btn').addEventListener('click', openPeriod);
  document.getElementById('account').addEventListener('click', openAccount);
  document.getElementById('reload').addEventListener('click', () => { clearData(); haptic('light'); toast(`Загружаю свежие данные из ${src()}`); render(); });
  render();
}

function openAccount() {
  const me = state.me;
  sheet('Профиль', (body, close) => {
    const t = me.saas?.tenant;
    body.innerHTML = `<div class="account-head"><span class="avatar lg">${esc(initials(me.user.name))}</span><div><b>${esc(me.user.name)}</b><small>${esc(me.user.role_title || '')}${t ? ' · ' + esc(t.name) : ''}</small></div></div>
      <div class="menu-list">${manageItems(me).map((k) => `<a href="#/${k}">${icon(ROUTES[k][1])}<span>${ROUTES[k][0]}<small>${esc(ROUTES[k][4])}</small></span><span class="chev">${icon('chevron', 18)}</span></a>`).join('')}
        <button id="acc-out">${icon('logout')}<span>Выйти</span></button></div>`;
    body.querySelectorAll('a').forEach((a) => a.addEventListener('click', () => close()));
    body.querySelector('#acc-out').addEventListener('click', () => { close(); logout(); });
  });
}

let cleanup = null;
async function render() {
  if (!state.me || !document.getElementById('view')) return;   // регистрация / «подписка закончилась» — без оболочки
  const { name, q } = route();
  const [title, , view, needsPeriod] = ROUTES[name];
  document.title = `${title} — iikobot`;
  document.querySelectorAll('[data-r]').forEach((a) => (a.dataset.r === name ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current')));
  const tab = ANALYTICS.includes(name) ? 'sales' : MORE.includes(name) ? 'more' : name;
  document.querySelectorAll('[data-t]').forEach((a) => (a.dataset.t === tab ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current')));
  backButton(!ROOT_TABS.includes(name));
  document.getElementById('scope-label').textContent = scopeLabel();
  // на «Ассистенте», «Ещё» и в настройках выбор ресторана ни на что не влияет — не показываем
  document.getElementById('scope').hidden = NO_SCOPE.includes(name) || (allDeps().length < 2 && name !== 'overview' && !needsPeriod);
  document.getElementById('period-btn').hidden = !needsPeriod;
  document.getElementById('period-label').textContent = periodLabel();
  // «пробный период: N дней» — на сводке и в подписке, чтобы не занимать место на каждом экране
  document.getElementById('banner').innerHTML = ['overview', 'subscription'].includes(name) ? trialBanner() : '';
  periodBar(needsPeriod);
  if (typeof cleanup === 'function') cleanup();
  const el = document.getElementById('view');
  el.className = 'view'; void el.offsetWidth;
  try { cleanup = await view(el, q, ctx); } catch (e) { console.error(e); el.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
  if (name === 'overview' && state.me.saas?.director) firstSteps(el);
}
window.addEventListener('hashchange', () => { window.scrollTo(0, 0); render(); });

function periodBar(show) {
  const el = document.getElementById('period');
  if (!show) { el.innerHTML = ''; return; }
  const p = state.period, r = range(), today = range({ preset: 'today' }).to;
  el.innerHTML = `<div class="period"><div class="seg" role="group" aria-label="Период">${PRESETS.map(([k, t]) => `<button data-p="${k}" aria-pressed="${p.preset === k}">${t}</button>`).join('')}</div>
    ${p.preset === 'custom' ? `<div class="date-inputs"><input type="date" id="d1" value="${r.from}" max="${today}" aria-label="С"> – <input type="date" id="d2" value="${r.to}" max="${today}" aria-label="По"></div>` : `<span class="period-dates">${esc(fmtRange(r))}</span>`}</div>`;
  el.querySelector('[aria-pressed="true"]')?.scrollIntoView({ inline: 'center', block: 'nearest' });
  el.querySelectorAll('[data-p]').forEach((b) => b.addEventListener('click', () => {
    const k = b.dataset.p;
    if (k === 'custom') { const cr = range(); state.period = { preset: 'custom', from: cr.from, to: cr.to }; }
    else state.period = { preset: k };
    persist(); haptic('select'); render();
  }));
  const apply = () => {
    const a = document.getElementById('d1').value, b = document.getElementById('d2').value;
    const back = (msg) => { toast(msg); document.getElementById('d1').value = r.from; document.getElementById('d2').value = r.to; };
    if (!a || !b) return;
    if (b > today || a > today) return back('Будущие даты выбрать нельзя — данных ещё нет');
    if (parseISO(a) > parseISO(b)) return back('Начало периода позже конца');
    if ((parseISO(b) - parseISO(a)) / 864e5 > 366) return back('Период больше года — выберите короче');
    state.period = { preset: 'custom', from: a, to: b }; persist(); render();
  };
  el.querySelector('#d1')?.addEventListener('change', apply);
  el.querySelector('#d2')?.addEventListener('change', apply);
}

function periodLabel() {
  const p = state.period;
  return p.preset === 'custom' ? fmtRange(range()) : (PRESETS.find(([k]) => k === p.preset) || [, '7 дней'])[1];
}

function openPeriod() {
  sheet('Период', (body, close) => {
    const p = state.period, r = range(), today = range({ preset: 'today' }).to;
    body.innerHTML = PRESETS.filter(([k]) => k !== 'custom').map(([k, t]) => `<button class="opt" data-p="${k}"><span>${t}<small>${esc(fmtRange(range({ preset: k })))}</small></span>${p.preset === k ? `<span class="tick">${icon('check', 20)}</span>` : ''}</button>`).join('')
      + `<div class="custom-period"><b>Свои даты</b><div class="date-inputs"><input type="date" id="pd1" value="${r.from}" max="${today}" aria-label="С"> – <input type="date" id="pd2" value="${r.to}" max="${today}" aria-label="По"></div>
         <button class="btn primary full" id="pd-ok">Показать</button></div>`;
    body.querySelectorAll('[data-p]').forEach((b) => b.addEventListener('click', () => { state.period = { preset: b.dataset.p }; persist(); haptic('select'); close(); render(); }));
    body.querySelector('#pd-ok').addEventListener('click', () => {
      const a = body.querySelector('#pd1').value, b = body.querySelector('#pd2').value;
      if (!a || !b) return toast('Выберите обе даты');
      if (a > today || b > today) return toast('Будущие даты выбрать нельзя — данных ещё нет');
      if (parseISO(a) > parseISO(b)) return toast('Начало периода позже конца');
      if ((parseISO(b) - parseISO(a)) / 864e5 > 366) return toast('Период больше года — выберите короче');
      state.period = { preset: 'custom', from: a, to: b }; persist(); haptic('select'); close(); render();
    });
  });
}

function openScope() {
  const all = allDeps(), cur = deps();
  sheet('Рестораны', (body, close) => {
    const opts = [];
    if (all.length > 1) opts.push([all, state.me.org.chain || 'Вся сеть', all.join(', ')]);
    for (const d of all) opts.push([[d], d, d === state.me.org.restaurant ? 'Мой ресторан' : '']);
    body.innerHTML = opts.map(([v, t, s], i) => `<button class="opt" data-i="${i}"><span>${esc(t)}${s ? `<small>${esc(s)}</small>` : ''}</span>${JSON.stringify(v) === JSON.stringify(cur) ? `<span class="tick">${icon('check', 20)}</span>` : ''}</button>`).join('')
      + '<p class="hint" style="font-size:13px;color:var(--muted);margin-top:10px">Здесь только рестораны, к которым у вас есть доступ.</p>';
    body.querySelectorAll('.opt').forEach((b) => b.addEventListener('click', () => { state.deps = opts[+b.dataset.i][0]; persist(); haptic('select'); close(); render(); }));
  });
}

// ---------------------------------------------------------------- PWA
let installEvt = null;
window.addEventListener('beforeinstallprompt', (e) => { e.preventDefault(); installEvt = e; });
const isStandalone = () => matchMedia('(display-mode: standalone)').matches || navigator.standalone;
const ctx = {
  canInstall: () => !!installEvt && !isStandalone(),
  iosHint: () => /iphone|ipad/i.test(navigator.userAgent) && !isStandalone() && !inTelegram,
  install: async () => { if (!installEvt) return; installEvt.prompt(); await installEvt.userChoice; installEvt = null; render(); },
  refresh: () => { clearData(); },
  logout: () => { logout(); },
};
if ('serviceWorker' in navigator && !inTelegram && (location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1')) {
  navigator.serviceWorker.register('/sw.js').catch(() => { /* без офлайна */ });
}

boot();

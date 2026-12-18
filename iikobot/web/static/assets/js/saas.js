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
  const f = { name: '', contact: '', system: 'iiko', iiko_url: '', login: '', password: '', token: '', departments: [], found: null };
  let step = 1;
  const draw = () => {
    if (step === 1) {
      shellBox(app, `<p class="stepper"><span class="on"></span><span></span> Шаг 1 из 2: о компании</p><h1>Подключите свой ресторан</h1>
        <p>Отчёты, аналитика и ассистент по вашим данным из iiko или Poster. ${S.trial_days} дней бесплатно, без карты.</p>
        <div class="form">
          <label class="field"><span>Название ресторана или сети</span><input id="name" maxlength="80" autocomplete="organization" placeholder="Как вас знают гости" value="${esc(f.name)}"></label>
          <label class="field"><span>Телефон или e-mail для связи</span><input id="contact" maxlength="120" autocomplete="tel" placeholder="+7 700 000 00 00" value="${esc(f.contact)}"></label>
          <button class="btn primary full" id="next">${icon('store', 18)}Подключить кассу</button>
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
      const poster = f.system === 'poster';
      const sysSeg = `<div class="field"><span>Какая у вас касса</span><div class="seg seg-wide" role="radiogroup" aria-label="Касса">${[['iiko', 'iiko'], ['poster', 'Poster']].map(([k, t]) => `<button type="button" role="radio" data-sys="${k}" aria-checked="${f.system === k}" class="${f.system === k ? 'on' : ''}">${t}</button>`).join('')}</div></div>`;
      const fields = poster ? `
          <label class="field"><span>Токен Poster</span><input id="token" autocomplete="off" spellcheck="false" placeholder="123456:abcdef…" value="${esc(f.token)}">
            <small class="hint">Где взять: в админ-панели Poster откройте «Доступ» → «Интеграции» → «Личная интеграция» и скопируйте токен. Зайти должен владелец аккаунта.</small></label>` : `
          <label class="field"><span>Адрес сервера iiko</span><input id="url" inputmode="url" autocomplete="url" spellcheck="false" placeholder="https://название.iiko.it" value="${esc(f.iiko_url)}">
            <small class="hint">Где посмотреть: в iikoOffice на экране входа, поле «Сервер». Бывает вида название.iiko.it или адрес с портом, например 85.12.34.56:8080.</small></label>
          <label class="field"><span>Логин iikoOffice</span><input id="login" autocomplete="username" spellcheck="false" value="${esc(f.login)}"></label>
          <label class="field"><span>Пароль</span><input id="password" type="password" autocomplete="current-password" value="${esc(f.password)}"></label>`;
      shellBox(app, `<p class="stepper"><span class="on"></span><span class="on"></span> Шаг 2 из 2: подключение кассы</p><h1>${poster ? 'Подключение Poster' : 'Вход в iiko'}</h1>
        <p>${poster ? 'Нужен только токен доступа: по нему мы читаем продажи, меню и сотрудников. Менять что-то в Poster бот не будет.' : 'Те же данные, что при входе в iikoOffice. Лучше завести отдельного пользователя с правом смотреть отчёты.'}</p>
        <div class="form">
          ${sysSeg}${fields}
          <button class="btn ${f.found ? '' : 'primary'} full" id="check">${icon('refresh', 18)}${f.found ? 'Проверить снова' : 'Проверить подключение'}</button>
          ${f.found ? `<div class="field"><span>Какие ${poster ? 'заведения' : 'рестораны'} подключить</span><div class="chips">${chips('dep', f.found, f.departments)}</div></div>
            <button class="btn primary full" id="create">${icon('check', 18)}Готово — начать пробный период</button>` : ''}
          <button class="link-btn" id="back">← Назад</button>
        </div>
        <p class="hint">${poster ? 'Токен' : 'Пароль'} хранится на сервере в зашифрованном виде и используется только для чтения отчётов.</p>
        ${foot()}`);
      const read = () => {
        if (poster) { f.token = $(app, '#token').value.trim(); return; }
        f.iiko_url = $(app, '#url').value.trim(); f.login = $(app, '#login').value.trim(); f.password = $(app, '#password').value;
      };
      const creds = () => (poster ? { system: 'poster', token: f.token } : { iiko_url: f.iiko_url, login: f.login, password: f.password });
      app.querySelectorAll('[data-sys]').forEach((b) => b.addEventListener('click', () => {
        read(); if (f.system !== b.dataset.sys) { f.system = b.dataset.sys; f.found = null; f.departments = []; } draw();
      }));
      $(app, '#back').addEventListener('click', () => { read(); step = 1; draw(); });
      $(app, '#check').addEventListener('click', async (e) => { const B = e.currentTarget;
        read();
        if (poster ? !f.token : (!f.iiko_url || !f.login || !f.password)) return toast(poster ? 'Вставьте токен Poster' : 'Заполните адрес, логин и пароль');
        busy(B, poster ? 'Подключаюсь к Poster…' : 'Подключаюсь к iiko…');
        try {
          const r = await api('/api/signup/check', creds());
          if (!poster) f.iiko_url = r.iiko_url;
          f.found = r.departments;
          f.departments = r.departments.length === 1 ? [...r.departments] : f.departments.filter((d) => r.departments.includes(d));
          haptic('success'); draw();
        } catch (er) { toast(er.message, 'error'); done(B); }
      });
      $(app, '#create')?.addEventListener('click', async (e) => { const B = e.currentTarget;
        read(); f.departments = picked(app, 'dep');
        if (!f.departments.length) return toast('Выберите хотя бы один ресторан');
        busy(B, 'Создаю…');
        try {
          await api('/api/signup', { name: f.name, contact: f.contact, ...creds(), departments: f.departments });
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
// У каждого ресторана свои названия групп и блюд — поэтому группы допродаж и сеты выбираются из списка его iiko,
// а не вводятся по памяти. Своё значение тоже можно добавить.
function picker(id, title, hint, options, chosen, placeholder) {
  return `<div class="field picker" id="${id}">
    <span>${esc(title)}</span>${hint ? `<p class="hint">${esc(hint)}</p>` : ''}
    <div class="picker-chosen chips"></div>
    <input type="search" class="picker-q" placeholder="${esc(placeholder)}" aria-label="${esc(title)}: поиск" autocomplete="off">
    <div class="picker-list chips"></div>
  </div>`;
}
function bindPicker(root, id, options, chosen) {
  const box = $(root, '#' + id), sel = [...chosen];
  const q = $(box, '.picker-q');
  const draw = () => {
    const term = q.value.trim().toLowerCase();
    $(box, '.picker-chosen').innerHTML = sel.length
      ? sel.map((n) => `<button type="button" class="chip-btn on" data-v="${esc(n)}" aria-label="Убрать ${esc(n)}">${esc(n)}${icon('x', 14)}</button>`).join('')
      : '<span class="hint">Пока ничего не выбрано</span>';
    const avail = options.filter((o) => !sel.includes(o.name) && (!term || o.name.toLowerCase().includes(term))).slice(0, term ? 40 : (options.length > 60 ? 8 : 12));
    const own = term && !options.some((o) => o.name.toLowerCase() === term) && !sel.some((s) => s.toLowerCase() === term);
    $(box, '.picker-list').innerHTML = avail.map((o) => `<button type="button" class="chip-btn" data-v="${esc(o.name)}">${icon('new', 14)}${esc(o.name)}${o.share != null ? `<small>${String(o.share).replace('.', ',')}%</small>` : ''}</button>`).join('')
      + (own ? `<button type="button" class="chip-btn" data-own="1" data-v="${esc(q.value.trim())}">${icon('new', 14)}Добавить «${esc(q.value.trim())}»</button>` : '')
      + (!avail.length && !own ? `<span class="hint">${options.length ? 'Ничего не нашлось' : 'Список из iiko пуст — введите название и нажмите «Добавить»'}</span>` : '');
  };
  box.addEventListener('click', (e) => {
    const b = e.target.closest('.chip-btn'); if (!b) return;
    const v = b.dataset.v;
    if (b.classList.contains('on')) sel.splice(sel.indexOf(v), 1); else { sel.push(v); if (b.dataset.own) q.value = ''; }
    haptic('select'); draw();
  });
  q.addEventListener('input', draw);
  draw();
  return () => sel;
}

export async function company(root) {
  root.innerHTML = '<header class="page-head"><h1>Компания</h1><p class="finding">Загружаю…</p></header>';
  let C;
  try { C = await api('/api/tenant'); } catch (e) { root.innerHTML = `<header class="page-head"><h1>Компания</h1></header><p class="empty">${esc(e.message)}</p>`; return; }
  const t = C.tenant, st = C.settings, deps = t.departments, cur = st.currency || '₸';
  const isPoster = String(t.iiko_url || '').startsWith('poster://');
  const months = (() => { const d = new Date(state.me.today + 'T00:00:00'); const a = []; for (let i = 0; i < 3; i++) { const x = new Date(d.getFullYear(), d.getMonth() + i, 1); a.push(`${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}`); } return a; })();
  const monthName = (m) => new Date(m + '-01T00:00:00').toLocaleDateString('ru-RU', { month: 'long', year: 'numeric' });
  const aliasesOf = (d) => Object.entries(st.aliases || {}).filter(([, v]) => v === d).map(([k]) => k).join(', ');
  let month = months[0];

  root.innerHTML = `<header class="page-head"><h1>Компания</h1><p class="finding">Рестораны, планы и что считать допродажей. Меняет только директор.</p></header>
    <nav class="jump" aria-label="Разделы настроек"><a href="#co-main">Основное</a><a href="#co-plans">Планы</a><a href="#co-menu">Допродажи</a><a href="#co-iiko">iiko</a></nav>
    <section class="panel form" id="co-main">
      <div class="panel-head"><h2>Основное</h2></div>
      <label class="field"><span>Название компании</span><input id="c-name" maxlength="80" autocomplete="organization" value="${esc(t.name)}"></label>
      <label class="field"><span>Телефон или e-mail для связи</span><input id="c-contact" maxlength="120" value="${esc(t.contact || '')}"></label>
      <div class="field"><span>Какие рестораны показывать</span><p class="hint">Список подразделений из вашего iiko</p><div class="chips">${chips('c-dep', C.available_departments, deps)}</div></div>
      <div class="field"><span>Как вы называете рестораны</span><p class="hint">Если в iiko название длинное или служебное, напишите, как его зовут в команде. Ассистент поймёт оба варианта. Через запятую.</p>
        ${deps.map((d) => `<label class="field alias-row"><span class="alias-dep">${esc(d)}</span><input data-alias="${esc(d)}" maxlength="200" placeholder="Например: Центр, на Абая…" value="${esc(aliasesOf(d))}"></label>`).join('')}</div>
      <div class="field-row">
        <label class="field"><span>Валюта</span><input id="c-cur" maxlength="5" value="${esc(cur)}"></label>
        <label class="field"><span>Кухня и бар — делить по</span><select id="c-kb"><option value="DishCategory" ${st.kitchen_bar_field === 'DishCategory' ? 'selected' : ''}>категории блюда</option><option value="CookingPlaceType" ${st.kitchen_bar_field === 'CookingPlaceType' ? 'selected' : ''}>месту приготовления</option></select></label>
      </div>
    </section>
    <section class="panel form" id="co-plans">
      <div class="panel-head"><h2>План выручки</h2><span class="meta">${esc(cur)} за месяц</span></div>
      <p class="hint">По плану считаются прогноз месяца, «план/факт» и сколько нужно продавать в день. Можно оставить пустым.</p>
      <div class="seg" role="group" aria-label="Месяц">${months.map((m) => `<button type="button" data-month="${m}" aria-pressed="${m === month}">${esc(monthName(m))}</button>`).join('')}</div>
      <div class="plan-rows">${months.map((m) => `<div class="field-row plan-month" data-for="${m}" ${m === month ? '' : 'hidden'}>${deps.map((d) => `<label class="field"><span>${esc(d)}</span><input type="text" inputmode="numeric" data-plan="${m}" data-dep="${esc(d)}" placeholder="Не задан" value="${st.plans?.[m]?.[d] != null ? Math.round(st.plans[m][d]).toLocaleString('ru-RU') : ''}"></label>`).join('')}</div>`).join('')}</div>
      ${months.length > 1 ? '<button type="button" class="link-btn" id="c-copy">Повторить этот план на следующие месяцы</button>' : ''}
    </section>
    <section class="panel form" id="co-menu">
      <div class="panel-head"><h2>Допродажи и сеты</h2></div>
      <p class="hint" id="cat-state">Загружаю группы и блюда из вашего iiko…</p>
      <div id="pickers"></div>
      <details class="by-id"><summary>Пороги ABC-анализа</summary>
        <p class="hint">A — блюда, которые дают первые N% выручки; B — следующие. Обычно 80 и 95.</p>
        <div class="field-row">
          <label class="field"><span>Граница A, %</span><input id="c-a" type="number" inputmode="decimal" min="1" max="99" value="${st.abc_a}"></label>
          <label class="field"><span>Граница B, %</span><input id="c-b" type="number" inputmode="decimal" min="2" max="100" value="${st.abc_b}"></label>
        </div>
      </details>
    </section>
    <div class="save-bar"><button class="btn primary" id="c-save">${icon('check', 18)}Сохранить изменения</button></div>
    <section class="panel form" id="co-iiko">
      <div class="panel-head"><h2>${isPoster ? 'Подключение к Poster' : 'Подключение к iiko'}</h2></div>
      ${t.demo ? '<p class="notice"><span>Это демо-компания с выдуманными данными. Чтобы увидеть свои цифры, подключите свой iiko в разделе «Подписка» → «Подключить ещё одну компанию».</span></p>' : `
      ${isPoster ? `<p class="hint">Данные берутся из Poster по токену «Личной интеграции».</p>
      <label class="field"><span>Новый токен Poster</span><input id="i-pass" autocomplete="off" spellcheck="false" placeholder="Оставьте пустым, чтобы не менять"></label>` : `
      <label class="field"><span>Адрес сервера iiko</span><input id="i-url" inputmode="url" autocomplete="url" value="${esc(t.iiko_url || '')}"></label>
      <label class="field"><span>Логин</span><input id="i-login" autocomplete="username" spellcheck="false" value="${esc(t.iiko_login || '')}"></label>
      <label class="field"><span>Новый пароль</span><input id="i-pass" type="password" autocomplete="new-password" placeholder="Оставьте пустым, чтобы не менять"></label>`}
      <div class="actions"><button class="btn" id="i-save">${icon('refresh', 18)}Проверить и сохранить</button></div>`}
    </section>`;

  // каталог из iiko — фоном, форма уже работает
  let getUG = () => st.upsell_groups || [], getUD = () => st.upsell_dishes || [], getSG = () => st.set_groups || [];
  api('/api/tenant/catalog').catch(() => ({ groups: [], dishes: [], error: 'iiko сейчас не ответил — можно ввести вручную' })).then((cat) => {
    const box = $(root, '#pickers'); if (!box) return;
    $(root, '#cat-state').textContent = cat.error || 'Выберите из своего меню: рядом — доля в выручке за 30 дней. Нет в списке — начните вводить и нажмите «Добавить».';
    box.innerHTML = picker('p-ug', 'Группы допродаж', 'Всё, что продаётся «сверху» основного заказа: например, десерты, напитки, соусы', cat.groups, st.upsell_groups || [], 'Найти группу…')
      + picker('p-ud', 'Отдельные блюда допродаж', 'Если допродажа — не целая группа, а конкретные позиции', cat.dishes, st.upsell_dishes || [], 'Найти блюдо…')
      + picker('p-sg', 'Группы сетов и комбо', 'Чтобы считать продажи сетов отдельно', cat.groups, st.set_groups || [], 'Найти группу…');
    getUG = bindPicker(root, 'p-ug', cat.groups, st.upsell_groups || []);
    getUD = bindPicker(root, 'p-ud', cat.dishes, st.upsell_dishes || []);
    getSG = bindPicker(root, 'p-sg', cat.groups, st.set_groups || []);
  });

  const num = (v) => { const n = Number(String(v).replace(/[^\d.,]/g, '').replace(',', '.')); return Number.isFinite(n) ? n : NaN; };
  root.querySelectorAll('[data-plan]').forEach((i) => i.addEventListener('blur', () => { const n = num(i.value); if (i.value.trim() && !Number.isNaN(n)) i.value = Math.round(n).toLocaleString('ru-RU'); }));
  root.querySelectorAll('[data-month]').forEach((b) => b.addEventListener('click', () => {
    month = b.dataset.month;
    root.querySelectorAll('[data-month]').forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
    root.querySelectorAll('.plan-month').forEach((x) => { x.hidden = x.dataset.for !== month; });
  }));
  $(root, '#c-copy')?.addEventListener('click', () => {
    const src = [...root.querySelectorAll(`[data-plan="${month}"]`)];
    for (const m of months.filter((x) => x > month)) src.forEach((i) => { const to = root.querySelector(`[data-plan="${m}"][data-dep="${CSS.escape(i.dataset.dep)}"]`); if (to) to.value = i.value; });
    toast('План скопирован на следующие месяцы — не забудьте сохранить');
  });

  $(root, '#c-save').addEventListener('click', async (e) => {
    const B = e.currentTarget;
    const plans = { ...(st.plans || {}) };
    for (const m of months) {
      const per = {};
      for (const i of root.querySelectorAll(`[data-plan="${m}"]`)) {
        if (!i.value.trim()) continue;
        const n = num(i.value);
        if (Number.isNaN(n) || n < 0) { i.focus(); return toast(`План «${i.dataset.dep}» — неотрицательное число`, 'error'); }
        per[i.dataset.dep] = n;
      }
      if (Object.keys(per).length) plans[m] = per; else delete plans[m];
    }
    const aliases = {};
    root.querySelectorAll('[data-alias]').forEach((i) => i.value.split(',').map((x) => x.trim()).filter(Boolean).forEach((a) => { aliases[a] = i.dataset.alias; }));
    busy(B, 'Сохраняю…');
    try {
      await api('/api/tenant', {
        name: $(root, '#c-name').value, contact: $(root, '#c-contact').value, departments: picked(root, 'c-dep'),
        settings: { currency: $(root, '#c-cur').value, kitchen_bar_field: $(root, '#c-kb').value, plans, aliases,
          upsell_groups: getUG(), upsell_dishes: getUD(), set_groups: getSG(),
          abc_a: Number($(root, '#c-a').value), abc_b: Number($(root, '#c-b').value) },
      });
      clearData(); state.me = await api('/api/me'); haptic('success'); toast('Сохранено', 'success');
    } catch (er) { toast(er.message, 'error'); }
    done(B);
  });
  $(root, '#i-save')?.addEventListener('click', async (e) => {
    const B = e.currentTarget;
    busy(B, isPoster ? 'Подключаюсь к Poster…' : 'Подключаюсь к iiko…');
    try {
      await api('/api/tenant/iiko', isPoster ? { system: 'poster', token: $(root, '#i-pass').value.trim() }
        : { iiko_url: $(root, '#i-url').value, login: $(root, '#i-login').value, password: $(root, '#i-pass').value });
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
        <span>${esc(t.departments.join(', '))}${t.iiko_url ? ' · ' + esc(String(t.iiko_url).startsWith('poster://') ? 'Poster' : t.iiko_url) : ''}</span>` : ''}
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

// ---------------------------------------------------------------- «Первые шаги» на сводке (директору новой компании)
// Чек-лист вместо инструкции: человек видит, что уже готово и что сделать дальше, и попадает туда одним нажатием.
export async function firstSteps(view) {
  const t = state.me.saas?.tenant;
  if (!t) return;
  const key = 'iikobot.steps.' + t.id;
  if (localStorage.getItem(key) === 'hidden') return;
  let T, A, S;
  try { [T, A, S] = await Promise.all([api('/api/tenant'), api('/api/access'), api('/api/reports/subscriptions')]); } catch { return; }
  const month = state.me.today.slice(0, 7);
  const steps = [
    ['Подключить iiko', !t.demo, t.demo ? 'Сейчас демо-данные. Подключите свой iiko, чтобы видеть свои цифры' : 'Цифры приходят из вашего iiko', '#/subscription'],
    ['Позвать команду', A.members.length > 1 || (A.invites || []).length > 0, 'Пригласите управляющих: каждый увидит только свои рестораны', '#/access'],
    ['Задать план на месяц', Object.keys(T.settings.plans?.[month] || {}).length > 0, 'Появятся прогноз месяца и «план/факт»', '#/company'],
    ['Отметить допродажи', (T.settings.upsell_groups || []).length + (T.settings.upsell_dishes || []).length > 0, 'Выберите группы из своего меню: увидите допродажи официантов', '#/company'],
    ['Включить утренний отчёт', (S.subscriptions || []).length > 0, 'Каждое утро цифры за вчера придут в Telegram', '#/reports?tab=mailing'],
  ];
  const done = steps.filter((x) => x[1]).length;
  const here = location.hash.replace(/^#\/?/, '').split('?')[0] || 'overview';
  if (!view.isConnected || here !== 'overview') return;
  const box = document.createElement('section');
  box.className = 'panel onboard-steps' + (done === steps.length ? ' all-done' : '');
  box.innerHTML = done === steps.length
    ? `<div class="steps-done">${icon('check', 22)}<div><b>Всё настроено</b><p>Компания готова к работе. Хорошей смены!</p></div><button class="icon-btn" data-hide aria-label="Скрыть">${icon('x', 18)}</button></div>`
    : `<div class="panel-head"><h2>Первые шаги</h2><span class="meta">${done} из ${steps.length}</span><button class="icon-btn" data-hide aria-label="Скрыть первые шаги">${icon('x', 18)}</button></div>
      <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="${steps.length}" aria-valuenow="${done}"><span style="width:${Math.round(done / steps.length * 100)}%"></span></div>
      <ol class="step-list">${[...steps.filter((x) => !x[1]), ...steps.filter((x) => x[1])].map(([title, ok, sub, href], i) => `<li class="${ok ? 'ok' : ''}${i > 1 ? ' extra' : ''}"><a href="${href}"><span class="step-mark">${ok ? icon('check', 16) : ''}</span><span><b>${esc(title)}</b><small>${esc(sub)}</small></span>${ok ? '' : `<span class="chev">${icon('chevron', 18)}</span>`}</a></li>`).join('')}</ol>
      <button class="link-btn steps-more">Все шаги (${steps.length})</button>`;
  box.querySelector('.steps-more')?.addEventListener('click', (e) => { box.classList.add('open'); e.currentTarget.remove(); });
  box.querySelector('[data-hide]').addEventListener('click', () => { localStorage.setItem(key, 'hidden'); box.remove(); });
  view.querySelector('.page-head')?.after(box);
}

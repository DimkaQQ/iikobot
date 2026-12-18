// Ядро: сервер, сессия, период и рестораны, форматирование, Telegram, иконки, мелкие компоненты.

export const tg = window.Telegram?.WebApp;
export const inTelegram = !!(tg && tg.initData);

// ---------------------------------------------------------------- состояние
const saved = JSON.parse(localStorage.getItem('iikobot.state') || '{}');
// разделы, которых нет у кассы Poster (смены iiko, явки, склады iiko, удаления после заказа)
const POSTER_HIDE = ['shifts', 'deleted', 'cash', 'stock'];
export const src = () => (state.me?.pos === 'poster' ? 'Poster' : 'iiko');   // откуда данные — для подписей
export const shown = (k) => !(state.me?.pos === 'poster' && POSTER_HIDE.includes(k));

export const state = {
  token: localStorage.getItem('iikobot.token') || '',
  me: null,
  config: null,
  period: saved.period || { preset: '7d' },
  deps: saved.deps || null,
  online: navigator.onLine,
};
export function persist() {
  localStorage.setItem('iikobot.state', JSON.stringify({ period: state.period, deps: state.deps }));
}
window.addEventListener('online', () => { state.online = true; });
window.addEventListener('offline', () => { state.online = false; toast('Нет сети — показываю последние загруженные данные'); });

// ---------------------------------------------------------------- сервер
export class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

export async function api(path, body, { method } = {}) {
  const opts = { method: method || (body === undefined ? 'GET' : 'POST'), headers: {} };
  if (state.token) opts.headers.Authorization = 'Bearer ' + state.token;
  if (body instanceof FormData) opts.body = body;
  else if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(path, opts); } catch { throw new ApiError('Нет связи с сервером', 0); }
  let data = null;
  try { data = await r.json(); } catch { /* пусто */ }
  if (r.status === 401 && path !== '/api/auth/telegram') { logout(false); throw new ApiError(data?.error || 'Нужен вход', 401); }
  if ((r.status === 402 || r.status === 409) && state.me?.saas) window.dispatchEvent(new Event('iikobot:tenant'));
  if (!r.ok) throw new ApiError(data?.error || `Ошибка ${r.status}`, r.status);
  return data;
}

export function setToken(t) { state.token = t; localStorage.setItem('iikobot.token', t); }
export function logout(reload = true) {
  // нажали «Выйти» — сервер отзывает сессию: скопированный токен тоже перестаёт работать
  if (reload && state.token) fetch('/api/auth/logout', { method: 'POST', keepalive: true, headers: { Authorization: 'Bearer ' + state.token } }).catch(() => {});
  state.token = ''; dataCache.clear();
  // с устройства стираем всё: переписку, сохранённые отчёты, кэш, выбор ресторанов
  for (const k of Object.keys(localStorage)) if (k.startsWith('iikobot.')) localStorage.removeItem(k);
  for (const k of Object.keys(sessionStorage)) if (k.startsWith('iikobot.')) sessionStorage.removeItem(k);
  if (reload) location.hash = '#/'; window.dispatchEvent(new Event('iikobot:logout'));
}

// Данные iiko: те же инструменты, что у бота. Кэш на сессию + последний ответ в localStorage на случай без сети.
const dataCache = new Map();
export function clearData() { dataCache.clear(); }
export function data(tool, args = {}) {
  const key = tool + JSON.stringify(args);
  if (!dataCache.has(key)) {
    const p = api('/api/data/' + tool, args).then((d) => { remember(key, d); return d; }).catch((e) => {
      dataCache.delete(key);
      const old = recall(key);
      if (old && e.status === 0) return { ...old, __stale: true };
      throw e;
    });
    dataCache.set(key, p);
  }
  return dataCache.get(key);
}
function remember(key, d) {
  try {
    const idx = JSON.parse(localStorage.getItem('iikobot.offidx') || '[]').filter((k) => k !== key);
    idx.push(key);
    while (idx.length > 25) localStorage.removeItem('iikobot.off:' + idx.shift());
    localStorage.setItem('iikobot.off:' + key, JSON.stringify({ ...d, __at: Date.now() }));
    localStorage.setItem('iikobot.offidx', JSON.stringify(idx));
  } catch { /* место кончилось — не страшно */ }
}
function recall(key) { try { return JSON.parse(localStorage.getItem('iikobot.off:' + key) || 'null'); } catch { return null; } }

// ---------------------------------------------------------------- период
const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const addDays = (d, n) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
export const parseISO = (s) => { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d); };
export const PRESETS = [
  ['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['week', 'Прошлая неделя'],
  ['month', 'Этот месяц'], ['prevmonth', 'Прошлый месяц'], ['custom', 'Период'],
];
export function today() { return state.me?.today ? parseISO(state.me.today) : new Date(new Date().toDateString()); }
export function range(p = state.period) {
  const t = today();
  let a, b;
  switch (p.preset) {
    case 'today': a = b = t; break;
    case 'yesterday': a = b = addDays(t, -1); break;
    case 'week': { const dow = (t.getDay() + 6) % 7; b = addDays(t, -dow - 1); a = addDays(b, -6); break; }
    case 'month': a = new Date(t.getFullYear(), t.getMonth(), 1); b = addDays(t, -1); if (b < a) { a = new Date(t.getFullYear(), t.getMonth() - 1, 1); } break;
    case 'prevmonth': a = new Date(t.getFullYear(), t.getMonth() - 1, 1); b = new Date(t.getFullYear(), t.getMonth(), 0); break;
    case 'custom': a = parseISO(p.from); b = parseISO(p.to); break;
    default: b = addDays(t, -1); a = addDays(b, -6);
  }
  return { from: iso(a), to: iso(b), days: Math.round((b - a) / 864e5) + 1 };
}
// тот же прошлый период, что считает бот: столько же дней сразу перед выбранным
export function prevRange(r = range()) {
  const b = addDays(parseISO(r.from), -1), a = addDays(b, -(r.days - 1));
  return { from: iso(a), to: iso(b), days: r.days };
}
const MON = ['янв.', 'февр.', 'мар.', 'апр.', 'мая', 'июн.', 'июл.', 'авг.', 'сент.', 'окт.', 'нояб.', 'дек.'];
export function fmtRange(r) {
  const a = parseISO(r.from), b = parseISO(r.to);
  if (r.from === r.to) return `${a.getDate()} ${MON[a.getMonth()]}`;
  if (a.getMonth() === b.getMonth() && a.getFullYear() === b.getFullYear()) return `${a.getDate()}–${b.getDate()} ${MON[b.getMonth()]}`;
  return `${a.getDate()} ${MON[a.getMonth()]} – ${b.getDate()} ${MON[b.getMonth()]}`;
}
export function fmtDay(s) { const d = parseISO(String(s).slice(0, 10)); return `${d.getDate()} ${MON[d.getMonth()]}`; }
export function fmtDateShort(s) { const d = parseISO(String(s).slice(0, 10)); return `${String(d.getDate()).padStart(2, '0')}.${String(d.getMonth() + 1).padStart(2, '0')}`; }
export function fmtTime(s) { return s ? String(s).slice(11, 16) : ''; }

// рестораны в выборке
export function allDeps() { return state.me?.org.departments || []; }
export function deps() {
  const all = allDeps();
  const sel = (state.deps || []).filter((d) => all.includes(d));
  if (sel.length) return sel;
  const own = state.me?.org.restaurant;
  return own && all.includes(own) ? [own] : all;
}
export function scopeLabel() {
  const d = deps(), all = allDeps();
  if (all.length > 1 && d.length === all.length) return state.me?.org.chain || 'Вся сеть';
  return d.join(', ') || 'Ресторан';
}
export function args(extra = {}, r = range()) {
  const a = { date_from: r.from, date_to: r.to, ...extra };
  const d = deps(); if (d.length) a.departments = d;
  return a;
}

// ---------------------------------------------------------------- числа
const nf = (o) => new Intl.NumberFormat('ru-RU', o);
const MINUS = '−';
export const cur = () => state.me?.org.currency || '₸';
export const fmt = {
  int: (v) => (v == null || Number.isNaN(+v) ? '—' : nf({ maximumFractionDigits: 0 }).format(v).replace('-', MINUS)),
  dec: (v, d = 1) => (v == null ? '—' : nf({ minimumFractionDigits: d, maximumFractionDigits: d }).format(v).replace('-', MINUS)),
  money: (v) => (v == null ? '—' : `${fmt.int(v)} ${cur()}`),
  compact: (v) => nf({ notation: 'compact', maximumFractionDigits: 1 }).format(v),
  pct: (v, d = 1) => (v == null ? '—' : `${fmt.dec(v, d)}%`),
  hours: (v) => (v == null ? '—' : `${fmt.dec(v, 1)} ч`),
};
export function moneyHTML(v) { return v == null ? '<span class="dash">—</span>' : `${fmt.int(v)}<span class="unit">${esc(cur())}</span>`; }
// изменение: знак всегда, цвет — хорошо/плохо (а не вверх/вниз)
export function deltaHTML(pct, goodWhenUp = true, base = '', unit = '%') {
  if (pct == null || !Number.isFinite(pct)) return `<div class="delta"><span class="flat">—</span>${base ? ` ${esc(base)}` : ''}</div>`;
  const r = Math.sign(pct) * Math.round(Math.abs(pct) * 10) / 10;   // одинаково для + и −: −5,75 → −5,8
  const cls = r === 0 ? 'flat' : (r > 0) === goodWhenUp ? 'good' : 'bad';
  const sign = r > 0 ? '+' : r < 0 ? MINUS : '';
  return `<div class="delta"><span class="${cls}">${sign}${fmt.dec(Math.abs(r), 1)}${unit}</span>${base ? ` ${esc(base)}` : ''}</div>`;
}
export function esc(v) { return String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]); }

// ---------------------------------------------------------------- Telegram
export function haptic(kind = 'light') {
  try {
    if (!tg?.HapticFeedback) return;
    if (kind === 'success' || kind === 'error' || kind === 'warning') tg.HapticFeedback.notificationOccurred(kind);
    else if (kind === 'select') tg.HapticFeedback.selectionChanged();
    else tg.HapticFeedback.impactOccurred(kind);
  } catch { /* старый клиент */ }
}
export function openLink(url) {
  if (inTelegram && tg.openLink) tg.openLink(url); else window.open(url, '_blank', 'noopener');
}
export async function download(url, name) {
  const abs = new URL(url, location.href).href;
  if (inTelegram && tg.isVersionAtLeast?.('8.0') && tg.downloadFile) {
    tg.downloadFile({ url: abs, file_name: name });
  } else if (inTelegram) {
    openLink(abs);
  } else {
    const a = document.createElement('a'); a.href = abs; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  }
}
const mix = (a, b, p) => `color-mix(in srgb, ${a} ${p}%, ${b})`;
export function applyTelegramTheme() {
  if (!inTelegram) return;
  const t = tg.themeParams || {}, root = document.documentElement.style;
  root.setProperty('--tg', '1');
  document.documentElement.dataset.theme = tg.colorScheme === 'dark' ? 'dark' : 'light';
  const set = (k, v) => v && root.setProperty(k, v);
  set('--ground', t.secondary_bg_color || t.bg_color);
  set('--surface', t.section_bg_color || t.bg_color);
  set('--raised', t.section_bg_color || t.bg_color);
  set('--ink', t.text_color);
  set('--muted', t.hint_color || t.subtitle_text_color);
  set('--accent', t.button_color || t.accent_text_color);
  set('--accent-ink', t.button_text_color);
  set('--negative', t.destructive_text_color);
  if (t.hint_color) { set('--rule', mix(t.hint_color, 'transparent', 22)); set('--grid', mix(t.hint_color, 'transparent', 18)); set('--sunken', mix(t.hint_color, t.bg_color || 'transparent', 12)); set('--chart-muted', mix(t.hint_color, 'transparent', 45)); }
  if (t.text_color) set('--ink-2', mix(t.text_color, t.hint_color || 'gray', 80));
  try { tg.setHeaderColor?.(t.secondary_bg_color ? 'secondary_bg_color' : 'bg_color'); tg.setBackgroundColor?.(t.secondary_bg_color || t.bg_color); tg.setBottomBarColor?.(t.section_bg_color || t.bg_color); } catch { /* */ }
}
export function initTelegram(onBack) {
  if (!inTelegram) return;
  tg.ready(); tg.expand();
  try { tg.disableVerticalSwipes?.(); } catch { /* */ }
  applyTelegramTheme();
  tg.onEvent?.('themeChanged', applyTelegramTheme);
  tg.BackButton?.onClick(onBack);
}
export function backButton(show) { if (inTelegram && tg.BackButton) show ? tg.BackButton.show() : tg.BackButton.hide(); }

// ---------------------------------------------------------------- мелкие компоненты
let toastTimer;
// копирование: в Telegram на iPhone долгое нажатие не всегда выделяет текст, поэтому есть кнопка
export async function copyText(text) {
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; } catch { /* старый WebView — ниже */ }
  if (!ok) {
    const t = document.createElement('textarea');
    t.value = text; t.setAttribute('readonly', ''); t.style.cssText = 'position:fixed;top:0;left:0;opacity:0;font-size:16px';
    document.body.appendChild(t); t.select(); t.setSelectionRange(0, text.length);
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    t.remove();
  }
  haptic(ok ? 'success' : 'error');
  toast(ok ? 'Скопировано' : 'Не получилось скопировать', ok ? 'success' : 'error');
}

export function toast(text, kind) {
  let el = document.querySelector('.toast');
  if (!el) { el = document.createElement('div'); el.className = 'toast'; el.setAttribute('role', 'status'); document.body.appendChild(el); }
  el.textContent = text; el.classList.add('show');
  if (kind) haptic(kind);
  clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove('show'), 3200);
}

export function sheet(title, render) {
  const back = document.createElement('div'); back.className = 'sheet-backdrop';
  const el = document.createElement('div'); el.className = 'sheet'; el.setAttribute('role', 'dialog'); el.setAttribute('aria-modal', 'true'); el.setAttribute('aria-label', title);
  el.innerHTML = `<div class="grab"></div><div class="sheet-head"><h2>${esc(title)}</h2><button type="button" class="icon-btn sheet-x" aria-label="Закрыть">${icon('x', 20)}</button></div><div class="sheet-body"></div>`;
  document.body.append(back, el);
  document.documentElement.classList.add('sheet-open');          // страница под листом не прокручивается
  const close = () => { el.classList.remove('open'); back.classList.remove('open'); document.documentElement.classList.remove('sheet-open'); setTimeout(() => { el.remove(); back.remove(); }, 260); document.removeEventListener('keydown', onKey); removeEventListener('hashchange', close); };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  document.addEventListener('keydown', onKey);
  addEventListener('hashchange', close);                         // ушли на другой экран — шторку закрываем
  back.addEventListener('click', close);
  el.querySelector('.sheet-x').addEventListener('click', close);
  render(el.querySelector('.sheet-body'), close);
  requestAnimationFrame(() => { el.classList.add('open'); back.classList.add('open'); // на телефоне не открываем клавиатуру сами — сначала человек видит всю форму
    if (!matchMedia('(pointer: coarse)').matches) el.querySelector('.sheet-body button, .sheet-body input')?.focus({ preventScroll: true }); });
  return close;
}

export function skeleton(lines = 3, block = false) {
  return (block ? '<div class="skel block"></div>' : '') + Array.from({ length: lines }, (_, i) => `<div class="skel line" style="width:${[92, 76, 84, 64, 88][i % 5]}%"></div>`).join('');
}
export function errorHTML(e) {
  const msg = e?.message || String(e);
  return `<div class="error" role="alert"><span>Не удалось получить данные из iiko: ${esc(msg)}</span><button class="btn" data-retry>Повторить</button></div>`;
}
// загрузка блока: скелет → данные или ошибка с «Повторить»
export async function load(el, fn, { lines = 3, block = false } = {}) {
  el.innerHTML = skeleton(lines, block);
  try { await fn(el); }
  catch (e) {
    if (e.status === 401) return;
    el.innerHTML = errorHTML(e);
    el.querySelector('[data-retry]')?.addEventListener('click', () => { clearData(); load(el, fn, { lines, block }); });
  }
}

// ---------------------------------------------------------------- иконки (один штрих 1.6, сетка 24)
const P = {
  home: '<path d="M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-4.5v-6h-5v6H5a1 1 0 0 1-1-1z"/>',
  chart: '<path d="M4 20h16"/><path d="M7 16v-5"/><path d="M12 16V7"/><path d="M17 16v-8"/>',
  spark: '<path d="M12 3c.6 3.9 2.1 5.4 6 6-3.9.6-5.4 2.1-6 6-.6-3.9-2.1-5.4-6-6 3.9-.6 5.4-2.1 6-6z"/><path d="M18.5 15.5c.3 1.6 1 2.3 2.5 2.5-1.5.2-2.2.9-2.5 2.5-.3-1.6-1-2.3-2.5-2.5 1.5-.2 2.2-.9 2.5-2.5z"/>',
  doc: '<path d="M7 3h7l5 5v12a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M14 3v5h5"/><path d="M9 13h6M9 17h6"/>',
  more: '<circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/>',
  users: '<circle cx="9" cy="8.5" r="3.2"/><path d="M3.5 19c.6-3 2.8-4.8 5.5-4.8s4.9 1.8 5.5 4.8"/><path d="M15.5 5.6a3 3 0 0 1 0 5.8M17.5 14.6c1.6.6 2.7 2.1 3 4.4"/>',
  menu: '<path d="M6 3v8a2 2 0 0 0 2 2v8"/><path d="M10 3v8a2 2 0 0 1-2 2"/><path d="M8 3v6"/><path d="M17 21V3c-2.2 1.3-3 3.6-3 7v4h3"/>',
  cash: '<rect x="3" y="6" width="18" height="12" rx="2"/><circle cx="12" cy="12" r="2.6"/><path d="M6.5 9.5v5M17.5 9.5v5"/>',
  box: '<path d="M4 7.5 12 3l8 4.5v9L12 21l-8-4.5z"/><path d="M4 7.5 12 12l8-4.5M12 12v9"/>',
  receipt: '<path d="M6 3h12v18l-2-1.5-2 1.5-2-1.5-2 1.5-2-1.5L6 21z"/><path d="M9 8h6M9 12h6M9 16h3"/>',
  trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>',
  send: '<path d="M4 12 20 4l-6 16-2.5-6.5z"/><path d="M11.5 13.5 20 4"/>',
  stop: '<rect x="7" y="7" width="10" height="10" rx="2"/>',
  download: '<path d="M12 4v11M7.5 10.5 12 15l4.5-4.5"/><path d="M5 19h14"/>',
  table: '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M3.5 9.5h17M3.5 14.5h17M9.5 9.5v10"/>',
  plane: '<path d="M21 4 3 11l6 2.5M21 4l-3.5 16-8.5-6.5M21 4 9 13.5V19l3-3.3"/>',
  print: '<path d="M7 9V3.5h10V9"/><rect x="3.5" y="9" width="17" height="8" rx="2"/><path d="M7 14.5h10V21H7z"/>',
  refresh: '<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3"/><path d="M19.5 4.5v4h-4"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  down: '<path d="m7 10 5 5 5-5"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  copy: '<rect x="8.5" y="8.5" width="11" height="11" rx="2.5"/><path d="M15.5 8.5V6.5a2 2 0 0 0-2-2h-7a2 2 0 0 0-2 2v7a2 2 0 0 0 2 2h2"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  search: '<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',
  logout: '<path d="M14 4h4a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1h-4"/><path d="M10 8l-4 4 4 4M6 12h10"/>',
  install: '<rect x="6.5" y="2.5" width="11" height="19" rx="2.2"/><path d="M12 7v7M9 11.5l3 3 3-3"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5.5M12 7.8v.2"/>',
  calendar: '<rect x="3.5" y="5" width="17" height="15" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  shield: '<path d="M12 3 5 6v5.5c0 4.2 2.9 7.8 7 9.5 4.1-1.7 7-5.3 7-9.5V6z"/><path d="m9 12 2 2 4-4"/>',
  card: '<rect x="3" y="5.5" width="18" height="13" rx="2.5"/><path d="M3 10h18M7 15h3"/>',
  briefcase: '<rect x="3" y="7" width="18" height="13" rx="2.5"/><path d="M8.5 7V5.5A1.5 1.5 0 0 1 10 4h4a1.5 1.5 0 0 1 1.5 1.5V7M3 12.5h18"/>',
  flag: '<path d="M5 21V4M5 4h11l-1.5 4L16 12H5"/>',
  store: '<path d="M4 9 5.5 4h13L20 9"/><path d="M4 9h16v1.5a2.7 2.7 0 0 1-5.3 0 2.7 2.7 0 0 1-5.4 0 2.7 2.7 0 0 1-5.3 0z"/><path d="M5.5 13v7h13v-7"/>',
  new: '<path d="M12 5v14M5 12h14"/>',
};
export function icon(name, size = 20) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${P[name] || ''}</svg>`;
}
// знак продукта: чек с зубчатым краем и столбцами — «то, что приходит из кассы»
export function mark(size = 28) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="8" fill="var(--accent)"/><path d="M9 7h14v18.5l-2.33-1.6-2.34 1.6-2.33-1.6-2.33 1.6-2.34-1.6L9 25.5z" fill="var(--accent-ink)"/><path d="M12.5 19.5v-3M16 19.5v-6.5M19.5 19.5v-4.5" stroke="var(--accent)" stroke-width="2" stroke-linecap="round"/></svg>`;
}

// Сайт: тарифы и контакты с сервера, форма заявки, появление блоков при прокрутке.
(() => {
  // Telegram открыл старый адрес мини-приложения или ярлык PWA — сразу в приложение
  const standalone = matchMedia('(display-mode: standalone)').matches || navigator.standalone;
  if (/tgWebApp/.test(location.hash + location.search) || /^#\//.test(location.hash) || standalone) { location.replace('/app' + location.search + location.hash); return; }
  document.documentElement.classList.add('js');
})();

const $ = (s, r = document) => r.querySelector(s);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const money = (v) => `${Math.round(v).toLocaleString('ru-RU')}\u00a0₸`;
const ICONS = {
  telegram: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M21.5 4.2 2.9 11.4c-1.3.5-1.3 1.2-.2 1.5l4.8 1.5 1.8 5.6c.2.6.4.8.9.8.4 0 .6-.2.9-.5l2.3-2.2 4.7 3.5c.9.5 1.5.2 1.7-.8l3.1-14.6c.3-1.3-.5-1.9-1.4-1.5zM8.9 14.1l9.4-5.9c.4-.3.8-.1.5.2l-8 7.2-.3 3.3z"/></svg>',
  whatsapp: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2a10 10 0 0 0-8.6 15.1L2 22l5-1.3A10 10 0 1 0 12 2zm0 18.2c-1.5 0-3-.4-4.3-1.2l-.3-.2-3 .8.8-2.9-.2-.3A8.2 8.2 0 1 1 12 20.2zm4.5-6.1c-.2-.1-1.5-.7-1.7-.8-.2-.1-.4-.1-.6.1l-.8 1c-.1.2-.3.2-.5.1a6.7 6.7 0 0 1-3.3-2.9c-.2-.4.2-.4.7-1.3.1-.2 0-.3 0-.4l-.8-1.8c-.2-.5-.4-.4-.6-.4h-.5c-.2 0-.4.1-.6.3-.2.2-.8.8-.8 2s.8 2.3.9 2.5c.1.2 1.6 2.5 4 3.5 1.5.6 2 .7 2.8.6.4-.1 1.5-.6 1.7-1.2.2-.6.2-1.1.1-1.2l-.4-.1z"/></svg>',
  phone: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2"/></svg>',
  email: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="m3.5 6.5 8.5 6 8.5-6"/></svg>',
  instagram: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="1" fill="currentColor"/></svg>',
};

document.addEventListener('DOMContentLoaded', async () => {
  $('[data-year]').textContent = new Date().getFullYear();

  // уже входили — вместо «Попробовать» сразу «Открыть приложение»
  try { if (localStorage.getItem('iikobot.token')) document.querySelectorAll('[data-try]').forEach((a) => { a.textContent = 'Открыть приложение'; }); } catch { /* */ }

  // шапка получает линию, когда страницу прокрутили (без обработчика прокрутки)
  const sentinel = document.createElement('div'); sentinel.style.cssText = 'position:absolute;top:0;height:1px;width:1px';
  document.body.prepend(sentinel);
  new IntersectionObserver(([e]) => $('.nav').classList.toggle('scrolled', !e.isIntersecting)).observe(sentinel);

  // блоки появляются по мере прокрутки, соседние — с небольшой задержкой
  const io = new IntersectionObserver((items) => items.forEach((it) => { if (it.isIntersecting) { it.target.classList.add('in'); io.unobserve(it.target); } }), { threshold: 0.12 });
  document.querySelectorAll('.reveal').forEach((el) => {
    const sibs = [...el.parentElement.children].filter((x) => x.classList.contains('reveal'));
    el.style.setProperty('--d', `${Math.min(sibs.indexOf(el), 5) * 70}ms`);
    io.observe(el);
  });

  if (!$('#plans')) return;               // страница логотипа: только шапка и подвал

  // тарифы и контакты — с сервера (их задаёт владелец в .env)
  try {
    const r = await fetch('/api/site'); const s = await r.json();
    document.querySelectorAll('[data-trial]').forEach((x) => { x.textContent = s.trial_days; });
    if (s.plans?.length) {
      $('#plans').innerHTML = s.plans.map((p, i) => `<article class="plan reveal in${i === s.plans.length - 1 && s.plans.length > 1 ? ' featured' : ''}">
        ${i === s.plans.length - 1 && s.plans.length > 1 ? '<span class="badge">Популярный</span>' : ''}
        <h3>${esc(p.title)}</h3><p class="price">${money(p.price)}<small> / ресторан в месяц</small></p>
        <ul>${(p.features || []).map((f) => `<li>${esc(f)}</li>`).join('')}</ul></article>`).join('');
    }
    const c = s.contacts || {}, links = [];
    if (c.telegram) links.push(['telegram', `https://t.me/${encodeURIComponent(c.telegram.replace(/^(https?:\/\/)?t\.me\//, '').replace(/^@/, ''))}`, 'Telegram']);
    if (c.whatsapp) links.push(['whatsapp', `https://wa.me/${c.whatsapp.replace(/\D/g, '')}`, 'WhatsApp']);
    if (c.phone) links.push(['phone', `tel:${c.phone.replace(/[^\d+]/g, '')}`, c.phone]);
    if (c.email) links.push(['email', `mailto:${c.email}`, c.email]);
    if (c.instagram) links.push(['instagram', `https://instagram.com/${encodeURIComponent(c.instagram.replace(/^(https?:\/\/)?(www\.)?instagram\.com\//, '').replace(/[@/]/g, ''))}`, 'Instagram']);
    $('#contacts').innerHTML = links.map(([k, href, t]) => `<a href="${esc(href)}" ${k === 'phone' || k === 'email' ? '' : 'target="_blank" rel="noopener"'}>${ICONS[k]}${esc(t)}</a>`).join('');
  } catch { /* сервер недоступен — остаются тарифы из разметки */ }

  // заявка: проверка на месте, ответ — понятным текстом
  const form = $('#lead'), note = $('#lead-note');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = Object.fromEntries(new FormData(form));
    for (const k of Object.keys(fd)) fd[k] = String(fd[k]).trim();
    form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
    const bad = !fd.name ? 'name' : fd.contact.replace(/[^\d@a-z]/gi, '').length < 5 ? 'contact' : '';
    if (bad) {
      const el = form.elements[bad]; el.setAttribute('aria-invalid', 'true'); el.focus();
      note.className = 'form-note err';
      note.textContent = bad === 'name' ? 'Напишите, как к вам обращаться' : 'Оставьте телефон или Telegram, чтобы мы могли ответить';
      return;
    }
    const btn = form.querySelector('[type=submit]'); btn.disabled = true; btn.textContent = 'Отправляю…';
    try {
      const r = await fetch('/api/lead', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(fd) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || 'Не получилось отправить');
      form.classList.add('sent');
      form.innerHTML = `<div class="sent-ico"><svg width="30" height="30" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg></div>
        <h3>Заявка у нас</h3><p>Спасибо, ${esc(fd.name)}! Ответим в течение дня по контакту ${esc(fd.contact)}.</p>`;
    } catch (er) {
      note.className = 'form-note err'; note.textContent = er.message + '. Попробуйте ещё раз или напишите нам напрямую.';
      btn.disabled = false; btn.textContent = 'Отправить';
    }
  });
});

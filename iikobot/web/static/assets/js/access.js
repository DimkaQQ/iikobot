// «Доступ»: директор приглашает управляющих и директоров, меняет роли и рестораны.
import { api, copyText, esc, haptic, icon, openLink, state, toast } from './core.js';

const $ = (root, sel) => root.querySelector(sel);
const ROLE_HINT = {
  manager: 'Видит только свои рестораны: сводку, аналитику, отчёты, ассистента и рассылку по ним.',
  director: 'Видит все рестораны, расходы на ИИ и управляет доступом.',
};

function chips(name, deps, picked) {
  return deps.map((d) => `<label class="chip"><input type="checkbox" name="${name}" value="${esc(d)}" ${picked.includes(d) ? 'checked' : ''}><span>${esc(d)}</span></label>`).join('');
}
function roleSeg(name, role) {
  return `<div class="seg seg-wide" role="radiogroup">${[['manager', 'Управляющий'], ['director', 'Директор']].map(([k, t]) => `<button type="button" role="radio" data-role="${k}" name="${name}" aria-checked="${role === k}" class="${role === k ? 'on' : ''}">${t}</button>`).join('')}</div>`;
}
const picked = (box, name) => [...box.querySelectorAll(`input[name="${name}"]:checked`)].map((i) => i.value);
const until = (ts) => new Date(ts * 1000).toLocaleDateString('ru-RU', { day: 'numeric', month: 'long' });

export async function access(root) {
  if (!state.me.user.admin) {
    root.innerHTML = '<header class="page-head"><h1>Доступ</h1></header><p class="empty">Доступом управляет директор.</p>';
    return;
  }
  root.innerHTML = '<header class="page-head"><h1>Доступ</h1><p class="finding">Загружаю…</p></header>';
  let A;
  try { A = await api('/api/access'); } catch (e) { root.innerHTML = `<header class="page-head"><h1>Доступ</h1></header><p class="empty">${esc(e.message)}</p>`; return; }
  let inv = { role: 'manager', deps: A.departments.length === 1 ? [...A.departments] : [] }, link = null, editing = null;

  const draw = () => {
    const many = A.departments.length > 1;
    root.innerHTML = `<header class="page-head"><h1>Доступ</h1><p class="finding">Директор видит все рестораны и управляет доступом. Управляющий — только свои рестораны.</p></header>
      ${A.readonly ? '<p class="notice">Демо-вход: экран показан для примера — приглашать и менять доступ можно только после входа через Telegram. Список людей скрыт.</p>' : ''}
      <section class="panel access-invite">
        <div class="panel-head"><h2>Пригласить</h2></div>
        ${roleSeg('inv-role', inv.role)}
        <p class="hint">${ROLE_HINT[inv.role]}</p>
        ${inv.role === 'manager' && many ? `<div class="field"><span>Рестораны</span><div class="chips" id="inv-deps">${chips('inv-dep', A.departments, inv.deps)}</div></div>` : ''}
        <label class="field"><span>Имя (необязательно)</span><input id="inv-name" maxlength="80" placeholder="Например: Анна, управляющая А" value="${esc(inv.name || '')}"></label>
        ${A.bot ? `<button class="btn primary full" id="inv-make">${icon('plane', 18)}Создать ссылку-приглашение</button>` : '<p class="notice">Бот не запущен — пригласить по ссылке нельзя. Добавьте человека по Telegram id ниже.</p>'}
        ${link ? `<div class="invite-link"><p>Отправьте эту ссылку человеку. Он откроет её в Telegram — и бот сразу выдаст ему доступ. Ссылка одноразовая, действует 7 дней.</p>
          <div class="link-box selectable">${esc(link)}</div>
          <div class="report-actions actions"><button class="btn primary" id="inv-copy">${icon('copy', 18)}Копировать</button><button class="btn" id="inv-share">${icon('plane', 18)}Отправить</button></div></div>` : ''}
        <details class="by-id"><summary>Добавить по Telegram id</summary>
          <p class="hint">Id можно узнать: человек пишет боту — если доступа нет, бот покажет его id.</p>
          <label class="field"><span>Telegram id</span><input id="id-id" inputmode="numeric" placeholder="123456789"></label>
          <button class="btn full" id="id-add">${icon('new', 18)}Добавить с ролью выше</button>
        </details>
      </section>
      <h2 class="section-title">Люди</h2>
      <div class="people">${A.members.map((m) => editing === m.id ? editor(m, many) : person(m)).join('') || '<p class="empty">Пока никого.</p>'}</div>
      ${A.invites.length ? `<h2 class="section-title">Ждут ответа</h2><div class="people">${A.invites.map((i) => `<div class="person"><div class="who"><b>${esc(i.name || 'Без имени')}</b><span>${esc(i.role_title)}${i.restaurants.length ? ' · ' + esc(i.restaurants.join(', ')) : ''} · до ${until(i.expires)}</span></div><button class="link-btn" data-cancel="${esc(i.code)}">Отменить</button></div>`).join('')}</div>` : ''}`;
    bind();
  };
  const person = (m) => `<div class="person"><div class="who"><b>${esc(m.name)}${m.id === state.me.user.id ? ' (вы)' : ''}</b><span>${esc(m.role_title)}${m.restaurants.length ? ' · ' + esc(m.restaurants.join(', ')) : m.role === 'director' ? ' · все рестораны' : ''}</span></div>
    <button class="link-btn" data-edit="${m.id}">${m.legacy ? 'Задать роль' : 'Изменить'}</button></div>`;
  const editor = (m, many) => `<div class="person editing" data-id="${m.id}"><div class="who"><b>${esc(m.name)}</b><span>Telegram id ${m.id}</span></div>
    <label class="field"><span>Имя</span><input class="ed-name" maxlength="80" value="${esc(m.legacy ? '' : m.name)}"></label>
    ${roleSeg('ed-role', m.role === 'director' ? 'director' : 'manager')}
    ${many ? `<div class="field ed-deps-box" ${m.role === 'director' ? 'hidden' : ''}><span>Рестораны</span><div class="chips">${chips('ed-dep', A.departments, m.restaurants)}</div></div>` : ''}
    <div class="actions"><button class="btn primary" data-save>Сохранить</button><button class="btn" data-close>Отмена</button>${m.legacy || m.id === state.me.user.id ? '' : `<button class="btn danger" data-del>${icon('trash', 18)}Убрать доступ</button>`}</div></div>`;

  const save = async (body) => {
    try { A = await api('/api/access/members', body); editing = null; haptic('success'); toast('Сохранено', 'success'); draw(); } catch (e) { toast(e.message, 'error'); }
  };
  const bind = () => {
    root.querySelectorAll('.access-invite [data-role]').forEach((b) => b.addEventListener('click', () => { inv.role = b.dataset.role; inv.name = $(root, '#inv-name').value; link = null; haptic('select'); draw(); }));
    $(root, '#inv-deps')?.addEventListener('change', () => { inv.deps = picked(root, 'inv-dep'); });
    $(root, '#inv-make')?.addEventListener('click', async (e) => {
      const b = e.currentTarget; b.disabled = true;
      inv.name = $(root, '#inv-name').value;
      try {
        const deps = A.departments.length > 1 ? picked(root, 'inv-dep') : A.departments;
        const res = await api('/api/access/invites', { role: inv.role, restaurants: inv.role === 'manager' ? deps : [], name: inv.name });
        A = res; link = res.url; inv.name = ''; haptic('success'); draw();
      } catch (er) { toast(er.message, 'error'); b.disabled = false; }
    });
    $(root, '#inv-copy')?.addEventListener('click', () => copyText(link));
    $(root, '#inv-share')?.addEventListener('click', async () => {
      const text = 'Приглашение в бота отчётов iiko';
      if (navigator.share) { try { await navigator.share({ text, url: link }); return; } catch { /* отменили */ } }
      openLink(`https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(text)}`);
    });
    $(root, '#id-add')?.addEventListener('click', () => {
      const deps = A.departments.length > 1 ? picked(root, 'inv-dep') : A.departments;
      save({ id: $(root, '#id-id').value.trim(), name: $(root, '#inv-name').value, role: inv.role, restaurants: inv.role === 'manager' ? deps : [] });
    });
    root.querySelectorAll('[data-cancel]').forEach((b) => b.addEventListener('click', async () => {
      try { A = await api(`/api/access/invites/${encodeURIComponent(b.dataset.cancel)}`, undefined, { method: 'DELETE' }); draw(); } catch (e) { toast(e.message, 'error'); }
    }));
    root.querySelectorAll('[data-edit]').forEach((b) => b.addEventListener('click', () => { editing = +b.dataset.edit; draw(); }));
    const ed = root.querySelector('.person.editing');
    if (!ed) return;
    let role = ed.querySelector('[data-role][aria-checked="true"]').dataset.role;
    ed.querySelectorAll('[data-role]').forEach((b) => b.addEventListener('click', () => {
      role = b.dataset.role;
      ed.querySelectorAll('[data-role]').forEach((x) => { x.classList.toggle('on', x === b); x.setAttribute('aria-checked', String(x === b)); });
      const box = ed.querySelector('.ed-deps-box'); if (box) box.hidden = role === 'director';
    }));
    ed.querySelector('[data-close]').addEventListener('click', () => { editing = null; draw(); });
    ed.querySelector('[data-save]').addEventListener('click', () => save({
      id: ed.dataset.id, name: ed.querySelector('.ed-name').value, role,
      restaurants: role === 'manager' ? (A.departments.length > 1 ? picked(ed, 'ed-dep') : A.departments) : [],
    }));
    ed.querySelector('[data-del]')?.addEventListener('click', async () => {
      if (!confirm('Убрать доступ? Человек больше не сможет открыть бота и приложение.')) return;
      try { A = await api(`/api/access/members/${ed.dataset.id}`, undefined, { method: 'DELETE' }); editing = null; toast('Доступ убран'); draw(); } catch (e) { toast(e.message, 'error'); }
    });
  };
  draw();
}

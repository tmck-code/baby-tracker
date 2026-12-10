// Accounts: the Members section of Settings, the share dialog, baby switcher and sign-out.

import { api } from './api.js';

let me = null;
export const setMe = (value) => { me = value; };

// Tiny DOM builder. Text goes in as text nodes, so names and emails from other members are never parsed as HTML.
export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value === null || value === undefined) continue;
    node.setAttribute(key, value === true ? '' : value);
  }
  for (const child of [].concat(children)) node.append(child);
  return node;
}

const LAST_MEMBER = 'You are the only member, so you can’t leave or be removed. Share the log with someone first.';

function message(error) {
  return error.code === 'last_member' ? LAST_MEMBER : error.message;
}

function button(label, cls, onClick, extra = {}) {
  const node = el('button', { type: 'button', class: cls, ...extra }, label);
  node.addEventListener('click', onClick);
  return node;
}

// ── Settings section ─────────────────────────────────────────────────────────────────────

export async function renderAccount(host) {
  const status = el('p', { class: 'acc-status acc-error', role: 'status' });
  const draw = async () => {
    let members, invites;
    try {
      [members, invites] = await Promise.all([api.members(), api.invites()]);
    } catch (e) {
      host.replaceChildren(el('h2', { id: 'account-title' }, 'Members'), el('p', { class: 'acc-error', role: 'alert' }, e.message));
      return;
    }
    const act = (fn) => async () => {
      status.textContent = '';
      try { await fn(); } catch (e) { status.textContent = message(e); }
    };
    host.replaceChildren(
      el('h2', { id: 'account-title' }, 'Members'),
      memberList(members, act, draw),
      inviteList(invites, act, draw),
      el('div', { class: 'acc-actions' }, [button('Share this log', 'btn btn-primary', () => openShare(draw))]),
      status,
      babySwitcher(),
      signOut(),
    );
  };
  await draw();
}

function memberList(members, act, redraw) {
  const list = el('ul', { class: 'acc-list', 'aria-label': 'Members' });
  for (const m of members) {
    const id = m.user_id;
    const you = m.me === true;
    const name = m.name || m.email;
    const action = you
      ? button('Leave', 'btn btn-danger-text', act(async () => {
          if (!confirm('Leave this log? You will lose access to it.')) return;
          await api.leave();
          location.reload();
        }), { 'aria-label': 'Leave this log' })
      : button('Remove', 'btn btn-danger-text', act(async () => {
          if (!confirm(`Remove ${name} from this log?`)) return;
          await api.removeMember(id);
          await redraw();
        }), { 'aria-label': `Remove ${name}` });
    list.append(el('li', { class: 'acc-row' }, [
      el('div', { class: 'acc-who' }, [
        el('div', { class: 'acc-name' }, [name, you ? el('span', { class: 'acc-you' }, 'you') : '']),
        m.email && m.email !== name ? el('div', { class: 'acc-sub muted' }, m.email) : '',
      ]),
      action,
    ]));
  }
  return list;
}

function inviteList(invites, act, redraw) {
  if (!invites.length) return el('div');
  const list = el('ul', { class: 'acc-list', 'aria-label': 'Open invites' });
  for (const invite of invites) {
    // An invite lasts a day, so the time alone does not say which day it ends.
    const time = new Date(invite.expires_at).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' });
    list.append(el('li', { class: 'acc-row' }, [
      el('div', { class: 'acc-who' }, [
        el('div', { class: 'acc-name' }, 'Open invite'),
        el('div', { class: 'acc-sub muted' }, `Expires ${time}`),
      ]),
      button('Revoke', 'btn btn-danger-text', act(async () => { await api.revokeInvite(invite.id); await redraw(); }), { 'aria-label': 'Revoke this invite' }),
    ]));
  }
  return el('div', {}, [el('h3', { class: 'acc-sub-title' }, 'Open invites'), list]);
}

function babySwitcher() {
  const babies = (me && me.babies) || [];
  if (babies.length < 2) return el('div');
  const current = String(me.baby ? me.baby.id : '');
  const select = el('select', { class: 'input', id: 'acc-baby' }, babies.map((b) => el('option', { value: b.id }, b.name)));
  select.value = current;
  select.addEventListener('change', async () => {
    try { await api.switchBaby(Number(select.value)); location.reload(); } catch (e) { select.value = current; }
  });
  return el('div', { class: 'field acc-switch' }, [el('label', { for: 'acc-baby' }, 'Baby'), select]);
}

function signOut() {
  const label = me && me.user ? `Sign out (${me.user.email})` : 'Sign out';
  return el('div', { class: 'acc-actions' }, [button(label, 'btn btn-secondary', async () => {
    try { await api.logout(); } finally { location.reload(); }
  })]);
}

// ── Share dialog ─────────────────────────────────────────────────────────────────────────

const pad = (n) => String(n).padStart(2, '0');

function openShare(onClose) {
  const dialog = el('dialog', { class: 'share', 'aria-labelledby': 'share-title' });
  const qr = el('div', { class: 'share-qr', role: 'img', 'aria-label': 'QR code for the invite link' });
  const url = el('input', { class: 'input share-url', type: 'text', readonly: true, 'aria-label': 'Invite link' });
  const countdown = el('p', { class: 'share-count', role: 'timer' });
  const error = el('p', { class: 'acc-error', role: 'alert', hidden: true });
  const fresh = button('New code', 'btn btn-primary', () => create(), { hidden: true });
  const close = button('Close', 'btn btn-secondary', () => dialog.close());
  const copy = button('Copy link', 'btn btn-secondary', () => copyLink(), { disabled: true });
  const copied = el('p', { class: 'share-copied muted', 'aria-live': 'polite' });
  const intro = el('p', { class: 'muted' });
  let timer = null;
  let copiedTimer = null;
  let expires = 0;

  const tick = () => {
    const left = Math.max(0, Math.round((expires - Date.now()) / 1000));
    if (left > 0) {
      if (left >= 3600) {
        countdown.textContent = `Expires in ${Math.floor(left / 3600)} h ${pad(Math.floor((left % 3600) / 60))} min`;
      } else if (left >= 60) {
        countdown.textContent = `Expires in ${Math.ceil(left / 60)} min`;
      } else {
        countdown.textContent = `Expires in 0:${pad(left)}`;
      }
      return;
    }
    clearInterval(timer);
    countdown.textContent = 'Expired';
    qr.hidden = true;
    fresh.hidden = false;
    copy.disabled = true;
    fresh.focus();
  };

  async function copyLink() {
    if (!url.value || Date.now() >= expires) return;
    let ok = false;
    try {
      await navigator.clipboard.writeText(url.value);
      ok = true;
    } catch (e) { /* clipboard unavailable or denied: fall back to selecting */ }
    if (!ok) {
      url.focus();
      url.select();
      return;
    }
    copied.textContent = 'Copied';
    clearTimeout(copiedTimer);
    copiedTimer = setTimeout(() => { copied.textContent = ''; }, 1500);
  }

  async function create() {
    fresh.disabled = true;
    error.hidden = true;
    try {
      const invite = await api.createInvite();
      qr.innerHTML = invite.qr_svg;   // SVG made by our own server
      qr.hidden = false;
      url.value = invite.url;
      expires = new Date(invite.expires_at).getTime();
      fresh.hidden = true;
      copy.disabled = false;
      const hours = Math.max(1, Math.round((expires - Date.now()) / 3600000));
      intro.textContent = 'Scan the code, or send the link. Whoever opens it while signed in can join as a member. '
        + `It works once, within ${hours} ${hours === 1 ? 'hour' : 'hours'}.`;
      clearInterval(timer);
      timer = setInterval(tick, 1000);
      tick();
    } catch (e) {
      error.textContent = e.message;
      error.hidden = false;
    }
    fresh.disabled = false;
  }

  dialog.append(el('div', { class: 'share-body' }, [
    el('h2', { id: 'share-title' }, 'Share this log'),
    intro,
    qr,
    el('div', { class: 'share-link' }, [url, copy]),
    copied, countdown, error,
    el('div', { class: 'acc-actions' }, [fresh, close]),
  ]));
  dialog.addEventListener('close', () => { clearInterval(timer); dialog.remove(); onClose(); });
  document.body.append(dialog);
  dialog.showModal();
  create();
}

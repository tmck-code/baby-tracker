// Entry point: finds out who is signed in before the app (app.js) is loaded.
// Shows the sign-in, join and name-your-baby screens in #gate; app.js is imported only once a baby is chosen.

import { api, setUnauthorizedHandler } from './api.js';
import { el, setMe } from './account.js';

const gate = document.getElementById('gate');
const JOIN = /^\/join\/([^/]+)/;
const joinToken = () => { const m = JOIN.exec(location.pathname); return m ? decodeURIComponent(m[1]) : null; };

const INVITE_ERRORS = {
  invite_expired: 'This invite has expired. Ask for a new code.',
  invite_used:    'This invite has already been used. Ask for a new code.',
  invite_revoked: 'This invite was cancelled. Ask for a new code.',
};

const SIGN_IN_ERRORS = {
  not_allowed:  'That Google account is not allowed to use this log.',
  login_failed: 'Sign-in did not work. Please try again.',
};

function show(...children) {
  document.body.classList.add('gating');
  gate.replaceChildren(el('div', { class: 'gate-card panel' }, [
    el('img', { class: 'gate-mark', src: '/img/icon-192.png', width: 64, height: 64, alt: '' }),
    ...children,
  ]));
  gate.hidden = false;
  const focus = gate.querySelector('input, button, a');
  if (focus) focus.focus();
}

function hide() {
  gate.hidden = true;
  gate.replaceChildren();
  document.body.classList.remove('gating');
}

function showSignIn() {
  const token = joinToken();
  const href = token ? `/auth/login?invite=${encodeURIComponent(token)}` : '/auth/login';
  const children = [el('h1', {}, 'Baby log')];
  const problem = SIGN_IN_ERRORS[new URLSearchParams(location.search).get('error')];
  if (problem) children.push(el('p', { class: 'gate-error', role: 'alert' }, problem));
  children.push(
    el('p', { class: 'muted' }, token ? 'Sign in to join this baby’s log.' : 'Sign in to see your baby’s log.'),
    el('a', { class: 'btn btn-primary gate-btn', href }, 'Sign in with Google'),
  );
  show(...children);
}

function showError(message) {
  show(
    el('h1', {}, 'Can’t join'),
    el('p', { class: 'gate-error', role: 'alert' }, message),
    el('a', { class: 'btn btn-secondary gate-btn', href: '/' }, 'Go to the log'),
  );
}

function showNameBaby() {
  const input = el('input', { class: 'input', id: 'gate-baby-name', type: 'text', maxlength: 60, required: true, autocomplete: 'off' });
  const error = el('p', { class: 'gate-error', role: 'alert', hidden: true });
  const save = el('button', { type: 'submit', class: 'btn btn-primary gate-btn' }, 'Start the log');
  const form = el('form', { class: 'gate-form' }, [
    el('div', { class: 'field' }, [el('label', { for: 'gate-baby-name' }, 'Baby’s name'), input]),
    error,
    save,
  ]);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const name = input.value.trim();
    if (!name) return;
    save.disabled = true;
    try {
      await api.createBaby(name);
      await launch(await api.me());
    } catch (e) {
      if (e.status === 401) return;
      error.textContent = e.message;
      error.hidden = false;
      save.disabled = false;
    }
  });
  show(el('h1', {}, 'Name your baby'), el('p', { class: 'muted' }, 'This starts a new log that only you and the members you invite can see.'), form);
}

async function showJoin(token) {
  let preview;
  try {
    preview = await api.previewInvite(token);
  } catch (e) {
    if (e.status === 401) return;   // the handler already showed the sign-in screen
    showError(INVITE_ERRORS[e.code] || (e.status === 404 ? 'This invite link is not valid.' : e.message));
    return;
  }
  const error = el('p', { class: 'gate-error', role: 'alert', hidden: true });
  const join = el('button', { type: 'button', class: 'btn btn-primary gate-btn' }, 'Join');
  const cancel = el('a', { class: 'btn btn-secondary gate-btn', href: '/' }, 'Cancel');
  join.addEventListener('click', async () => {
    join.disabled = true;
    try {
      await api.acceptInvite(token);
      history.replaceState(null, '', '/');
      await launch(await api.me());
    } catch (e) {
      if (e.status === 401) return;
      if (INVITE_ERRORS[e.code]) return showError(INVITE_ERRORS[e.code]);
      error.textContent = e.message;
      error.hidden = false;
      join.disabled = false;
    }
  });
  show(el('h1', {}, `Join ${preview.baby_name}’s log as a member?`), error, join, cancel);
}

async function launch(me) {
  setMe(me);
  hide();
  await import('./app.js');
}

async function boot() {
  setUnauthorizedHandler(showSignIn);
  let me;
  try {
    me = await api.me();
  } catch (e) {
    if (e.status !== 401) show(el('h1', {}, 'Baby log'), el('p', { class: 'gate-error', role: 'alert' }, e.message));
    return;
  }
  setMe(me);
  const token = joinToken();
  if (token) return showJoin(token);
  if (!me.baby) return showNameBaby();
  await launch(me);
}

boot();

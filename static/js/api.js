// Thin fetch wrapper around the JSON API.

// A 401 from any call means the session is gone or never existed: the boot code shows the sign-in screen.
let onUnauthorized = null;
export function setUnauthorizedHandler(fn) { onUnauthorized = fn; }

async function request(method, path, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    // Absolute: the page can be served at /join/<token>, where a relative URL would resolve wrongly.
    response = await fetch(path.startsWith('/') ? path : `/api/${path}`, options);
  } catch (e) {
    const error = new Error('Can’t reach Baby log on the home wifi. Check the connection and try again.');
    error.network = true;   // the server was unreachable, as opposed to it rejecting the request
    throw error;
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (response.ok) return data;
  if (response.status === 401 && onUnauthorized) onUnauthorized();
  // The session has no baby (e.g. removed from it): reload so boot.js shows the right screen.
  if (response.status === 409 && data && data.detail === 'no_baby') location.reload();
  const error = new Error(describe(data) || `Request failed (${response.status})`);
  error.status = response.status;   // e.g. 409 when another phone got there first
  error.code = data && typeof data.detail === 'string' ? data.detail : '';   // e.g. 'last_member', 'invite_expired'
  throw error;
}

function describe(data) {
  const detail = data && data.detail;
  if (typeof detail === 'string') return detail[0].toUpperCase() + detail.slice(1);
  if (Array.isArray(detail) && detail.length) return detail.map((d) => d.msg.replace(/^Value error, /, '')).join('; ');
  return '';
}

const query = (params) => new URLSearchParams(params).toString();

export const api = {
  // Accounts and sharing (account.js).
  me:           ()       => request('GET', 'me'),
  createBaby:   (name)   => request('POST', 'babies', { name }),
  switchBaby:   (id)     => request('PUT', 'session/baby', { baby_id: id }),
  members:      ()       => request('GET', 'members'),
  removeMember: (id)     => request('DELETE', `members/${id}`),
  leave:        ()       => request('POST', 'members/leave', {}),
  invites:      ()       => request('GET', 'invites'),
  createInvite: ()       => request('POST', 'invites', {}),
  revokeInvite: (id)     => request('DELETE', `invites/${id}`),
  previewInvite: (token) => request('GET', `invites/${encodeURIComponent(token)}/preview`),
  acceptInvite:  (token) => request('POST', `invites/${encodeURIComponent(token)}/accept`, {}),
  logout:       ()       => request('POST', '/auth/logout', {}),

  status:  ()               => request('GET', 'status'),
  events:  (start, end)     => request('GET', `events?${query({ start: start.toISOString(), end: end.toISOString() })}`),
  summary: (start, end)     => request('GET', `summary?${query({ start: start.toISOString(), end: end.toISOString() })}`),
  daily:   (params)         => request('GET', `daily?${query(params)}`),
  // The rate an unweighed breast feed starting at `at` (ISO) is estimated from; excludeId: the feed being edited.
  breastRate: (at, excludeId) => request('GET', `breast-rate?${query(excludeId === undefined ? { at } : { at, exclude_id: excludeId })}`),
  // Settings page: what unweighed breast feeds are estimated from, with the breakdown behind it.
  // Saving takes { default_ml, manual_rate_ml_per_min, scope: 'all' | 'future' } (null: no override).
  breastEstimate:      ()     => request('GET', 'settings/breast-estimate'),
  saveBreastEstimate:  (body) => request('PUT', 'settings/breast-estimate', body),
  resetBreastEstimate: ()     => request('DELETE', 'settings/breast-estimate'),
  // Weight gain target: { targets: [{ start_week, end_week, grams_per_week }] }, contiguous from week 0.
  weightTarget:      ()     => request('GET', 'settings/weight-target'),
  saveWeightTarget:  (body) => request('PUT', 'settings/weight-target', body),
  resetWeightTarget: ()     => request('DELETE', 'settings/weight-target'),
  // Weather: hourly temperature, humidity and daylight for a window, and the home location in Settings.
  weather:              (start, end) => request('GET', `weather?${query({ start: start.toISOString(), end: end.toISOString() })}`),
  weatherLocations:     (q = '')     => request('GET', `weather/locations?${query({ q })}`),
  weatherLocation:      ()           => request('GET', 'settings/weather-location'),
  saveWeatherLocation:  (body)       => request('PUT', 'settings/weather-location', body),
  clearWeatherLocation: ()           => request('DELETE', 'settings/weather-location'),
  create:  (table, body)    => request('POST', table, body),
  update:  (table, id, body) => request('PUT', `${table}/${id}`, body),
  stop:    (table, id, body) => request('POST', `${table}/${id}/stop`, body || {}),
  remove:  (table, id)      => request('DELETE', `${table}/${id}`),
  // Stopwatch state lives on the server. table is 'sleeps' or 'feeds'; each returns the updated entry.
  pause:   (table, id)      => request('POST', `${table}/${id}/pause`, {}),
  resume:  (table, id)      => request('POST', `${table}/${id}/resume`, {}),
  side:    (id, side)       => request('POST', `feeds/${id}/side`, { side }),
  // Reminders (reminders.js). The list comes with each one's state and next due time worked out.
  reminders:        ()         => request('GET', 'reminders'),
  saveReminder:     (id, body) => (id === undefined ? request('POST', 'reminders', body) : request('PUT', `reminders/${id}`, body)),
  removeReminder:   (id)       => request('DELETE', `reminders/${id}`),
  pauseReminder:    (id, on)   => request('POST', `reminders/${id}/${on ? 'pause' : 'resume'}`, {}),
  completeReminder: (id)       => request('POST', `reminders/${id}/complete`, {}),
  undoReminder:     (id, tick) => request('DELETE', `reminders/${id}/completions/${tick}`),
  reminderHistory:  (id)       => request('GET', `reminders/${id}/completions?limit=10`),
};

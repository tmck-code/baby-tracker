// Weather: the home location panel in Settings, the hourly weather card on Today (with day chips
// for today and the next five days), and the range card on Over time. All three share one graph
// renderer: night bands and sunrise/sunset markers as positioned HTML over an inline SVG whose
// stretched lines keep a constant stroke (vector-effect). Tokens come from style.css; the wx-*
// classes and this file's layout rules live in weather.css.

import { api } from './api.js';
import { toast } from './toast.js';
import { addDays, esc, fmtShortDay, fmtTime, fmtWeekday, icon, startOfDay, ymd } from './util.js';

const $ = (id) => document.getElementById(id);

const MAX_POINTS = 1200;   // longest range drawn hour by hour; longer ones are sampled evenly
const CHIP_DAYS  = 6;      // today plus the next five days on the Today card
const HOUR_FMT   = new Intl.DateTimeFormat(undefined, { hour: 'numeric' });

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const msOf  = (iso) => {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  return Number.isFinite(t) ? t : null;
};

const fmtTemp      = (v) => (isNum(v) ? `${v.toFixed(1)}°C` : '–');
const fmtTempRound = (v) => (isNum(v) ? `${Math.round(v)}°` : '–');
const fmtHum       = (v) => (isNum(v) ? `${Math.round(v)}%` : '–');
const humRange     = (vals) => { const { min, max } = extent(vals); return `${Math.round(min)}–${Math.round(max)}%`; };

// A setting sun: half a sun on the horizon with rays (the sprite's sun is the full disc).
const sunsetSVG = (size = 14) => `<svg class="ico" width="${size}" height="${size}" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 18h18M7 18a5 5 0 0 1 10 0M12 3v4M5.6 8.6l1.8 1.8M18.4 8.6l-1.8 1.8"/></svg>`;

// ── Per-host state and DOM updates ──────────────────────────────────────────────────────

const hosts = new WeakMap();

function hostState(host) {
  let s = hosts.get(host);
  if (!s) {
    s = {
      bound: false, mode: null, html: null, graph: null, activeT: null,
      // today
      weather: null, day: null, today: false, now: null, selected: null,
      // trends
      days: null, range: null,
    };
    hosts.set(host, s);
  }
  return s;
}

// Only touch the DOM when the markup changed, so a 30 s refresh keeps focus, hover and scroll.
// Focus is restored to the same data-wx-focus element when the markup does change.
function setHostHTML(host, s, html) {
  if (s.html === html) return false;
  const active = document.activeElement;
  const focusKey = active && host.contains(active) && active.dataset ? active.dataset.wxFocus : null;
  s.html = html;
  host.innerHTML = html;
  if (focusKey) {
    const next = [...host.querySelectorAll('[data-wx-focus]')].find((el) => el.dataset.wxFocus === focusKey);
    if (next) next.focus({ preventScroll: true });
  }
  return true;
}

// ── Graph data ──────────────────────────────────────────────────────────────────────────

function visibleHours(weather, startMs, endMs) {
  return ((weather && weather.hours) || [])
    .map((h) => ({ ...h, t: new Date(h.time).getTime() }))
    .filter((h) => Number.isFinite(h.t) && h.t >= startMs && h.t < endMs)
    .sort((a, b) => a.t - b.t);
}

function downsample(list, max) {
  if (list.length <= max) return list;
  const step = Math.ceil(list.length / max);
  const out = [];
  for (let i = 0; i < list.length; i += step) out.push(list[i]);
  const last = list[list.length - 1];
  if (out[out.length - 1] !== last) out.push(last);
  return out;
}

function extent(values) {
  let min = Infinity;
  let max = -Infinity;
  for (const v of values) {
    if (v < min) min = v;
    if (v > max) max = v;
  }
  return { min, max };
}

function tempScale(values) {
  const { min, max } = extent(values);
  let lo = Math.floor((min - 1.5) / 2) * 2;
  let hi = Math.ceil((max + 1.5) / 2) * 2;
  if (hi - lo < 6) {
    const mid = (hi + lo) / 2;
    lo = Math.floor((mid - 3) / 2) * 2;
    hi = Math.ceil((mid + 3) / 2) * 2;
  }
  // A span divisible by 4 puts the middle tick on a whole degree.
  while ((hi - lo) % 4 !== 0) hi += 2;
  return { lo, hi };
}

function humScale(values) {
  const { min, max } = extent(values);
  let lo = Math.max(0, Math.floor((min - 5) / 10) * 10);
  let hi = Math.min(100, Math.ceil((max + 5) / 10) * 10);
  if (hi - lo < 20) {
    const mid = (hi + lo) / 2;
    lo = Math.max(0, Math.floor((mid - 10) / 10) * 10);
    hi = Math.min(100, Math.ceil((mid + 10) / 10) * 10);
  }
  if (hi - lo < 10) {
    lo = hi >= 100 ? 80 : 0;
    hi = lo + 20;
  }
  return { lo, hi };
}

const yPct = (v, scale) => ((scale.hi - v) / (scale.hi - scale.lo)) * 100;

function mergeBands(list) {
  list.sort((a, b) => a[0] - b[0]);
  const out = [];
  for (const band of list) {
    const last = out[out.length - 1];
    if (last && band[0] <= last[1] + 1) last[1] = Math.max(last[1], band[1]);
    else out.push([band[0], band[1]]);
  }
  return out;
}

// Night is the part of each local day outside sunrise..sunset, from the day's own times; if a day
// has no sunrise/sunset it falls back to the hours' is_day flags (half an hour either side).
function nightBands(weather, startMs, endMs, hours) {
  const infoByDate = new Map();
  for (const d of (weather && weather.days) || []) infoByDate.set(d.date, d);
  const bands = [];
  let cur = startOfDay(new Date(startMs));
  let guard = 0;
  while (cur.getTime() < endMs && guard++ < 2000) {
    const next = addDays(cur, 1);
    const dStart = Math.max(cur.getTime(), startMs);
    const dEnd = Math.min(next.getTime(), endMs);
    const info = infoByDate.get(ymd(cur));
    const rise = info ? msOf(info.sunrise) : null;
    const set = info ? msOf(info.sunset) : null;
    if (rise != null && set != null && set > rise) {
      if (rise > dStart) bands.push([dStart, Math.min(rise, dEnd)]);
      if (set < dEnd) bands.push([Math.max(set, dStart), dEnd]);
    } else {
      let run = null;
      for (const h of hours) {
        if (h.t < dStart || h.t >= dEnd || typeof h.is_day !== 'boolean') continue;
        if (!h.is_day) {
          if (!run) run = [Math.max(dStart, h.t - 1800e3), Math.min(dEnd, h.t + 1800e3)];
          else run[1] = Math.min(dEnd, h.t + 1800e3);
        } else if (run) {
          bands.push(run);
          run = null;
        }
      }
      if (run) bands.push(run);
    }
    cur = next;
  }
  return mergeBands(bands.filter(([a, b]) => b - a > 0));
}

function sunMarkers(weather, startMs, endMs) {
  const out = [];
  for (const d of (weather && weather.days) || []) {
    for (const [type, iso] of [['rise', d.sunrise], ['set', d.sunset]]) {
      const t = msOf(iso);
      if (t != null && t >= startMs && t <= endMs) out.push({ type, t });
    }
  }
  out.sort((a, b) => a.t - b.t);
  return out.map((m) => ({ ...m, x: ((m.t - startMs) / (endMs - startMs)) * 100 }));
}

function segments(points, key, xOf, yOf) {
  const out = [];
  let cur = [];
  const flush = () => { if (cur.length) { out.push(cur); cur = []; } };
  for (const p of points) {
    const v = p[key];
    if (isNum(v)) cur.push([xOf(p.t), yOf(v)]);
    else flush();
  }
  flush();
  return out;
}

// A single point becomes a tiny two-point stroke so its round cap still draws a dot.
function polylinePoints(segment) {
  const pairs = segment.length === 1 ? [segment[0], [segment[0][0] + 0.05, segment[0][1]]] : segment;
  return pairs.map(([x, y]) => `${x.toFixed(2)},${y.toFixed(2)}`).join(' ');
}

function yLabels(scale, unit) {
  if (!scale) return '';
  const mid = (scale.lo + scale.hi) / 2;
  const label = (v, top) => `<span style="top:${top}%">${esc(`${v}${unit}`)}</span>`;
  return `${label(scale.hi, 0)}${label(mid, 50)}${label(scale.lo, 100)}`;
}

function tickStep(n) {
  if (n <= 7) return 1;
  if (n <= 14) return 2;
  if (n <= 31) return 5;
  if (n <= 62) return 7;
  if (n <= 186) return 14;
  return Math.max(1, Math.ceil(n / 12));
}

function buildGraph(weather, { startMs, endMs, mode, nowMs = null, periodLabel = '' }) {
  const hours = visibleHours(weather, startMs, endMs);
  const tempVals = [];
  const humVals = [];
  for (const h of hours) {
    if (isNum(h.temperature_c)) tempVals.push(h.temperature_c);
    if (isNum(h.humidity_pct)) humVals.push(h.humidity_pct);
  }
  if (!tempVals.length && !humVals.length) return { empty: true, points: [], startMs, endMs };

  const points = downsample(hours, MAX_POINTS);
  const tScale = tempVals.length ? tempScale(tempVals) : null;
  const hScale = humVals.length ? humScale(humVals) : null;
  const span = endMs - startMs;
  const xOf = (t) => ((t - startMs) / span) * 100;

  const bands = nightBands(weather, startMs, endMs, hours);

  // X axis: hours of a single day, or one label per day (thinned out to fit) over a range.
  let ticksHTML = '';
  let dayCount = 1;
  if (mode === 'today') {
    for (const h of [0, 6, 12, 18]) {
      const d = new Date(startMs);
      d.setHours(h, 0, 0, 0);
      const t = d.getTime();
      if (t < startMs || t >= endMs) continue;
      ticksHTML += `<span class="wx-xtick is-hour" style="left:${xOf(t).toFixed(2)}%">${esc(HOUR_FMT.format(d))}</span>`;
    }
  } else {
    const days = [];
    let cur = startOfDay(new Date(startMs));
    let guard = 0;
    while (cur.getTime() < endMs && guard++ < 2000) {
      const a = Math.max(cur.getTime(), startMs);
      const b = Math.min(addDays(cur, 1).getTime(), endMs);
      if (b > a) days.push({ date: new Date(cur), mid: (a + b) / 2 });
      cur = addDays(cur, 1);
    }
    dayCount = days.length || 1;
    const step = tickStep(dayCount);
    const i0 = (dayCount - 1) % step;
    ticksHTML = days.map((d, i) => {
      if (i < i0 || (i - i0) % step !== 0) return '';
      return `<span class="wx-xtick" style="left:${xOf(d.mid).toFixed(2)}%"><b>${esc(fmtWeekday(d.date))}</b><i>${esc(String(d.date.getDate()))}</i></span>`;
    }).join('');
  }
  const showIcons = mode === 'today' || dayCount <= 7;
  // Sunrise/sunset ticks per day: clear up to about two months; on longer ranges they would just
  // merge into a wash, so only the night bands remain.
  const suns = dayCount <= 62 ? sunMarkers(weather, startMs, endMs) : [];

  const bandsHTML = bands.map(([a, b]) =>
    `<div class="wx-night" style="left:${Math.max(0, xOf(a)).toFixed(2)}%;width:${(Math.min(100, xOf(b)) - Math.max(0, xOf(a))).toFixed(2)}%"></div>`).join('');
  const sunHTML = suns.map((m) => {
    const mark = showIcons
      ? `<span class="wx-sunmark is-${m.type}">${m.type === 'rise' ? icon('sun', 12) : sunsetSVG(12)}</span>`
      : '';
    return `<div class="wx-sunline is-${m.type}" style="left:${m.x.toFixed(2)}%">${mark}</div>`;
  }).join('');

  const humSegs = hScale ? segments(points, 'humidity_pct', xOf, (v) => yPct(v, hScale)) : [];
  const tempSegs = tScale ? segments(points, 'temperature_c', xOf, (v) => yPct(v, tScale)) : [];
  const linesHTML = [
    ...humSegs.map((seg) => `<polyline class="wx-line wx-hum" vector-effect="non-scaling-stroke" points="${polylinePoints(seg)}"/>`),
    ...tempSegs.map((seg) => `<polyline class="wx-line wx-temp" vector-effect="non-scaling-stroke" points="${polylinePoints(seg)}"/>`),
  ].join('');

  let nowHTML = '';
  if (isNum(nowMs) && nowMs >= startMs && nowMs < endMs) {
    nowHTML = `<div class="wx-nowline" style="left:${xOf(nowMs).toFixed(2)}%"><span class="wx-nowtag">Now</span></div>`;
  }

  // Text for assistive tech: the shape of the data in words, where colour cannot carry it.
  const tempExtent = tempVals.length ? extent(tempVals) : null;
  const humExtent = humVals.length ? extent(humVals) : null;
  const said = [];
  if (tempExtent) said.push(`Temperature ${fmtTemp(tempExtent.min)} to ${fmtTemp(tempExtent.max)}`);
  if (humExtent) said.push(`humidity ${Math.round(humExtent.min)}% to ${Math.round(humExtent.max)}%`);
  if (mode === 'today') {
    const rise = suns.find((m) => m.type === 'rise');
    const set = suns.find((m) => m.type === 'set');
    if (rise && set) said.push(`sunrise ${fmtTime(rise.t)}, sunset ${fmtTime(set.t)}`);
  }
  const summary = `Hourly weather ${periodLabel}. ${said.join('. ')}. Use left and right arrow keys to read hourly values.`;

  const html = `
    <div class="wx-graph">
      <div class="wx-y wx-y-left" aria-hidden="true">${yLabels(tScale, '°C')}</div>
      <div class="wx-plot">
        <div class="wx-bands" aria-hidden="true">${bandsHTML}</div>
        <div class="wx-grid" aria-hidden="true"><i style="top:0%"></i><i style="top:50%"></i><i style="top:100%"></i></div>
        <div class="wx-suns" aria-hidden="true">${sunHTML}</div>
        <svg class="wx-svg" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">${linesHTML}</svg>
        ${nowHTML}
        <div class="wx-cursor" data-wx-cursor hidden></div>
        <span class="wx-dot is-temp" data-wx-dot="temp" hidden></span>
        <span class="wx-dot is-hum" data-wx-dot="hum" hidden></span>
        <div class="wx-hit" tabindex="0" role="img" data-wx-hit data-wx-focus="hit" aria-label="${esc(summary)}"></div>
      </div>
      <div class="wx-y wx-y-right" aria-hidden="true">${yLabels(hScale, '%')}</div>
      <div class="wx-x" aria-hidden="true">${ticksHTML}</div>
    </div>`;

  return {
    empty: false, html, summary, points, startMs, endMs, tScale, hScale,
    hasTemp: Boolean(tempExtent), hasHum: Boolean(humExtent), hasNight: bands.length > 0,
    suns, tempExtent, humExtent,
  };
}

function legendHTML(graph) {
  const items = [];
  if (graph.hasTemp) items.push('<span class="wx-key"><span class="wx-swatch is-temp" aria-hidden="true"></span>Temperature</span>');
  if (graph.hasHum) items.push('<span class="wx-key"><span class="wx-swatch is-hum" aria-hidden="true"></span>Humidity</span>');
  if (graph.hasNight) items.push('<span class="wx-key"><span class="wx-swatch is-night" aria-hidden="true"></span>Night</span>');
  if (graph.suns.some((m) => m.type === 'rise')) {
    items.push(`<span class="wx-key"><span class="wx-key-ico is-rise" aria-hidden="true">${icon('sun', 14)}</span>Sunrise</span>`);
  }
  if (graph.suns.some((m) => m.type === 'set')) {
    items.push(`<span class="wx-key"><span class="wx-key-ico is-set" aria-hidden="true">${sunsetSVG(14)}</span>Sunset</span>`);
  }
  return items.length ? `<div class="wx-legend">${items.join('')}</div>` : '';
}

function noteHTML() {
  return `<div class="wx-note">${icon('alert', 16)}<span>Couldn’t refresh weather just now. Readings may be out of date.</span></div>`;
}

function nearestHour(hours, t) {
  let best = null;
  let bestD = Infinity;
  for (const h of hours) {
    if (!isNum(h.temperature_c) && !isNum(h.humidity_pct)) continue;
    const d = Math.abs(h.t - t);
    if (d < bestD) { best = h; bestD = d; }
  }
  return best;
}

function nearestIndex(points, t) {
  if (!points.length) return -1;
  let lo = 0;
  let hi = points.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid].t < t) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(points[lo - 1].t - t) < Math.abs(points[lo].t - t)) return lo - 1;
  return lo;
}

// ── Today and Over time cards ───────────────────────────────────────────────────────────

function placeLabel(loc) {
  if (!loc) return '';
  const parts = [];
  for (const part of [loc.name, loc.admin1, loc.country]) {
    if (!part) continue;
    const text = String(part).trim();
    if (!text || parts.some((p) => p.toLowerCase() === text.toLowerCase())) continue;
    parts.push(text);
  }
  return parts.join(', ');
}

function dayInfo(weather, dateStr) {
  const list = (weather && weather.days) || [];
  return list.find((d) => d.date === dateStr) || (list.length === 1 ? list[0] : null);
}

function emptyHTML(title, body) {
  return `
    <div class="wx-empty">
      <span class="wx-empty-dot" aria-hidden="true">${icon('thermometer', 24)}</span>
      <div>
        <div class="wx-empty-title">${esc(title)}</div>
        <div class="wx-empty-body">${esc(body)}</div>
      </div>
    </div>`;
}

function todayHTML(s) {
  const w = s.weather;
  const loc = w.location;
  const place = placeLabel(loc);
  const day = s.day;
  const todayStr = ymd(day);
  const dates = s.today ? Array.from({ length: CHIP_DAYS }, (_, i) => addDays(day, i)) : [];
  let sel = s.today ? s.selected : todayStr;
  if (s.today && (!sel || !dates.some((d) => ymd(d) === sel))) {
    sel = todayStr;
    s.selected = sel;
  }
  const selDay = s.today ? (dates.find((d) => ymd(d) === sel) || day) : day;
  const selIsToday = s.today && sel === todayStr;
  const startMs = selDay.getTime();
  const endMs = addDays(selDay, 1).getTime();
  const hours = visibleHours(w, startMs, endMs);
  const hasAny = hours.some((h) => isNum(h.temperature_c) || isNum(h.humidity_pct));

  let big = '–';
  let sub = '';
  if (selIsToday) {
    const pick = nearestHour(hours, s.now);
    if (pick) {
      big = fmtTemp(pick.temperature_c);
      sub = `Nearest hour ${fmtTime(pick.t)} · Humidity ${fmtHum(pick.humidity_pct)}`;
    } else {
      sub = 'No readings yet';
    }
  } else {
    const tv = hours.map((h) => h.temperature_c).filter(isNum);
    const hv = hours.map((h) => h.humidity_pct).filter(isNum);
    const prefix = s.today ? '' : `${fmtShortDay(selDay)} · `;
    if (tv.length) {
      big = `${fmtTempRound(Math.max(...tv))} / ${fmtTempRound(Math.min(...tv))}`;
      sub = `${prefix}High / low${hv.length ? ` · Humidity ${humRange(hv)}` : ''}`;
    } else if (hv.length) {
      big = humRange(hv);
      sub = `${prefix}Humidity range`;
    } else {
      sub = s.today ? 'No readings' : `${prefix}No readings`;
    }
  }

  const chipsHTML = s.today ? `
    <div class="wx-days" role="group" aria-label="Day">
      ${dates.map((d, i) => {
        const key = ymd(d);
        const name = i === 0 ? 'Today' : fmtWeekday(d);
        const full = i === 0 ? `Today, ${fmtShortDay(d)}` : fmtShortDay(d);
        return `<button type="button" class="wx-day" data-wx-day="${esc(key)}" data-wx-focus="day:${esc(key)}" aria-pressed="${key === sel}" aria-label="${esc(full)}">${esc(name)}</button>`;
      }).join('')}
    </div>` : '';

  const dayName = selIsToday ? 'today' : fmtShortDay(selDay);
  let graph = null;
  let body = '';
  if (!hasAny) {
    body = emptyHTML('No hourly weather yet', `Hourly readings for ${dayName} will appear here once weather data is available.`);
  } else {
    graph = buildGraph(w, {
      startMs, endMs, mode: 'today', nowMs: selIsToday ? s.now : null,
      periodLabel: `for ${selIsToday ? 'today' : fmtShortDay(selDay)}`,
    });
    if (graph.empty) {
      graph = null;
      body = emptyHTML('No hourly weather yet', `Hourly readings for ${dayName} will appear here once weather data is available.`);
    } else {
      const info = dayInfo(w, ymd(selDay));
      const riseMs = msOf(info && info.sunrise);
      const setMs = msOf(info && info.sunset);
      const sunTimes = [];
      if (riseMs != null) sunTimes.push(`<span class="wx-sun-item is-rise">${icon('sun', 14)}Sunrise ${esc(fmtTime(riseMs))}</span>`);
      if (setMs != null) sunTimes.push(`<span class="wx-sun-item is-set">${sunsetSVG(14)}Sunset ${esc(fmtTime(setMs))}</span>`);
      body = `
        <div class="wx-bar">
          <span class="wx-hint">Hover or tap for hourly readings</span>
          <span class="wx-readout" data-wx-readout aria-live="polite"></span>
        </div>
        ${graph.html}
        ${sunTimes.length ? `<div class="wx-sun-times">${sunTimes.join('')}</div>` : ''}
        ${legendHTML(graph)}`;
    }
  }

  const html = `
    <header class="wx-head">
      <span class="chip chip-40 wx-chip" data-ev="feed">${icon('thermometer', 24)}</span>
      <div class="wx-head-text">
        <h2 id="weather-title">Weather</h2>
        <div class="wx-place" title="${esc(place)}">${esc(place)}</div>
      </div>
      <div class="wx-now">
        <div class="wx-big">${esc(big)}</div>
        <div class="wx-sub">${esc(sub)}</div>
      </div>
    </header>
    ${chipsHTML}
    ${body}
    ${w.error ? noteHTML() : ''}`;
  return { html, graph };
}

function trendsHTML(s) {
  const w = s.weather;
  const loc = w && w.location;
  const today = startOfDay(new Date(s.now));
  if (!loc) {
    const html = `
      <header class="wx-head">
        <span class="chip chip-40 wx-chip" data-ev="feed">${icon('thermometer', 24)}</span>
        <div class="wx-head-text">
          <h2 id="weather-trends-title">Weather</h2>
          <div class="wx-place">Home location</div>
        </div>
      </header>
      <div class="wx-prompt">
        ${emptyHTML('No home location set', 'Set a home location in Settings to chart hourly weather.')}
        <button type="button" class="btn btn-secondary wx-prompt-btn" data-view="settings">Open Settings</button>
      </div>
      ${w.error ? noteHTML() : ''}`;
    return { html, graph: null };
  }

  const place = placeLabel(loc);
  const days = Array.isArray(s.days) && s.days.length ? s.days.map((d) => startOfDay(d)) : [today];
  const startMs = startOfDay(days[0]).getTime();
  const endMs = addDays(today, 1).getTime();
  const graph = startMs < endMs
    ? buildGraph(w, {
      startMs, endMs, mode: 'trends',
      periodLabel: `from ${fmtShortDay(new Date(startMs))} to ${fmtShortDay(new Date(endMs - 1))}`,
    })
    : { empty: true };

  let big = '–';
  let sub = 'No readings';
  let body = '';
  if (graph.empty) {
    body = emptyHTML('No hourly weather yet', 'Hourly readings for this range will appear here once weather data is available.');
  } else {
    const t = graph.tempExtent;
    const h = graph.humExtent;
    if (t) {
      big = `${Math.round(t.min)}–${Math.round(t.max)}°C`;
      sub = h ? `Low to high · Humidity ${Math.round(h.min)}–${Math.round(h.max)}%` : 'Low to high';
    } else if (h) {
      big = `${Math.round(h.min)}–${Math.round(h.max)}%`;
      sub = 'Humidity range';
    }
    body = `
      <div class="wx-bar">
        <span class="wx-hint">Hover or tap for hourly readings</span>
        <span class="wx-readout" data-wx-readout aria-live="polite"></span>
      </div>
      ${graph.html}
      ${legendHTML(graph)}`;
  }

  const html = `
    <header class="wx-head">
      <span class="chip chip-40 wx-chip" data-ev="feed">${icon('thermometer', 24)}</span>
      <div class="wx-head-text">
        <h2 id="weather-trends-title">Weather</h2>
        <div class="wx-place" title="${esc(place)}">${esc(place)}</div>
      </div>
      <div class="wx-now">
        <div class="wx-big">${esc(big)}</div>
        <div class="wx-sub">${esc(sub)}</div>
      </div>
    </header>
    ${body}
    ${w.error ? noteHTML() : ''}`;
  return { html, graph: graph.empty ? null : graph };
}

function paintToday(host, s) {
  const w = s.weather;
  if (!w || !w.location) {
    host.hidden = true;
    s.graph = null;
    setHostHTML(host, s, '');
    return;
  }
  host.hidden = false;
  const { html, graph } = todayHTML(s);
  s.graph = graph;
  setHostHTML(host, s, html);
  applyActive(host, s);
}

function paintTrends(host, s) {
  const w = s.weather;
  if (!w) {
    host.hidden = true;
    s.graph = null;
    setHostHTML(host, s, '');
    return;
  }
  host.hidden = false;
  const { html, graph } = trendsHTML(s);
  s.graph = graph;
  setHostHTML(host, s, html);
  applyActive(host, s);
}

// ── Hover, tap and keyboard readout ─────────────────────────────────────────────────────

function defaultPointT(s) {
  const g = s.graph;
  if (!g || !g.points.length) return s.now;
  if (isNum(s.now) && s.now >= g.startMs && s.now <= g.endMs) return s.now;
  return g.points[Math.floor((g.points.length - 1) / 2)].t;
}

function showPoint(host, s, t) {
  const g = s.graph;
  if (!g || !g.points || !g.points.length) return;
  const idx = nearestIndex(g.points, t);
  if (idx < 0) return;
  const p = g.points[idx];
  s.activeT = p.t;
  const x = ((p.t - g.startMs) / (g.endMs - g.startMs)) * 100;
  const cursor = host.querySelector('[data-wx-cursor]');
  if (cursor) {
    cursor.hidden = false;
    cursor.style.left = `${x.toFixed(3)}%`;
  }
  const dot = (name, val, scale) => {
    const el = host.querySelector(`[data-wx-dot="${name}"]`);
    if (!el) return;
    if (scale && isNum(val)) {
      el.hidden = false;
      el.style.left = `${x.toFixed(3)}%`;
      el.style.top = `${yPct(val, scale).toFixed(3)}%`;
    } else {
      el.hidden = true;
    }
  };
  dot('temp', p.temperature_c, g.tScale);
  dot('hum', p.humidity_pct, g.hScale);
  const readout = host.querySelector('[data-wx-readout]');
  if (readout) {
    const when = s.mode === 'trends'
      ? `${fmtWeekday(p.t)} ${new Date(p.t).getDate()} · ${fmtTime(p.t)}`
      : fmtTime(p.t);
    readout.textContent = `${when} · ${fmtTemp(p.temperature_c)} · ${fmtHum(p.humidity_pct)}`;
  }
}

function clearActive(host, s) {
  s.activeT = null;
  const cursor = host.querySelector('[data-wx-cursor]');
  if (cursor) cursor.hidden = true;
  host.querySelectorAll('[data-wx-dot]').forEach((el) => { el.hidden = true; });
  const readout = host.querySelector('[data-wx-readout]');
  if (readout) readout.textContent = '';
}

function applyActive(host, s) {
  if (s.activeT == null || !s.graph || !s.graph.points || !s.graph.points.length) return;
  const g = s.graph;
  if (s.activeT < g.startMs || s.activeT > g.endMs) { clearActive(host, s); return; }
  showPoint(host, s, s.activeT);
}

function onPointer(host, s, event) {
  if (!s.graph || !s.graph.points || !s.graph.points.length) return;
  const hit = event.target && event.target.closest ? event.target.closest('.wx-hit') : null;
  if (!hit) return;
  if (event.type === 'pointerdown' && event.button !== undefined && event.button !== 0) return;
  const rect = hit.getBoundingClientRect();
  if (!rect.width) return;
  const frac = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
  const g = s.graph;
  showPoint(host, s, g.startMs + frac * (g.endMs - g.startMs));
}

function bindHost(host, s) {
  if (s.bound) return;
  s.bound = true;
  host.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-wx-day]');
    if (!chip || s.mode !== 'today') return;
    s.selected = chip.dataset.wxDay;
    s.activeT = null;
    paintToday(host, s);
  });
  host.addEventListener('pointerdown', (event) => onPointer(host, s, event));
  host.addEventListener('pointermove', (event) => onPointer(host, s, event));
  host.addEventListener('pointerup', (event) => onPointer(host, s, event));
  host.addEventListener('pointerleave', (event) => {
    if (event.pointerType === 'mouse') clearActive(host, s);
  });
  host.addEventListener('pointercancel', () => clearActive(host, s));
  host.addEventListener('focusin', (event) => {
    if (!event.target.closest || !event.target.closest('[data-wx-hit]')) return;
    if (s.graph && s.graph.points && s.graph.points.length && s.activeT == null) {
      showPoint(host, s, defaultPointT(s));
    }
  });
  host.addEventListener('focusout', (event) => {
    if (event.target.closest && event.target.closest('[data-wx-hit]')) clearActive(host, s);
  });
  host.addEventListener('keydown', (event) => {
    const hit = event.target.closest ? event.target.closest('[data-wx-hit]') : null;
    if (!hit || !s.graph || !s.graph.points || !s.graph.points.length) return;
    const pts = s.graph.points;
    const cur = nearestIndex(pts, s.activeT == null ? defaultPointT(s) : s.activeT);
    let next = null;
    if (event.key === 'ArrowLeft') next = Math.max(0, cur - 1);
    else if (event.key === 'ArrowRight') next = Math.min(pts.length - 1, cur + 1);
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = pts.length - 1;
    else if (event.key === 'Escape') { clearActive(host, s); return; }
    if (next == null) return;
    event.preventDefault();
    showPoint(host, s, pts[next].t);
  });
}

// opts: { weather, day, today, now } — called from app.js's renderToday.
export function renderTodayWeather(host, opts = {}) {
  if (!host) return;
  const s = hostState(host);
  s.mode = 'today';
  s.weather = opts.weather || null;
  s.day = startOfDay(opts.day || new Date(opts.now ?? Date.now()));
  s.today = Boolean(opts.today);
  s.now = opts.now ?? Date.now();
  bindHost(host, s);
  paintToday(host, s);
}

// opts: { weather, days, range, now } — called from app.js's loadTrends apply step.
export function renderTrendsWeather(host, opts = {}) {
  if (!host) return;
  const s = hostState(host);
  s.mode = 'trends';
  s.weather = opts.weather || null;
  s.days = Array.isArray(opts.days) ? opts.days : [];
  s.range = opts.range ?? null;
  s.now = opts.now ?? Date.now();
  bindHost(host, s);
  paintTrends(host, s);
}

// ── Settings: weather location ──────────────────────────────────────────────────────────

const ws = {
  host: null,
  saved: null,
  options: [],     // places currently in the select
  selectedKey: '', // key of the selected option, or '' for the placeholder
  seq: 0,          // search sequence: only the newest response is applied
  pending: 0,      // searches in flight
  timer: 0,
  busy: false,
};

const placeKey = (loc) => (loc.place_id != null
  ? `id:${loc.place_id}`
  : ['geo', loc.latitude, loc.longitude, loc.name, loc.country_code || loc.country || ''].join(':'));

const placeBody = (loc) => ({
  place_id: loc.place_id ?? null,
  name: loc.name,
  admin1: loc.admin1 ?? null,
  country: loc.country ?? null,
  country_code: loc.country_code ?? null,
  latitude: loc.latitude,
  longitude: loc.longitude,
  timezone: loc.timezone,
});

const wsEl = (sel) => (ws.host ? ws.host.querySelector(sel) : null);

function wsAlert(message) {
  const box = wsEl('[data-wx-alert]');
  if (!box) return;
  box.hidden = !message;
  const text = message || '';
  if (box.textContent !== text) box.textContent = text;
}

function wsHint(message) {
  const el = wsEl('[data-wx-hint]');
  if (el && el.textContent !== message) el.textContent = message;
}

function wsSyncSummary() {
  const el = wsEl('[data-wx-current]');
  if (!el) return;
  if (ws.saved) {
    el.textContent = `Using ${placeLabel(ws.saved)}`;
    el.classList.remove('is-none');
  } else {
    el.textContent = 'No home location set.';
    el.classList.add('is-none');
  }
}

function wsSyncButtons() {
  const save = wsEl('[data-wx-save]');
  const remove = wsEl('[data-wx-remove]');
  if (save) save.disabled = ws.busy;
  if (remove) remove.disabled = ws.busy || !ws.saved;
}

function wsRenderOptions() {
  const sel = wsEl('[data-wx-select]');
  if (!sel) return;
  if (ws.selectedKey && !ws.options.some((o) => placeKey(o) === ws.selectedKey)) ws.selectedKey = '';
  const opts = [];
  if (!ws.options.length) {
    opts.push('<option value="">No places found</option>');
  } else {
    if (!ws.selectedKey) opts.push('<option value="">Select a place…</option>');
    for (const loc of ws.options) {
      const key = placeKey(loc);
      opts.push(`<option value="${esc(key)}">${esc(placeLabel(loc))}</option>`);
    }
  }
  sel.innerHTML = opts.join('');
  sel.value = ws.selectedKey || '';
  if (sel.value !== (ws.selectedKey || '')) {
    ws.selectedKey = '';
    sel.value = '';
  }
}

function wsBuild(host) {
  host.innerHTML = `
    <section class="panel wx-settings" aria-labelledby="wx-set-title">
      <h2 id="wx-set-title">Weather location</h2>
      <p class="wx-set-note">Gives hourly temperature, humidity and daylight for Today and Over time.</p>
      <form class="wx-loc-form" novalidate>
        <p class="wx-current is-none" data-wx-current>Checking home location…</p>
        <div class="field">
          <label for="wx-search">Search for a city or town</label>
          <input id="wx-search" class="input" type="search" name="q" placeholder="e.g. Melbourne" autocomplete="off" autocapitalize="words" spellcheck="false" data-wx-search aria-describedby="wx-search-hint">
          <div class="field-hint" id="wx-search-hint" data-wx-hint>Type to search, or pick from the list.</div>
        </div>
        <div class="field">
          <label for="wx-place">Place</label>
          <select id="wx-place" class="input wx-select" data-wx-select aria-describedby="wx-place-hint">
            <option value="">Loading places…</option>
          </select>
          <div class="field-hint" id="wx-place-hint">Used for the weather on Today and Over time.</div>
        </div>
        <div class="set-alert" role="alert" data-wx-alert hidden></div>
        <div class="wx-actions">
          <button type="submit" class="btn btn-primary" data-wx-save>Save</button>
          <button type="button" class="btn btn-secondary" data-wx-remove disabled>Remove location</button>
        </div>
      </form>
    </section>`;
  ws.host = host;
  ws.saved = null;
  ws.options = [];
  ws.selectedKey = '';
  ws.seq = 0;
  ws.pending = 0;
  clearTimeout(ws.timer);
  ws.busy = false;
  const form = host.querySelector('.wx-loc-form');
  form.addEventListener('submit', wsSave);
  form.addEventListener('input', (event) => {
    if (event.target !== wsEl('[data-wx-search]')) return;
    wsAlert('');
    clearTimeout(ws.timer);
    const q = event.target.value.trim();
    ws.timer = setTimeout(() => wsRunSearch(q), 300);
  });
  form.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.target !== wsEl('[data-wx-search]')) return;
    // Enter in the search box searches straight away rather than saving the current selection.
    event.preventDefault();
    clearTimeout(ws.timer);
    wsRunSearch(event.target.value.trim());
  });
  form.addEventListener('change', (event) => {
    if (event.target !== wsEl('[data-wx-select]')) return;
    ws.selectedKey = event.target.value;
    wsAlert('');
  });
  form.addEventListener('click', (event) => {
    if (event.target.closest('[data-wx-remove]')) wsRemove();
  });
  wsSyncSummary();
  wsSyncButtons();
}

// Apply freshly loaded saved/default locations. While the person is searching, the select is left
// alone so a background refresh (every 30 s on the Settings view) never wipes their choices.
function wsApplyLoaded(defaults) {
  const searchEl = wsEl('[data-wx-search]');
  const searching = (searchEl && searchEl.value.trim() !== '') || ws.pending > 0;
  if (!searching) {
    const options = [...defaults];
    if (ws.saved) {
      const key = placeKey(ws.saved);
      if (!options.some((o) => placeKey(o) === key)) options.unshift(ws.saved);
    }
    ws.options = options;
    const has = (key) => key && options.some((o) => placeKey(o) === key);
    if (!has(ws.selectedKey)) ws.selectedKey = ws.saved ? placeKey(ws.saved) : '';
    wsRenderOptions();
  }
  wsSyncSummary();
  wsSyncButtons();
}

async function wsRunSearch(q) {
  const seq = ++ws.seq;
  ws.pending += 1;
  wsHint(q ? `Searching for “${q}”…` : 'Loading places…');
  try {
    const data = await api.weatherLocations(q);
    ws.pending = Math.max(0, ws.pending - 1);
    if (seq !== ws.seq) return;
    let results = (data && data.results) || [];
    if (!q && ws.saved) {
      const key = placeKey(ws.saved);
      if (!results.some((o) => placeKey(o) === key)) results = [ws.saved, ...results];
    }
    ws.options = results;
    if (!ws.options.some((o) => placeKey(o) === ws.selectedKey)) {
      ws.selectedKey = results.length === 1 ? placeKey(results[0]) : '';
    }
    wsRenderOptions();
    wsAlert('');
    if (!q) wsHint(results.length ? 'Pick a place from the list, or search for another.' : 'No places loaded. Try searching for a city or town.');
    else if (!results.length) wsHint(`No places found for “${q}”. Try a nearby city or town.`);
    else if (results.length === 1) wsHint('One place found.');
    else wsHint(`${results.length} places found. Pick one from the list.`);
  } catch (error) {
    ws.pending = Math.max(0, ws.pending - 1);
    if (seq !== ws.seq) return;
    // Leave the options and selection exactly as they were.
    wsHint('Type to search, or pick from the list.');
    wsAlert(error.message);
  }
}

async function wsSave(event) {
  event.preventDefault();
  if (ws.busy) return;
  wsAlert('');
  const loc = ws.options.find((o) => placeKey(o) === ws.selectedKey);
  if (!loc) {
    wsAlert('Choose a place from the list first.');
    const sel = wsEl('[data-wx-select]');
    if (sel) sel.focus();
    return;
  }
  ws.busy = true;
  wsSyncButtons();
  try {
    const data = await api.saveWeatherLocation(placeBody(loc));
    const saved = (data && data.location) || loc;
    ws.saved = saved;
    const key = placeKey(saved);
    const savedLoc = placeKey(loc);
    ws.options = [saved, ...ws.options.filter((o) => placeKey(o) !== key && placeKey(o) !== savedLoc)];
    ws.selectedKey = key;
    wsRenderOptions();
    wsSyncSummary();
    wsHint('Type to search, or pick from the list.');
    toast('Weather location saved');
    window.dispatchEvent(new CustomEvent('weather-location-changed'));
  } catch (error) {
    wsAlert(error.message);
  } finally {
    ws.busy = false;
    wsSyncButtons();
  }
}

async function wsRemove() {
  if (ws.busy || !ws.saved) return;
  wsAlert('');
  ws.busy = true;
  wsSyncButtons();
  try {
    const data = await api.clearWeatherLocation();
    ws.saved = (data && data.location) || null;
    wsSyncSummary();
    toast('Weather location removed');
    window.dispatchEvent(new CustomEvent('weather-location-changed'));
  } catch (error) {
    wsAlert(error.message);
  } finally {
    ws.busy = false;
    wsSyncButtons();
  }
}

// Load the Settings panel: the saved home location and the curated defaults, in parallel. Never
// throws, so the other Settings panels keep working when weather settings cannot be loaded.
export async function loadWeatherSettings(host) {
  const target = host || $('weather-location');
  if (!target) return;
  try {
    if (ws.host !== target || !target.querySelector('.wx-loc-form')) wsBuild(target);
    const [locRes, defaultsRes] = await Promise.all([
      api.weatherLocation(),
      api.weatherLocations('').catch(() => ({ results: [] })),
    ]);
    ws.saved = locRes && locRes.location ? locRes.location : null;
    wsApplyLoaded((defaultsRes && defaultsRes.results) || []);
  } catch (error) {
    if (ws.host !== target) return;
    wsAlert(error && error.message ? error.message : 'Couldn’t load weather settings.');
    wsSyncSummary();
    wsSyncButtons();
    if (!ws.options.length) {
      const sel = wsEl('[data-wx-select]');
      if (sel) sel.innerHTML = '<option value="">Couldn’t load places</option>';
    }
  }
}

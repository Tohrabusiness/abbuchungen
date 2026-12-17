/* Server-Monitor – Web-App
 * Fragt alle 3 s den aktuellen Zustand ab, alle 30 s den Verlauf.
 * Antwortet der Server nicht, wird er als "Offline" angezeigt. */
'use strict';

const POLL_MS = 1000;
const HISTORY_MS = 30000;
const $ = (id) => document.getElementById(id);

let hours = Number(localStorage.getItem('range') || 24);
let lastOk = null;      // Zeitpunkt der letzten erfolgreichen Antwort
let last = null;        // letzter Status
let history = null;
const fanMax = {};    // höchste gesehene Drehzahl je Lüfter, für die Balken

/* ------------------------------------------------------------ Formatierung */

const nf = (d) => new Intl.NumberFormat('de-DE', { minimumFractionDigits: d, maximumFractionDigits: d });
const fmt = (v, d = 0) => (v == null || Number.isNaN(v) ? '–' : nf(d).format(v));
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function bytes(b, d = 1) {
  if (b == null) return '–';
  const u = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let i = 0;
  while (Math.abs(b) >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${fmt(b, i < 2 ? 0 : d)} ${u[i]}`;
}
const rate = (b) => (b == null ? '–' : `${bytes(b)}/s`);

function duration(sec) {
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d) return `${d} T ${h} Std`;
  if (h) return `${h} Std ${m} Min`;
  if (m) return `${m} Min`;
  return `${sec} s`;
}
const clock = (t) => new Date(t * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' });
const dateTime = (t) => new Date(t * 1000).toLocaleString('de-DE', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
const level = (p) => (p >= 90 ? 'bad' : p >= 75 ? 'warn' : '');

/* ------------------------------------------------------------ Netzwerk */

async function api(path) {
  const headers = {};
  const token = localStorage.getItem('token');
  if (token) headers.Authorization = `Bearer ${token}`;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 6000);
  try {
    const res = await fetch(path, { headers, cache: 'no-store', signal: ctrl.signal });
    if (res.status === 401) {
      const t = prompt('Zugriffsschlüssel für den Server-Monitor (steht in config.json unter "token"):');
      if (t) { localStorage.setItem('token', t.trim()); return api(path); }
      throw new Error('Kein Zugriff');
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

let polling = false;  // bei langsamem Netz nicht mehrere Abfragen übereinander stapeln
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const s = await api('api/status');
    if (s.starting) return;
    last = s;
    lastOk = Date.now();
    // Messwerte älter als 30 s: Monitor hängt, obwohl der Webserver antwortet
    const stale = Date.now() / 1000 - s.time > 30;
    setOnline(!stale, stale ? `Letzte Messung ${clock(s.time)} Uhr – Messung hängt` : '');
    if (s.host.net && s.host.net.mac) localStorage.setItem('net', JSON.stringify(s.host.net));
    const pend = JSON.parse(localStorage.getItem('power-pending') || 'null');
    if (pend && pend.action === 'reboot' && s.host.boot * 1000 > pend.at - 60000) localStorage.removeItem('power-pending');
    render(s);
  } catch (e) {
    const pend = JSON.parse(localStorage.getItem('power-pending') || 'null');
    if (pend && Date.now() - pend.at < 3 * 3600 * 1000) {
      return setOnline(false, pend.action === 'reboot'
        ? `Neustart läuft seit ${new Date(pend.at).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })} Uhr – die App meldet sich, sobald er wieder da ist.`
        : `Heruntergefahren um ${new Date(pend.at).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })} Uhr. Einschalten: oben rechts auf ⏻ tippen.`);
    }
    setOnline(false, lastOk
      ? `Zuletzt erreichbar: ${new Date(lastOk).toLocaleTimeString('de-DE')} Uhr (vor ${duration((Date.now() - lastOk) / 1000)})`
      : 'Noch keine Verbindung seit dem Öffnen der App.');
  } finally {
    polling = false;
  }
}

async function loadHistory() {
  try {
    const [h, e] = await Promise.all([api(`api/history?hours=${hours}`), api('api/energy?days=14')]);
    history = h;
    renderCharts();
    renderEnergy(e);
  } catch (_) { /* Offline-Anzeige übernimmt poll() */ }
}

function setOnline(ok, text) {
  const pill = $('status');
  pill.dataset.state = ok ? 'ok' : 'bad';
  $('status-text').textContent = ok ? 'Online' : 'Offline';
  $('offline').hidden = ok;
  $('offline-text').textContent = text;
  document.title = ok ? `${last?.host?.name || 'Server'} · Online` : '⚠︎ Offline · Server-Monitor';
}

/* ------------------------------------------------------------ Anzeige */

function tile(label, value, unit, foot, pct) {
  return `<div class="tile"><div class="label">${esc(label)}</div>
    <div class="value">${value}<small>${esc(unit)}</small></div>
    ${pct != null ? `<div class="meter ${level(pct)}"><i style="width:${Math.min(pct, 100)}%"></i></div>` : ''}
    <div class="foot">${foot || '&nbsp;'}</div></div>`;
}

function render(s) {
  const p = s.power, m = s.memory, c = s.cpu, g = s.gpus[0];
  $('hostinfo').textContent = `${s.host.distro || s.host.os} · läuft seit ${duration(s.host.uptime)} (Start ${dateTime(s.host.boot)})`;

  const kwh = p.today_wh / 1000;
  let tiles = '';
  tiles += tile('Strom jetzt', (p.estimated ? '≈ ' : '') + fmt(p.watts, 0), ' W', esc(p.source));
  tiles += tile('Heute', fmt(kwh, 2), ' kWh', p.price ? `≈ ${fmt(kwh * p.price, 2)} € seit 0 Uhr` : 'seit 0 Uhr');
  tiles += tile('CPU', fmt(c.percent, 0), ' %', [c.temp != null ? `${fmt(c.temp, 0)} °C` : '', c.freq ? `${fmt(c.freq / 1000, 2)} GHz` : ''].filter(Boolean).join(' · '), c.percent);
  tiles += tile('RAM', fmt(m.percent, 0), ' %', `${bytes(m.used)} von ${bytes(m.total)}`, m.percent);
  if (g) tiles += tile('Grafikkarte', fmt(g.util, 0), ' %', [g.temp != null ? `${fmt(g.temp, 0)} °C` : '', g.mem_total ? `VRAM ${bytes(g.mem_used)} / ${bytes(g.mem_total)}` : esc(g.name)].filter(Boolean).join(' · '), g.util ?? 0);
  tiles += tile('Laufzeit', esc(duration(s.host.uptime)), '', `seit ${dateTime(s.host.boot)}`);
  $('tiles').innerHTML = tiles;

  // Strom-Seite: große Zahlen
  $('power-now').innerHTML = `${p.estimated ? '≈ ' : ''}${fmt(p.watts, 0)}<small>W</small>`;
  $('power-today').innerHTML = `${fmt(kwh, 2)}<small>kWh</small>`;
  $('power-cost').textContent = p.price ? `≈ ${fmt(kwh * p.price, 2)} € seit 0 Uhr` : 'seit 0 Uhr';

  $('power-parts').innerHTML = p.estimated
    ? (p.parts || []).map((x) => `<div class="row wrap"><span class="name">${esc(x.name)}
        <span class="tag${x.measured ? ' measured' : ''}">${x.measured ? 'gemessen' : 'geschätzt'}</span></span>
        <span class="val">${fmt(x.watts, 0)} W</span></div>`).join('') +
      `<div class="row total"><span class="name">Gesamt aus der Steckdose</span><span class="val">≈ ${fmt(p.watts, 0)} W</span></div>`
    : `<div class="row"><span class="name">Ganzer PC <span class="tag measured">gemessen</span></span><span class="val">${fmt(p.watts, 0)} W</span></div>`;
  $('power-source').textContent = p.estimated
    ? 'Linux kann von selbst nur den Prozessor messen, der Rest ist geschätzt. Genau wird es mit einer Messsteckdose (Shelly oder Tasmota), die sich in der config.json eintragen lässt.'
    : '';

  // Lüfter
  const fans = s.fans || [];
  const boardFans = fans.some((f) => f.group === 'Mainboard');
  $('fans').innerHTML = fans.map((f) => {
    const spinning = f.rpm == null ? (f.pct ?? 0) > 0 : f.rpm > 0;
    fanMax[f.chip + f.name] = Math.max(fanMax[f.chip + f.name] || 0, f.rpm || 0, 1500);
    const bar = f.pct != null ? f.pct : ((f.rpm || 0) / fanMax[f.chip + f.name]) * 100;
    const val = [f.rpm != null ? `${fmt(f.rpm, 0)} U/min` : '', f.pct != null ? `${fmt(f.pct, 0)} %` : ''].filter(Boolean).join(' · ');
    return `<div class="row${spinning ? '' : ' off'}"><span class="name">${esc(f.name)} <span class="tag">${esc(f.group)}</span></span>
      <span class="val">${spinning ? val : 'steht'}</span>
      <div class="meter"><i style="width:${Math.min(bar, 100)}%"></i></div></div>`;
  }).join('') + (boardFans ? '' : `<p class="hint">${fans.length ? 'Die Lüfter am Mainboard (CPU- und Gehäuselüfter) fehlen noch' : 'Noch keine Lüfter gefunden'}: Linux braucht dafür den passenden Treiber für den Sensor-Chip des Mainboards. Einrichten mit: <code>sudo dnf install lm_sensors</code> und <code>sudo sensors-detect --auto</code></p>`);

  // Grafikkarten
  $('gpus').innerHTML = s.gpus.map((x) => {
    const vp = x.mem_total ? (100 * x.mem_used) / x.mem_total : null;
    const missing = [x.power == null ? 'Stromaufnahme' : '', x.fan == null && x.fan_rpm == null ? 'Lüfter' : ''].filter(Boolean);
    return `<div class="sec-row"><h2 class="sec">Grafikkarte</h2><span class="sec-note">${esc(x.name)}</span></div>
      <div class="card list">
        <div class="row"><span class="name">Auslastung</span><span class="val">${fmt(x.util, 0)} %</span>
          <div class="meter ${level(x.util)}"><i style="width:${x.util || 0}%"></i></div></div>
        ${vp != null ? `<div class="row"><span class="name">Grafikspeicher</span><span class="val">${bytes(x.mem_used)} / ${bytes(x.mem_total)}</span>
          <div class="meter ${level(vp)}"><i style="width:${vp}%"></i></div></div>` : ''}
        ${x.temp != null ? `<div class="row"><span class="name">Temperatur</span><span class="val">${fmt(x.temp, 0)} °C</span></div>` : ''}
        ${x.power != null ? `<div class="row"><span class="name">Strom</span><span class="val">${fmt(x.power, 0)} W${x.power_limit ? ` / ${fmt(x.power_limit, 0)} W` : ''}</span></div>` : ''}
        ${x.fan != null || x.fan_rpm != null ? `<div class="row"><span class="name">Lüfter</span><span class="val">${[x.fan != null ? `${fmt(x.fan, 0)} %` : '', x.fan_rpm != null ? `${fmt(x.fan_rpm, 0)} U/min` : ''].filter(Boolean).join(' · ')}</span></div>` : ''}
      </div>
      ${missing.length ? `<p class="hint">${missing.join(' und ')} meldet der Treiber dieser Karte nicht.</p>` : ''}
      ${x.hint ? `<p class="hint">${esc(x.hint)}</p>` : ''}`;
  }).join('');

  // Speicher
  $('disks').innerHTML = s.disks.map((d) => `<div class="row">
      <span class="name">${esc(d.mount)} <span class="tag">${esc(d.fs)}</span></span>
      <span class="val">${bytes(d.used)} / ${bytes(d.total)} · ${fmt(d.percent, 0)} %</span>
      <div class="meter ${level(d.percent)}"><i style="width:${d.percent}%"></i></div></div>`).join('') +
    `<div class="row"><span class="name">Lesen / Schreiben</span><span class="val">${rate(s.io.disk_read)} / ${rate(s.io.disk_write)}</span></div>`;

  // System
  $('system').innerHTML = `<div class="kv">
      <div><span>Prozessor</span><b>${esc(c.model || '–')}</b></div>
      <div><span>Kerne / Threads</span><b>${c.physical ?? '–'} / ${c.logical}</b></div>
      <div><span>Last (1 / 5 / 15 Min)</span><b>${c.load.map((x) => fmt(x, 2)).join(' / ')}</b></div>
      <div><span>RAM belegt</span><b>${bytes(m.used)} / ${bytes(m.total)}</b></div>
      <div><span>Swap</span><b>${m.swap_total ? `${bytes(m.swap_used)} / ${bytes(m.swap_total)}` : 'keiner'}</b></div>
      <div><span>Netz ↑ / ↓</span><b>${rate(s.io.net_up)} / ${rate(s.io.net_down)}</b></div>
      <div><span>System</span><b>${esc(s.host.os)}</b></div>
    </div>
    <div class="cores" title="Auslastung je CPU-Thread">${c.cores.map((v, i) =>
      `<div class="core" title="Thread ${i}: ${fmt(v, 0)} %"><i style="height:${v}%"></i><span>${fmt(v, 0)}</span></div>`).join('')}</div>`;

  // Programme
  renderProcs(s);

  // Sensoren wie HWMonitor
  renderSensors(s);
  renderFanCtl(s);

  // Dienste
  $('services-card').hidden = !s.services.length;
  $('services').hidden = !s.services.length;
  $('services').innerHTML = s.services.map((x) => {
    const kind = x.kind === 'docker' ? 'Docker' : x.timer ? 'Zeitplan' : x.kind === 'user' ? 'Benutzer-Dienst' : 'Dienst';
    const detail = x.state && x.state !== 'active' ? x.state : '';
    const sub = [x.desc ? x.name : '', detail].filter(Boolean).map(esc).join(' · ');
    return `<div class="svc ${x.ok ? 'ok' : 'bad'}">
      <span class="ico" aria-hidden="true">${x.ok ? '✓' : '!'}</span>
      <span class="n"><span class="t">${esc(x.desc || x.name)}</span>
        <span class="sub"><span class="tag">${kind}</span>${x.new ? '<span class="tag new">neu</span>' : ''}${sub ? `<span class="unit-name">${sub}</span>` : ''}</span></span>
      <span class="s">${x.timer && x.ok ? 'bereit' : x.ok ? 'läuft' : 'läuft nicht'}</span></div>`;
  }).join('');
}

/* ------------------------------------------------------------ Programme */

let procSort = localStorage.getItem('proc-sort') || 'cpu';
let procMore = false;

function renderProcs(s) {
  const list = [...(s.procs || [])].sort((a, b) => (procSort === 'cpu' ? b.cpu - a.cpu || b.mem - a.mem : b.mem - a.mem));
  const shown = list.slice(0, procMore ? 20 : 6);
  const total = s.memory.total || 1;
  $('procs').innerHTML = shown.map((g) => {
    const pct = procSort === 'cpu' ? g.cpu : (100 * g.mem) / total;
    return `<div class="row proc"><span class="name">${esc(g.name)}${g.count > 1 ? `<small>×${g.count}</small>` : ''}${g.kind !== 'Programm' ? `<span class="tag">${esc(g.kind)}</span>` : ''}</span>
      <span class="val">${fmt(g.cpu, g.cpu < 10 ? 1 : 0)} % · ${bytes(g.mem)}</span>
      <div class="meter ${procSort === 'cpu' ? level(g.cpu) : ''}"><i style="width:${Math.min(pct, 100)}%"></i></div></div>`;
  }).join('') || '<div class="empty">Keine Daten</div>';
  $('procs-more').hidden = list.length <= 6;
  $('procs-more').textContent = procMore ? 'Weniger anzeigen' : 'Mehr anzeigen';
}

document.querySelectorAll('#proc-sort button').forEach((b) => {
  b.classList.toggle('on', b.dataset.k === procSort);
  b.addEventListener('click', () => {
    procSort = b.dataset.k;
    localStorage.setItem('proc-sort', procSort);
    document.querySelectorAll('#proc-sort button').forEach((x) => x.classList.toggle('on', x === b));
    if (last) renderProcs(last);
  });
});
$('procs-more').addEventListener('click', () => { procMore = !procMore; if (last) renderProcs(last); });

/* ------------------------------------------------------------ Sensoren */

const openParts = JSON.parse(localStorage.getItem('sensors-open') || '{}');
const DIGITS = { '°C': 1, V: 2, 'U/min': 0, W: 1, '%': 0, MHz: 0 };

function sensorVal(v, unit) {
  return `${fmt(v, DIGITS[unit] ?? 1)} ${unit}`;
}

function tempClass(v) {
  return v >= 90 ? 'bad' : v >= 80 ? 'warn' : '';
}

function renderSensors(s) {
  const box = $('sensors');
  const list = s.sensors || [];
  if (!list.length) { box.innerHTML = '<div class="empty">Keine Sensoren gefunden.</div>'; return; }
  box.className = 'hw';
  box.innerHTML = list.map((c) => {
    const temps = c.groups.find((g) => g.type === 'temp');
    const peak = temps ? Math.max(...temps.items.map((i) => i.value)) : null;
    const open = openParts[c.id] ?? true;
    const rows = c.groups.map((g) => `<tr class="grp"><td colspan="4">${esc(g.title)}</td></tr>` +
      g.items.map((i) => {
        const cls = g.type === 'temp' ? tempClass(i.value) : '';
        return `<tr><td>${esc(i.name)}</td>
          <td class="cur ${cls}">${cls ? '⚠︎ ' : ''}${sensorVal(i.value, i.unit)}</td>
          <td class="dim">${fmt(i.min, DIGITS[i.unit] ?? 1)}</td>
          <td class="dim ${g.type === 'temp' ? tempClass(i.max) : ''}">${fmt(i.max, DIGITS[i.unit] ?? 1)}</td></tr>`;
      }).join('')).join('');
    return `<details data-id="${esc(c.id)}"${open ? ' open' : ''}>
      <summary><span class="hw-name">${esc(c.name)}</span><span class="hw-model">${esc(c.model || '')}</span>
        ${peak != null ? `<span class="hw-peak ${tempClass(peak)}">${fmt(peak, 0)} °C</span>` : ''}</summary>
      <table><thead><tr><th>Sensor</th><th>Aktuell</th><th>Min</th><th>Max</th></tr></thead><tbody>${rows}</tbody></table>
    </details>`;
  }).join('');
  box.querySelectorAll('details').forEach((d) => d.addEventListener('toggle', () => {
    openParts[d.dataset.id] = d.open;
    localStorage.setItem('sensors-open', JSON.stringify(openParts));
  }));
  $('minmax-since').textContent = `Min und Max seit ${dateTime(s.minmax_since)} Uhr. Ab 80 °C orange, ab 90 °C rot.`;
}

$('minmax-reset').addEventListener('click', async () => {
  const token = localStorage.getItem('token');
  await fetch('api/minmax-reset', { method: 'POST', headers: { 'X-Monitor-Update': '1', ...(token ? { Authorization: `Bearer ${token}` } : {}) } });
  poll();
});

/* ------------------------------------------------------------ Lüftersteuerung */

let fanLayout = '';
const fanBusy = new Set();   // Regler, die gerade bedient werden oder deren Befehl unterwegs ist

async function postJSON(path, body) {
  const token = localStorage.getItem('token');
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'X-Monitor-Update': '1', 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function setFan(row, mode, pct) {
  const id = row.dataset.id;
  const err = row.querySelector('.fc-err');
  err.textContent = '';
  fanBusy.add(id);
  try {
    await postJSON('api/fan', { id, mode, pct });
    await poll();
  } catch (e) {
    err.textContent = e.message;
  } finally {
    fanBusy.delete(id);
  }
}

function renderFanCtl(s) {
  const fc = s.fan_control || { enabled: false, channels: [] };
  const box = $('fanctl');
  const layout = `${fc.enabled}|${fc.channels.map((c) => c.id).join(',')}`;
  if (layout !== fanLayout) {
    fanLayout = layout;
    if (!fc.enabled) {
      box.innerHTML = `<p class="muted" style="margin:0">Die Lüftersteuerung ist ausgeschaltet. Zum Einschalten in <code>/opt/server-monitor/config.json</code> diese Zeile ergänzen:</p>
        <pre class="cmd">"fan_control": true,</pre>
        <p class="hint">Danach unten auf „Aktualisieren“ tippen. Sicherheitsnetz: Mindestdrehzahl, Notfall-Automatik bei Überhitzung, und beim Neustart des Monitors gehen alle Lüfter zurück auf Automatik.</p>`;
      return;
    }
    if (!fc.channels.length) {
      box.innerHTML = '<p class="muted" style="margin:0">Keine steuerbaren Lüfter gefunden. Der Treiber des Mainboard-Sensors muss geladen sein (siehe Lüfter).</p>';
      return;
    }
    box.innerHTML = '<p class="notice" hidden></p>' + fc.channels.map((c) => `<div class="fc" data-id="${esc(c.id)}">
        <div class="fc-head"><span class="name">${esc(c.name)} <span class="tag">${esc(c.group)}</span></span><span class="val fc-live"></span></div>
        <div class="fc-ctl">
          <div class="seg"><button data-mode="auto">Automatik</button><button data-mode="manual">Manuell</button></div>
          <input type="range" min="0" max="100" step="1" data-min="${c.min_pct}" aria-label="Drehzahl ${esc(c.name)}">
          <span class="fc-pct"></span>
        </div>
        <div class="fc-warn"></div>
        <div class="fc-err"></div></div>`).join('') +
      `<p class="hint">Mindestens ${fc.channels.map((c) => `${esc(c.name)} ${c.min_pct} %`).join(', ')}. Notfall: ab ${fc.failsafe_cpu} °C CPU oder ${fc.failsafe_gpu} °C Grafikkarte schaltet die App alle Lüfter sofort zurück auf Automatik, ebenso bei jedem Neustart des Monitors.</p>`;
    box.querySelectorAll('.fc').forEach((row) => {
      const slider = row.querySelector('input');
      const label = row.querySelector('.fc-pct');
      const min = Number(slider.dataset.min);
      row.querySelectorAll('.seg button').forEach((b) => b.addEventListener('click', () => {
        if (b.dataset.mode === 'auto') {
          slider.value = 0;  // sofort sichtbar zurück auf 0
          slider.disabled = true;
          label.textContent = 'Auto';
          setFan(row, 'auto');
        } else {
          // Manuell startet bei der Stufe, mit der der Lüfter gerade läuft: kein Sprung
          const start = Math.max(min, Number(row.dataset.actual) || 50);
          slider.disabled = false;
          slider.value = start;
          label.textContent = `${start} %`;
          setFan(row, 'manual', start);
        }
      }));
      slider.addEventListener('input', () => {
        fanBusy.add(row.dataset.id);
        if (Number(slider.value) < min) slider.value = min;  // Mindestdrehzahl
        label.textContent = `${slider.value} %`;
      });
      slider.addEventListener('change', () => setFan(row, 'manual', Number(slider.value)));
    });
  }
  if (!fc.enabled || !fc.channels.length) return;
  const notice = box.querySelector('.notice');
  notice.hidden = !fc.notice;
  notice.textContent = fc.notice ? `⚠︎ ${fc.notice}` : '';
  for (const c of fc.channels) {
    const row = box.querySelector(`.fc[data-id="${CSS.escape(c.id)}"]`);
    if (!row) continue;
    row.querySelector('.fc-live').textContent = [c.rpm != null ? `${fmt(c.rpm, 0)} U/min` : '', c.pct != null ? `${c.pct} %` : ''].filter(Boolean).join(' · ');
    row.querySelector('.fc-warn').textContent = c.problem ? `⚠︎ ${c.problem}` : '';
    if (fanBusy.has(c.id)) continue;  // Regler nicht unter dem Finger verschieben
    const manual = c.mode === 'manual';
    row.querySelectorAll('.seg button').forEach((b) => b.classList.toggle('on', b.dataset.mode === (manual ? 'manual' : 'auto')));
    const slider = row.querySelector('input');
    row.dataset.actual = c.pct ?? '';
    slider.disabled = !manual;
    slider.value = manual ? Math.max(c.pct ?? 0, c.min_pct) : 0;
    row.querySelector('.fc-pct').textContent = manual ? `${slider.value} %` : 'Auto';
  }
}

/* ------------------------------------------------------------ Diagramme */

const SVG = 'http://www.w3.org/2000/svg';
const tick = (v) => new Intl.NumberFormat('de-DE', { maximumFractionDigits: 2 }).format(v);
const tip = $('tip');

function niceMax(v) {
  if (!v || v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

function showTip(html, x, y) {
  tip.innerHTML = html;
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let left = x + 14, top = y - r.height - 10;
  if (left + r.width > innerWidth - 8) left = x - r.width - 14;
  if (top < 8) top = y + 16;
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}
const hideTip = () => { tip.hidden = true; };

function lineChart(wrap, points, key, { title, unit, digits = 0, max }) {
  const vals = points.map((p) => p[key]).filter((v) => v != null);
  const cur = vals.length ? vals[vals.length - 1] : null;
  const avg = vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
  wrap.innerHTML = `<h3>${esc(title)} <span>Ø ${fmt(avg, digits)} ${unit} · max ${fmt(vals.length ? Math.max(...vals) : null, digits)} ${unit}</span></h3>`;
  if (!vals.length) {
    wrap.insertAdjacentHTML('beforeend', '<div class="empty">Noch keine Daten</div>');
    return;
  }

  const W = Math.max((wrap.clientWidth || 0) - 32, 240), H = 130, L = 40, R = 6, T = 8, B = 20;
  const now = Date.now() / 1000, t0 = now - hours * 3600;
  const yMax = max ?? niceMax(Math.max(...vals) * 1.1);
  const x = (t) => L + ((t - t0) / (now - t0)) * (W - L - R);
  const y = (v) => T + (1 - v / yMax) * (H - T - B);
  const gap = history.bucket * 3 + 15;

  let line = '', area = '', seg = [];
  const flush = () => {
    if (!seg.length) return;
    line += 'M' + seg.map((p) => `${x(p.t).toFixed(1)},${y(p[key]).toFixed(1)}`).join('L');
    area += `M${x(seg[0].t).toFixed(1)},${y(0)}` + seg.map((p) => `L${x(p.t).toFixed(1)},${y(p[key]).toFixed(1)}`).join('') +
      `L${x(seg[seg.length - 1].t).toFixed(1)},${y(0)}Z`;
    seg = [];
  };
  let prev = null;
  for (const p of points) {
    if (p[key] == null || (prev && p.t - prev.t > gap)) flush();
    if (p[key] != null) seg.push(p);
    prev = p;
  }
  flush();

  let grid = '';
  for (const f of [0, 0.5, 1]) {
    const v = yMax * f;
    grid += `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/>` +
      `<text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${tick(v)}</text>`;
  }
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {
    const t = t0 + ((now - t0) * i) / ticks;
    const lbl = hours > 48 ? new Date(t * 1000).toLocaleDateString('de-DE', { weekday: 'short' }) : clock(t);
    grid += `<text x="${x(t)}" y="${H - 4}" text-anchor="${i === 0 ? 'start' : i === ticks ? 'end' : 'middle'}">${lbl}</text>`;
  }

  const svg = document.createElementNS(SVG, 'svg');
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', `${title}, aktuell ${fmt(cur, digits)} ${unit}`);
  svg.innerHTML = `${grid}<path class="area" d="${area}"/><path class="line" d="${line}"/>
    <line class="cross" y1="${T}" y2="${H - B}" visibility="hidden"/><circle class="marker" r="4.5" visibility="hidden"/>`;
  const cross = svg.querySelector('.cross'), marker = svg.querySelector('.marker');
  const withVal = points.filter((p) => p[key] != null);

  svg.addEventListener('pointermove', (ev) => {
    const r = svg.getBoundingClientRect();
    const t = t0 + ((ev.clientX - r.left) / r.width * W - L) / (W - L - R) * (now - t0);
    let best = withVal[0];
    for (const p of withVal) if (Math.abs(p.t - t) < Math.abs(best.t - t)) best = p;
    const px = x(best.t), py = y(best[key]);
    cross.setAttribute('x1', px); cross.setAttribute('x2', px); cross.setAttribute('visibility', 'visible');
    marker.setAttribute('cx', px); marker.setAttribute('cy', py); marker.setAttribute('visibility', 'visible');
    showTip(`<b>${fmt(best[key], digits)} ${unit}</b><br>${hours > 24 ? dateTime(best.t) : clock(best.t)} Uhr`,
      r.left + (px / W) * r.width, r.top + (py / H) * r.height);
  });
  svg.addEventListener('pointerleave', () => {
    cross.setAttribute('visibility', 'hidden'); marker.setAttribute('visibility', 'hidden'); hideTip();
  });
  wrap.appendChild(svg);
}

function renderCharts() {
  if (!history) return;
  const pts = history.points;
  const box = $('charts');
  box.innerHTML = '';
  const defs = [
    ['power', { title: 'Strom', unit: 'W' }],
    ['cpu', { title: 'CPU-Auslastung', unit: '%', max: 100 }],
    ['mem', { title: 'RAM belegt', unit: '%', max: 100 }],
    ['gpu', { title: 'Grafikkarte', unit: '%', max: 100 }],
    ['vram', { title: 'Grafikspeicher (VRAM)', unit: '%', max: 100 }],
    ['temp', { title: 'CPU-Temperatur', unit: '°C' }],
  ];
  // erst alle Felder einhängen, dann messen und zeichnen – sonst stimmt die Breite nicht
  const shown = defs.filter(([key]) => !['gpu', 'vram', 'temp'].includes(key) || pts.some((p) => p[key] != null));
  const wraps = shown.map(() => box.appendChild(Object.assign(document.createElement('div'), { className: 'chart' })));
  shown.forEach(([key, opt], i) => lineChart(wraps[i], pts, key, opt));
}

function renderEnergy(list) {
  const box = $('energy');
  const byDay = Object.fromEntries(list.map((d) => [d.day, d.wh / 1000]));
  const days = [];
  for (let i = 13; i >= 0; i--) {
    const d = new Date();
    d.setDate(d.getDate() - i);
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    days.push({ key, date: d, kwh: byDay[key] ?? null, today: i === 0 });
  }
  const price = last?.power?.price || 0;
  const full = days.filter((d) => d.kwh != null && !d.today);
  const sum = days.reduce((a, d) => a + (d.kwh || 0), 0);
  $('energy-sum').textContent = full.length
    ? `14 Tage: ${fmt(sum, 1)} kWh${price ? ` ≈ ${fmt(sum * price, 2)} €` : ''} · Ø ${fmt(full.reduce((a, d) => a + d.kwh, 0) / full.length, 2)} kWh/Tag`
    : '';
  if (!list.length) { box.innerHTML = '<div class="empty">Noch keine Daten – der Verbrauch wird ab jetzt mitgezählt.</div>'; return; }

  const W = Math.max(box.clientWidth, 260), H = 170, L = 40, R = 4, T = 8, B = 34;
  const yMax = niceMax(Math.max(...days.map((d) => d.kwh || 0)) * 1.1);
  const slot = (W - L - R) / days.length, bw = Math.max(4, slot - 6);
  const y = (v) => T + (1 - v / yMax) * (H - T - B);
  let g = '';
  for (const f of [0, 0.5, 1]) {
    g += `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(yMax * f)}" y2="${y(yMax * f)}"/>` +
      `<text x="${L - 6}" y="${y(yMax * f) + 4}" text-anchor="end">${tick(yMax * f)}</text>`;
  }
  days.forEach((d, i) => {
    const cx = L + slot * i + slot / 2;
    if (d.kwh != null) {
      const top = y(d.kwh), h = Math.max(y(0) - top, 1), r = Math.min(4, bw / 2, h);
      // nur oben abgerundet, unten bündig auf der Grundlinie
      g += `<path class="bar${d.today ? ' today' : ''}" data-i="${i}" d="M${cx - bw / 2},${y(0)}V${top + r}q0,-${r} ${r},-${r}H${cx + bw / 2 - r}q${r},0 ${r},${r}V${y(0)}Z"/>`;
    }
    if (days.length <= 14 && (slot > 26 || i % 2 === 0)) {
      g += `<text x="${cx}" y="${H - 18}" text-anchor="middle">${d.date.toLocaleDateString('de-DE', { weekday: 'short' }).replace('.', '')}</text>` +
        `<text x="${cx}" y="${H - 4}" text-anchor="middle">${d.date.getDate()}.</text>`;
    }
    g += `<rect x="${L + slot * i}" y="${T}" width="${slot}" height="${H - T - B}" fill="transparent" data-i="${i}"/>`;
  });
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Stromverbrauch der letzten 14 Tage">${g}</svg>`;
  const svg = box.firstChild;
  svg.addEventListener('pointermove', (ev) => {
    const i = ev.target.dataset?.i;
    svg.querySelectorAll('.bar.hover').forEach((b) => b.classList.remove('hover'));
    if (i == null) return hideTip();
    const d = days[i];
    svg.querySelector(`.bar[data-i="${i}"]`)?.classList.add('hover');
    showTip(`<b>${d.kwh != null ? `${fmt(d.kwh, 2)} kWh` : 'keine Daten'}</b>${d.kwh != null && price ? ` · ${fmt(d.kwh * price, 2)} €` : ''}<br>` +
      `${d.date.toLocaleDateString('de-DE', { weekday: 'long', day: 'numeric', month: 'long' })}${d.today ? ' (bis jetzt)' : ''}`,
      ev.clientX, ev.clientY);
  });
  svg.addEventListener('pointerleave', () => {
    svg.querySelectorAll('.bar.hover').forEach((b) => b.classList.remove('hover'));
    hideTip();
  });
}

/* ------------------------------------------------------------ Update */

const dateLong = (iso) => new Date(iso).toLocaleString('de-DE', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' });

const notesList = (notes) => `<ul class="notes">${notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul>`;

async function checkUpdate(force) {
  const info = $('update-info'), ver = $('app-version');
  const done = sessionStorage.getItem('update-msg');  // Meldung nach dem Neustart einmal anzeigen
  sessionStorage.removeItem('update-msg');
  info.classList.remove('err');
  try {
    const u = await api(`api/update${force ? '?force=1' : ''}`);
    if (u.error) {
      ver.textContent = '–';
      info.textContent = `Neueste Version unbekannt (${u.error}). „Aktualisieren“ startet die App trotzdem neu.`;
      return;
    }
    const inst = u.installed;
    ver.textContent = inst ? inst.version : 'unbekannt';
    $('app-version-date').textContent = inst ? `vom ${dateLong(inst.date)}` : 'vor dem Versionszähler installiert';
    let html = done ? `<p class="done">${esc(done)}</p>` : '';
    if (u.available && u.newer.length) {
      html += `<h3 class="notes-h">Neu im Update auf ${esc(u.latest.version)}</h3>` +
        u.newer.map((h) => `<div class="notes-v">Version ${esc(h.version)}</div>${notesList(h.notes)}`).join('');
    }
    if (inst) {
      html += `<h3 class="notes-h">Neu in Version ${esc(inst.version)}</h3>${notesList(inst.notes)}`;
    }
    if (!u.available) html += '<p class="hint">Das ist die neueste Version.</p>';
    info.innerHTML = html;
    $('update-badge').hidden = !u.available;
    $('update-badge').textContent = `Update ${u.latest.version}`;
  } catch (e) {
    info.textContent = done || 'Version konnte nicht geprüft werden.';
  }
}

async function doUpdate() {
  const btn = $('update-go'), info = $('update-info');
  btn.disabled = true;
  btn.textContent = 'Aktualisiere …';
  info.classList.remove('err');
  info.textContent = 'Hole die neueste Version und starte neu …';
  const token = localStorage.getItem('token');
  const auth = token ? { Authorization: `Bearer ${token}` } : {};
  try {
    const res = await fetch('api/update', { method: 'POST', headers: { 'X-Monitor-Update': '1', ...auth } });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    sessionStorage.setItem('update-msg', data.updated
      ? `Version ${data.installed.version} installiert und alles neu erkannt.`
      : data.warning
        ? `Neu gestartet und alles neu erkannt. Hinweis: ${data.warning}`
        : 'Neu gestartet und alles neu erkannt. Du hast schon die neueste Version.');
    // warten, bis der neu gestartete Monitor wieder antwortet, dann Seite neu laden
    await new Promise((r) => setTimeout(r, 2500));
    const until = Date.now() + 60000;
    while (Date.now() < until) {
      try {
        const r = await fetch('api/status', { cache: 'no-store', headers: auth });
        if (r.ok && !(await r.json()).starting) { location.reload(); return; }
      } catch (_) { /* startet noch */ }
      await new Promise((r) => setTimeout(r, 1500));
    }
    sessionStorage.removeItem('update-msg');
    throw new Error('Der Monitor antwortet nicht mehr. Prüfen mit: sudo systemctl status server-monitor');
  } catch (e) {
    info.textContent = e.message;
    info.classList.add('err');
    btn.disabled = false;
    btn.textContent = 'Aktualisieren';
  }
}

$('update-go').addEventListener('click', doUpdate);
$('update-badge').addEventListener('click', () => {
  showView('overview');
  $('update-card').scrollIntoView({ behavior: 'smooth' });
});
checkUpdate(false);
setInterval(() => checkUpdate(false), 6 * 3600 * 1000);

/* ------------------------------------------------------------ Ein/Aus */

function renderPowerSheet() {
  const online = $('status').dataset.state === 'ok';
  const canControl = online && last && last.host.power_control;
  $('power-state').textContent = online
    ? `Läuft seit ${duration(last.host.uptime)}`
    : 'Ist gerade nicht erreichbar.';
  $('power-actions').querySelectorAll('button').forEach((b) => { b.disabled = !canControl; });
  $('power-hint').textContent = !online ? 'Neu starten und Herunterfahren gehen nur, solange der PC läuft.'
    : !last.host.power_control ? 'Aus Sicherheitsgründen erst nutzbar, wenn in der config.json ein Zugangsschlüssel (token) gesetzt ist.'
      : 'Lüfter gehen vorher automatisch zurück auf Automatik.';

  const net = (last && last.host.net) || JSON.parse(localStorage.getItem('net') || '{}');
  const wolOff = net.wol === false;
  $('power-wol').innerHTML = !net.mac ? '<p style="margin:0">Netzwerkkarte noch unbekannt. Einmal öffnen, während der PC läuft.</p>' : `
    <p style="margin:0">Ist der PC aus, kann ihn ein anderes Gerät im selben Netz per <b>Wake-on-LAN</b> wecken. Ein Browser kann das nicht selbst, deshalb so:</p>
    <div class="mac"><span>${esc(net.mac)}</span><button class="link" id="mac-copy">Kopieren</button></div>
    <ol>
      <li><b>Handy</b> im selben WLAN wie der PC: eine Wake-on-LAN-App (z. B. „Wake On Lan“ oder „Mocha WOL“) mit dieser MAC-Adresse${net.ip ? ` und IP ${esc(net.ip)}` : ''}.</li>
      <li><b>FRITZ!Box</b>: fritz.box öffnen → Heimnetz → Netzwerk → den PC bearbeiten → „Computer starten“.</li>
    </ol>
    ${wolOff ? '<p class="hint" style="color:var(--warn)">Wake-on-LAN ist auf dem PC noch ausgeschaltet. Es muss einmal eingerichtet werden (BIOS und Linux).</p>' : ''}`;
  const copy = $('mac-copy');
  if (copy) copy.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(net.mac); copy.textContent = 'Kopiert'; } catch (_) { copy.textContent = 'Bitte von Hand kopieren'; }
  });
}

$('power-btn').addEventListener('click', () => { renderPowerSheet(); $('power-dlg').showModal(); });
$('power-close').addEventListener('click', () => $('power-dlg').close());
$('power-dlg').addEventListener('click', (e) => { if (e.target === $('power-dlg')) $('power-dlg').close(); });
$('power-actions').querySelectorAll('button').forEach((b) => b.addEventListener('click', async () => {
  const reboot = b.dataset.action === 'reboot';
  if (!confirm(reboot ? 'PC jetzt neu starten?' : 'PC jetzt herunterfahren? Danach ist er nur per Wake-on-LAN oder Einschaltknopf wieder an.')) return;
  try {
    await postJSON('api/power', { action: b.dataset.action });
    localStorage.setItem('power-pending', JSON.stringify({ action: b.dataset.action, at: Date.now() }));
    $('power-dlg').close();
    $('power-hint').textContent = '';
  } catch (e) {
    $('power-hint').textContent = e.message;
  }
}));

/* ------------------------------------------------------------ Start */

document.querySelectorAll('#range button').forEach((b) => {
  b.classList.toggle('on', Number(b.dataset.h) === hours);
  b.addEventListener('click', () => {
    hours = Number(b.dataset.h);
    localStorage.setItem('range', hours);
    document.querySelectorAll('#range button').forEach((x) => x.classList.toggle('on', x === b));
    loadHistory();
  });
});

let resizeTimer;
addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(loadHistory, 200); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) { poll(); loadHistory(); } });

/* Reiter unten: zeigt eine Seite, merkt sich die letzte */
function showView(name) {
  if (!document.querySelector(`.view[data-view="${name}"]`)) name = 'overview';
  document.querySelectorAll('.view').forEach((v) => { v.hidden = v.dataset.view !== name; });
  document.querySelectorAll('.tabs button').forEach((b) => {
    if (b.dataset.view === name) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  });
  localStorage.setItem('view', name);
  hideTip();
  // Diagramme brauchen die echte Breite: erst zeichnen, wenn ihre Seite sichtbar ist
  if (name === 'history' || name === 'power') loadHistory();
}
document.querySelectorAll('.tabs button').forEach((b) => b.addEventListener('click', () => {
  showView(b.dataset.view);
  scrollTo({ top: 0 });
}));
showView(localStorage.getItem('view') || 'overview');

poll().then(loadHistory);
setInterval(poll, POLL_MS);
setInterval(loadHistory, HISTORY_MS);

if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => {});

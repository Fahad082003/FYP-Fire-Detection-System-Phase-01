// The live panels of every page (dashboard, cameras, sensors, sprinklers, incidents, activity, building map, AI, settings).
// Each section runs only where its element is on the page.
import { SEVERITY_RANK, api, confirmAsk, dateTimeOf, errorMessage, esc, fireSeverityText, relativeTime, timeOf, toast } from './core.js';
import { FRAMES_STALE_MS, HEALTH_STALE_MS, HISTORY_POINTS, degradedReason, live } from './shell.js';
import { OverlayRenderer, register, unregister } from './overlay.js';

const $ = (id) => document.getElementById(id);

// ================================================================ video wall
const MJPEG_RETRY_MS = 5000;
const wall = { filter: 'all', heatmap: false, // the heatmap is opt-in (Live Cameras checkbox): boxes alone are easier to read
  focused: null, selected: new URLSearchParams(location.search).get('camera'), tiles: new Map() };
let hlsLoading = null;

function loadHls() { // vendored hls.js (Apache-2.0), fetched only when an HLS feed exists
  hlsLoading ??= new Promise((resolve, reject) => {
    const s = Object.assign(document.createElement('script'), { src: '/static/sentinel/vendor/hls.min.js', onload: () => resolve(window.Hls), onerror: reject });
    document.head.append(s);
  });
  return hlsLoading;
}

/** A camera's state from the central health check (GET /api/system/health, polled every 10 s): the page snapshot's status is
 * only the state at page load. [label, tone, explanation]; unknown while there is no current health answer. */
const CAMERA_STATE = { connected: ['Online', 'on'], recovering: ['Recovering', 'warn'], stale: ['Stale', 'warn'], disconnected: ['Offline', 'off'],
  'not-monitored': ['Simulated', 'muted'] };
function cameraState(camera) {
  const current = live.health && live.now - live.healthAt <= HEALTH_STALE_MS;
  const entry = current ? live.health.components.cameras?.details?.cameras?.find((x) => x.id === camera.id) : null;
  const last = live.frameStats[camera.id]?.receivedAt; // between polls this page sees first that frames started or stopped
  if (last && live.now - last <= FRAMES_STALE_MS && last > live.healthAt) return ['Online', 'on', 'AI frames arriving now.'];
  if (!entry || !CAMERA_STATE[entry.state]) return ['Status unknown', 'muted', 'No current health check.'];
  if (entry.state === 'connected' && last && live.now - last > FRAMES_STALE_MS) return ['Stale', 'warn', `No AI frame for ${Math.round((live.now - last) / 1000)} s.`];
  return [...CAMERA_STATE[entry.state], entry.message];
}

class Tile {
  constructor(camera) {
    this.el = document.createElement('article');
    this.el.className = 'tile';
    this.el.tabIndex = 0;
    this.el.setAttribute('role', 'button');
    this.el.innerHTML = `<div class="stage"><canvas aria-hidden="true"></canvas><div class="tile-top"></div><div class="chips"></div><div class="tile-state"></div></div>`;
    this.stage = this.el.firstElementChild;
    this.renderer = new OverlayRenderer(this.stage, this.stage.querySelector('canvas'), (stale) => { this.stale = stale; this.renderInfo(); });
    this.stale = true;
    register(this.renderer);
    const toggle = () => { // cameras page: select it (details beside the grid); dashboard: open it on the cameras page
      if (!$('camera-detail')) { location.href = `/cameras?camera=${encodeURIComponent(this.camera.id)}`; return; }
      wall.selected = this.camera.id;
      renderWall();
    };
    this.el.addEventListener('click', toggle);
    this.el.addEventListener('keydown', (e) => { if (e.key === 'Enter') toggle(); });
    this.setCamera(camera);
  }

  setCamera(camera) {
    const old = this.camera;
    this.camera = camera;
    const format = camera.streamUrl ? camera.streamFormat : 'Simulated'; // no link: no real stream, the AI overlay is still drawn
    if (!old || old.streamUrl !== camera.streamUrl || old.streamFormat !== camera.streamFormat || old.status !== camera.status) this.attachMedia(format);
    this.el.setAttribute('aria-label', `${camera.name}, ${camera.feedType} feed, ${camera.locationZone}`);
    this.renderInfo();
  }

  attachMedia(format) {
    this.hls?.destroy();
    this.hls = null;
    clearTimeout(this.retryTimer);
    this.stage.querySelectorAll('img, video, .sim-backdrop, .no-signal').forEach((n) => n.remove());
    const canvas = this.stage.querySelector('canvas');
    let media = null;
    if (format === 'Mjpeg') {
      media = Object.assign(document.createElement('img'), { alt: '', decoding: 'async' });
      const load = (attempt) => { media.src = `/api/cameras/${encodeURIComponent(this.camera.id)}/stream${attempt ? `?r=${attempt}` : ''}`; };
      let attempt = 0;
      media.onload = () => this.setOffline(false);
      media.onerror = () => { this.setOffline(true); this.retryTimer = setTimeout(() => load(++attempt), MJPEG_RETRY_MS); };
      load(0);
    } else if (format === 'Hls' || format === 'Mp4') {
      media = Object.assign(document.createElement('video'), { muted: true, autoplay: true, playsInline: true, loop: format === 'Mp4' });
      media.onplaying = () => this.setOffline(false);
      if (format === 'Mp4') { media.src = this.camera.streamUrl; media.onerror = () => this.setOffline(true); } else this.attachHls(media);
    } else {
      const backdrop = document.createElement('div');
      backdrop.className = 'sim-backdrop';
      backdrop.innerHTML = `<span class="sim-label">${this.camera.status === 'Offline' ? 'FEED OFFLINE' : 'SIMULATED FEED · AI OVERLAY'}</span>`;
      this.stage.insertBefore(backdrop, canvas);
    }
    if (media) this.stage.insertBefore(media, canvas);
    this.renderer.media = media;
  }

  async attachHls(video) {
    const url = this.camera.streamUrl;
    if (video.canPlayType('application/vnd.apple.mpegurl')) { video.src = url; video.play().catch(() => undefined); return; } // Safari: native
    const Hls = await loadHls().catch(() => null);
    if (!Hls?.isSupported()) { this.setOffline(true); return; }
    const hls = new Hls({ lowLatencyMode: true, liveSyncDurationCount: 2, maxBufferLength: 10 });
    this.hls = hls;
    hls.on(Hls.Events.ERROR, (_e, data) => {
      if (!data.fatal) return;
      this.setOffline(true);
      if (data.type === Hls.ErrorTypes.NETWORK_ERROR) setTimeout(() => hls.startLoad(), 3000);
      else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
      else { hls.destroy(); this.hls = null; }
    });
    hls.on(Hls.Events.MANIFEST_PARSED, () => { this.setOffline(false); video.play().catch(() => undefined); });
    hls.loadSource(url);
    hls.attachMedia(video);
  }

  setOffline(offline) {
    this.stage.querySelector('.no-signal')?.remove();
    if (offline) this.stage.querySelector('canvas').insertAdjacentHTML('beforebegin', '<div class="no-signal">NO SIGNAL — RECONNECTING</div>');
  }

  renderInfo() {
    const c = this.camera;
    const s = this.stale ? null : live.frameStats[c.id] ?? null;
    const camState = cameraState(c);
    const alert = !s ? '' : s.dangerCount > 0 || s.fireSeverity === 'Critical' || (s.fireDetected && s.humanCount > 0) ? 'critical' : s.fireDetected ? 'elevated' : '';
    this.el.classList.toggle('tile-critical', alert === 'critical');
    this.el.classList.toggle('tile-elevated', alert === 'elevated');
    this.el.classList.toggle('tile-selected', wall.selected === c.id && !!$('camera-detail'));
    this.stage.querySelector('.tile-top').innerHTML = `<span class="tile-name" title="${esc(`${c.feedType} · ${c.locationZone}`)}">${esc(c.name)}</span>
      <span class="cam-status ${camState[1]}" title="${esc(camState[2])}">${camState[0]}</span>
      <span class="tile-clock mono">${new Date(live.now).toLocaleTimeString([], { hour12: false })}</span>
      <span class="live-flag ${this.stale ? 'stale' : ''}"><span class="dot ${this.stale ? 'dot-slate' : 'dot-red blink'}" style="width:6px;height:6px"></span>${this.stale ? 'NO AI DATA' : 'LIVE'}</span>`;
    const model = s?.model;
    this.stage.querySelector('.chips').innerHTML = s ? `${s.humanCount ? `<span class="chip">HUM <b class="hum">${s.humanCount}</b></span>` : ''}
      ${s.dangerCount ? `<span class="chip chip-danger">DANGER <b>${s.dangerCount}</b></span>` : ''}
      ${model?.includes(':missing') ? `<span class="chip text-amber" title="Model not loaded: ${esc(model)}">MODEL MISSING</span>` : ''}
      ${s.smokeDetected ? '<span class="chip chip-fire">SMOKE</span>' : ''}
      ${this.renderer.routesShown() ? (this.renderer.routes.none ? '<span class="chip chip-fire">NO SAFE WAY OUT</span>'
        : `<span class="chip chip-go">WAY OUT → ${esc([...new Set(this.renderer.routes.lines.map((l) => l.exitName.toUpperCase()))].join(', '))}</span>`) : ''}
      ${s.fireDetected ? `<span class="chip chip-fire" title="Fire severity = share of the image covered by fire boxes, not a calibrated physical size">FIRE <b>${esc(fireSeverityText(s.fireSeverity) ?? 'YES')}</b></span>` : ''}` : '';
    // A camera without a stream link only gets data from the simulator (start.ps1 -Simulator): say so instead of "waiting".
    const [state, tone] = camState[1] === 'off' ? ['Camera Offline', 'danger'] : s?.fireDetected ? ['Fire Detected', 'danger']
      : s?.smokeDetected ? ['Smoke Detected', 'warn'] : s ? ['Normal', 'ok']
        : !c.streamUrl ? ['No camera connected', 'muted'] : ['Waiting for AI', 'muted'];
    const alarm = state === 'Fire Detected' || state === 'Smoke Detected'; // a big CCTV-style banner, so it is seen from across the room
    this.el.classList.toggle('tile-alarm', alarm);
    this.stage.querySelector('.tile-state').innerHTML = alarm ? `<span class="alarm-banner ab-${tone}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 21h20L12 3z"/><path d="M12 10v5M12 18v.01"/></svg>${state.toUpperCase()}</span>`
      : `<span class="state-pill sp-${tone}" title="${esc(!c.streamUrl && !s
      ? 'This is a demo camera without a stream link. Start with .\\start.ps1 -Simulator for demo data, or add the real link under Settings.' : '')}">${state}</span>`;
  }

  destroy() {
    clearTimeout(this.retryTimer);
    this.hls?.destroy();
    unregister(this.renderer);
    this.renderer.destroy();
    this.el.remove();
  }
}

/** A camera with something to look at: not working, or fire or smoke seen now. */
function cameraProblem(c) {
  const s = live.liveStats().find((x) => x.cameraId === c.id);
  return ['off', 'warn'].includes(cameraState(c)[1]) || !!s?.fireDetected || !!s?.smokeDetected;
}

/** Cameras to show, fire first, then smoke (a stable sort keeps the rest in their usual order). */
function wallCameras() {
  const shown = (c) => (wall.filter === 'all' || (wall.filter === 'problems' ? cameraProblem(c) : c.feedType === wall.filter));
  const rank = (c) => { const s = live.liveStats().find((x) => x.cameraId === c.id); return s?.fireDetected ? 0 : s?.smokeDetected ? 1 : 2; };
  return live.cameras.filter((c) => shown(c) && (!wall.focused || c.id === wall.focused)).sort((a, b) => rank(a) - rank(b));
}

function renderWall() {
  const container = $('video-wall');
  if (!container || !live.loaded) return;
  const visible = wallCameras();
  wall.order = visible.map((c) => c.id).join();
  for (const [id, tile] of wall.tiles) if (!live.cameras.some((c) => c.id === id)) { tile.destroy(); wall.tiles.delete(id); }
  if (!visible.length) {
    container.innerHTML = `<p class="empty">${live.cameras.length ? 'No camera matches this filter.' : 'No camera added yet. Add one under Settings.'}</p>`;
    renderCameraDetail();
    return;
  }
  let grid = container.querySelector('.video-grid');
  if (!grid) { container.innerHTML = '<div class="video-grid"></div>'; grid = container.firstElementChild; }
  grid.classList.toggle('focused', !!wall.focused);
  for (const camera of live.cameras) {
    let tile = wall.tiles.get(camera.id);
    if (tile) tile.setCamera(camera); else wall.tiles.set(camera.id, tile = new Tile(camera));
    tile.renderer.showHeatmap = wall.heatmap;
  }
  grid.replaceChildren(...visible.map((c) => wall.tiles.get(c.id).el));
  grid.querySelectorAll('video').forEach((v) => { if (v.paused) v.play().catch(() => undefined); }); // moving a video in the page pauses it
  wall.tiles.forEach((t) => t.renderInfo());
  renderCameraDetail();
}

/** Cameras page: the selected camera, in plain words. */
function renderCameraDetail() {
  const box = $('camera-detail');
  if ($('camera-count')) {
    const working = live.cameras.filter((c) => cameraState(c)[0] === 'Online').length;
    $('camera-count').textContent = live.loaded ? `${working} of ${live.cameras.length} working` : '';
  }
  if (!box) return;
  const c = live.cameras.find((x) => x.id === wall.selected);
  if (!c) { if (!box.dataset.empty) { box.innerHTML = '<p class="muted">Click a camera to see its details.</p>'; box.dataset.empty = '1'; } return; }
  delete box.dataset.empty;
  const s = live.liveStats().find((x) => x.cameraId === c.id);
  const [label, tone, why] = cameraState(c);
  const seen = !s ? 'no AI data right now' : [`${s.humanCount} people${s.dangerCount ? `, ${s.dangerCount} IN DANGER` : ''}`,
    s.fireDetected ? `FIRE (${fireSeverityText(s.fireSeverity) ?? 'size unknown'})` : 'no fire', s.smokeDetected ? 'SMOKE' : 'no smoke'].join(' · ');
  const incident = live.openIncidents().find((i) => i.cameraId === c.id);
  const last = live.frameStats[c.id]?.receivedAt;
  const html = `<h2 class="section-title">${esc(c.name)}</h2>
    <dl class="facts">
      <div><dt>Status</dt><dd class="${{ on: 'text-green', off: 'text-red', warn: 'text-amber' }[tone] ?? 'dim'}" title="${esc(why)}">${label}</dd></div>
      <div><dt>AI sees</dt><dd>${esc(seen)}</dd></div>
      <div><dt>Area</dt><dd>${esc(c.locationZone)}</dd></div>
      <div><dt>Type</dt><dd>${esc(c.feedType)}${c.streamUrl ? '' : ' · demo camera (no stream link)'}</dd></div>
      <div><dt>Last picture</dt><dd>${last ? relativeTime(new Date(last).toISOString(), live.now) : 'none yet'}</dd></div>
    </dl>
    <div class="row">
      <button type="button" class="btn btn-primary" data-full>${wall.focused === c.id ? 'Show all cameras' : 'Full screen'}</button>
      ${incident ? `<a class="btn btn-danger" href="/incidents?incident=${incident.id}">Open incident #${incident.id}</a>` : ''}
      <a class="btn btn-ghost" href="/map">Show on map</a>
    </div>`;
  if (html !== box.dataset.html) { box.innerHTML = html; box.dataset.html = html; }
}
$('camera-detail')?.addEventListener('click', (e) => {
  if (!e.target.closest('[data-full]')) return;
  wall.focused = wall.focused === wall.selected ? null : wall.selected;
  renderWall();
});

$('feed-filter')?.addEventListener('click', (e) => {
  const b = e.target.closest('[data-filter]');
  if (!b) return;
  wall.filter = b.dataset.filter;
  for (const x of $('feed-filter').children) x.setAttribute('aria-selected', String(x === b));
  renderWall();
});
$('heatmap-toggle')?.addEventListener('change', (e) => { wall.heatmap = e.target.checked; renderWall(); });
live.on('detection', (f) => { wall.tiles.get(f.cameraId)?.renderer.update(f); });

live.on('stats', () => { if ($('video-wall') && live.loaded && wallCameras().map((c) => c.id).join() !== wall.order) renderWall(); }); // a camera that starts or stops seeing fire moves
for (const name of ['stats', 'health', 'tick']) live.on(name, () => { wall.tiles.forEach((t) => t.renderInfo()); renderCameraDetail(); });
live.on('cameras', renderWall);

// ================================================================ KPIs
/** People across feeds: cameras in one zone usually see the same people, so take the largest count per zone, then add zones. */
export function peopleCount(stats, cameras) {
  const zoneOf = new Map(cameras.map((c) => [c.id, c.locationZone]));
  const perZone = new Map();
  for (const s of stats) {
    const key = zoneOf.get(s.cameraId) ?? `camera:${s.cameraId}`;
    const z = perZone.get(key) ?? { humans: 0, danger: 0 };
    perZone.set(key, { humans: Math.max(z.humans, s.humanCount), danger: Math.max(z.danger, s.dangerCount) });
  }
  let humans = 0, danger = 0;
  for (const z of perZone.values()) { humans += z.humans; danger += z.danger; }
  return { humans, danger };
}

const KPI_CHIP = { ok: ['safe', 'OK'], warn: ['degraded', 'Degraded'], danger: ['fire', 'Alert'], info: ['info', 'Active'], neutral: ['offline', 'None'] };

function renderKpis() {
  if (!$('kpis')) return;
  const open = live.openIncidents();
  const critical = open.filter((i) => i.severity === 'Critical').length;
  const top = Math.max(-1, ...open.map((i) => SEVERITY_RANK[i.severity]));
  const { humans, danger } = peopleCount(live.liveStats(), live.cameras);
  const cams = live.cameras.length, camsOnline = live.cameras.filter((c) => cameraState(c)[0] === 'Online').length;
  const demo = live.cameras.filter((c) => cameraState(c)[0] === 'Simulated').length; // no stream link: only the simulator feeds them
  const kpis = [ // [label, value, hint, tone]
    ['Cameras', camsOnline, `of ${cams} working${demo ? ` · ${demo} demo` : ''}${humans ? ` · ${humans} people` : ''}${danger ? ` · ${danger} in danger` : ''}`,
      danger > 0 ? 'danger' : !cams ? 'neutral' : camsOnline < cams ? 'warn' : 'ok'],
    ['Open Incidents', open.length, critical ? `${critical} critical` : open.length ? 'monitoring' : 'none open',
      top >= SEVERITY_RANK.High ? 'danger' : top >= 0 ? 'warn' : 'ok'],
  ];
  $('kpis').innerHTML = kpis.map(([label, value, hint, t]) => `<article class="kpi kpi-${t}"><div class="kpi-top"><span class="kpi-label">${label}</span>
    <span class="chip-st st-${KPI_CHIP[t][0]}">${KPI_CHIP[t][1]}</span></div>
    <span class="kpi-value">${esc(String(value))}</span><span class="kpi-hint">${esc(hint)}</span></article>`).join('');
  renderStatus();
}
for (const name of ['incidents', 'stats', 'sensors', 'cameras', 'sprinklers', 'health', 'tick']) live.on(name, renderKpis);

/** The status banner's reasons, said simply. */
const PLAIN_REASON = {
  'LIVE LINK DOWN': 'Server se live connection nahi hai', 'AI STATUS UNKNOWN': 'AI Service ka haal maloom nahi',
  'AI OFFLINE': 'AI Service Band Hai', 'AI UNRESPONSIVE': 'AI Service jawab nahi de rahi', 'AI RESTARTING': 'AI Service restart ho rahi hai',
  'AI RECOVERING': 'AI Service dobara shuru ho rahi hai', 'AI RECOVERY FAILED': 'AI Service shuru nahi ho saki',
  'AI LOADING': 'AI Models load ho rahe hain', 'AI MODEL MISSING': 'AI Model Load Nahi Hua', 'CAMERA OFFLINE': 'Camera Offline',
  'AI DATA STALE': 'Camera se AI data aana ruk gaya hai',
};

/** Safe / Warning / Emergency, from the same rules as the status banner (open incidents, sensor states, monitoring gaps). */
function renderStatus() {
  const box = $('building-status');
  const level = live.level(), reason = live.loaded ? degradedReason() : 'LIVE LINK DOWN';
  const worst = [...live.openIncidents()].sort((a, b) => SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity] || b.timestamp.localeCompare(a.timestamp))[0];
  const alarming = live.sensors.filter((s) => s.state === 'Alarm' || s.state === 'Critical');
  const [tone, title] = level === 'critical' ? ['danger', 'Emergency'] : level === 'elevated' || reason ? ['warn', 'Warning'] : ['ok', 'Building is Safe'];
  const text = worst ? `${worst.message} · ${locationOf(worst)} · since ${timeOf(worst.timestamp)}`
    : alarming.length ? `${alarming.map((s) => `${s.type} sensor ${s.id} (${s.locationZone}) ${s.state}`).join('; ')}`
      : reason ? `${PLAIN_REASON[reason] ?? reason}. Fire detection may not be working right now.`
        : 'No fire or smoke anywhere.';
  box.className = `building-status bs-${tone}`;
  if (box.dataset.tone !== tone) { // the mark says the same as the words: tick, exclamation, warning sign
    box.dataset.tone = tone;
    box.querySelector('.bs-icon').innerHTML = `<svg viewBox="0 0 24 24">${{ ok: '<path d="m5 12 4.5 4.5L19 7"/>', warn: '<path d="M12 6v8m0 4v.01"/>',
      danger: '<path d="M12 3 2 21h20L12 3zm0 7v5m0 3v.01"/>' }[tone]}</svg>`;
  }
  box.querySelector('[data-title]').textContent = title;
  box.querySelector('[data-text]').textContent = text;
  box.title = reason && (worst || alarming.length) ? `Also: ${PLAIN_REASON[reason] ?? reason}` : '';
  const actions = !worst ? '' : `<a class="btn btn-danger" href="/incidents">Open incident</a>${worst.cameraId
    ? `<button type="button" class="btn btn-ghost" data-show-camera="${esc(worst.cameraId)}">Show camera</button>` : ''}`;
  if (actions !== statusActions) box.querySelector('[data-actions]').innerHTML = statusActions = actions; // rebuilt every second otherwise
  const now = new Date(live.now);
  $('today').textContent = `${now.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })} · ${now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  renderAttention();
}
let statusActions = '';
$('building-status')?.addEventListener('click', (e) => {
  const id = e.target.closest('[data-show-camera]')?.dataset.showCamera;
  if (id) location.href = `/cameras?camera=${encodeURIComponent(id)}`;
});

/** Only what is wrong right now, each in one plain line with where and since when; nothing else. */
function renderAttention() {
  const items = []; // [tone, text, where, link]
  for (const i of [...live.openIncidents()].sort((a, b) => SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity])) {
    items.push([SEVERITY_RANK[i.severity] >= SEVERITY_RANK.High ? 'danger' : 'warn', `${i.severity}: ${i.message}`,
      `${locationOf(i)} · since ${timeOf(i.timestamp)}`, '/incidents']);
  }
  for (const c of live.cameras) {
    const [label, tone, why] = cameraState(c);
    if (tone === 'off' || tone === 'warn') items.push([tone === 'off' ? 'danger' : 'warn', `Camera ${c.name}: ${label}`, `${c.locationZone} · ${why}`, `/cameras?camera=${encodeURIComponent(c.id)}`]);
  }
  const stale = live.sensors.filter((s) => s.state === 'Stale');
  if (stale.length) {
    items.push(['warn', `${stale.length} sensor(s) not reporting`, stale.map((s) => `${s.type} ${s.id} (${s.locationZone})`).join(', '), '/sensors']);
  }
  for (const s of live.sensors.filter((x) => ['Warning', 'Alarm', 'Critical'].includes(x.state))) {
    items.push([s.state === 'Warning' ? 'warn' : 'danger', `${s.type} sensor ${s.id}: ${s.state}`,
      `${s.locationZone} · ${s.type === 'Temperature' ? s.currentValue.toFixed(1) : Math.round(s.currentValue)} ${s.unit}`, '/sensors']);
  }
  const h = live.health;
  if (live.healthError && !h) items.push(['danger', 'Server jawab nahi de raha', live.healthError, '/ai']);
  for (const [key, c] of Object.entries(h?.components ?? {})) {
    if (c.optional || c.status === 'healthy' || key === 'cameras' || key === 'sensors') continue; // cameras and sensors: listed above
    items.push([c.status === 'offline' ? 'danger' : 'warn', `${c.name}: ${HEALTH_SPECIFIC[key]?.[c.status] ?? HEALTH_PLAIN[c.status] ?? c.status}`, c.message, '/ai']);
  }
  const html = items.length ? items.map(([tone, text, where, link]) => `<li class="att att-${tone}"><span class="att-dot" aria-hidden="true"></span>
      <div class="grow"><b>${esc(text)}</b><span>${esc(where)}</span></div><a href="${link}">Open</a></li>`).join('')
    : `<li class="attention-ok">${live.loaded ? 'Everything is working. Problems appear here as soon as they happen.' : 'Checking…'}</li>`;
  if (html !== attentionHtml) $('attention').innerHTML = attentionHtml = html;
}
let attentionHtml = '';

// ================================================================ alert logs
const SOURCE_LABEL = { Vision: 'AI Vision', Sensor: 'Sensor', Manual: 'Manual', CameraLost: 'Camera lost', SensorLost: 'Sensor lost', Crowd: 'Crowd' };
const linkedIncident = Number(new URLSearchParams(location.search).get('incident')) || null; // a push notification's link
let incidentFilter = 'open', selectedIncident = linkedIncident;
const resolving = new Set();
const locationOf = (i) => (i.cameraName ? `${i.zone} (${i.cameraName})` : i.sensorId ? `${i.zone} (sensor ${i.sensorId})` : i.zone);

function renderIncidents() {
  const body = $('incident-rows');
  if (!body) return;
  $('open-count').textContent = live.openIncidents().length;
  if (!live.loaded) {
    body.innerHTML = `<tr><td colspan="10" class="empty">${live.state === 'disconnected' ? 'Cannot reach the realtime server — retrying…' : 'Loading incidents…'}</td></tr>`;
    return;
  }
  const rows = incidentFilter === 'open' ? live.openIncidents() : live.incidents;
  body.innerHTML = rows.length ? rows.map((i) => {
    const critical = i.severity === 'Critical' && !i.isResolved;
    return `<tr class="inc ${critical ? 'row-critical' : ''} ${i.isResolved ? 'row-resolved' : ''} ${selectedIncident === i.id ? 'selected' : ''}">
      <td><span class="sev sev-${i.severity}">${i.severity}</span></td>
      <td class="inc-main"><button type="button" class="link-btn" data-pick-incident="${i.id}">${esc(i.message)}</button>
        <div class="tiny muted" title="${esc(dateTimeOf(i.timestamp))}">${esc(locationOf(i))} · #${i.id} · since ${timeOf(i.timestamp)}</div></td>
      <td class="nowrap small">${SOURCE_LABEL[i.source] ?? esc(i.source)}${i.corroborated
        ? ' <span class="tag tag-fire" title="A smoke sensor in the same zone read its warning level within the fusion window">+ SMOKE SENSOR</span>' : ''}</td>
      <td class="small">${i.fireDetected ? esc(fireSeverityText(i.fireSeverity) ?? 'Yes') : '—'}${i.smokeDetected ? ' <span class="tag tag-smoke">SMOKE</span>' : ''}</td>
      <td class="small nowrap">${i.humanCount} people${i.dangerCount > 0 ? ` · <span class="text-amber">${i.dangerCount} in danger</span>` : ''}</td>
      <td class="small strong ${i.falseAlarm ? 'muted' : i.isResolved ? 'text-green' : 'text-amber'}">${i.falseAlarm ? 'False alarm' : i.isResolved ? 'Resolved' : 'Open'}</td>
      <td class="nowrap">${i.isResolved ? '' : resolveButtons(i)}</td></tr>`;
  }).join('') : `<tr><td colspan="7" class="empty">${incidentFilter === 'open' ? 'No open incidents.' : 'No incidents recorded.'}</td></tr>`;
  renderIncidentDetail();
}

const resolveButtons = (i) => `<button type="button" class="btn btn-sm btn-success" data-resolve="${i.id}" ${resolving.has(i.id) ? 'disabled' : ''}>Resolve</button>`;

/** The selected incident in plain words. */
function renderIncidentDetail() {
  const box = $('incident-detail');
  const i = live.incidents.find((x) => x.id === selectedIncident);
  if (!box || !i) return;
  const by = i.cameraName ? `${i.cameraName} camera` : i.sensorId ? `sensor ${i.sensorId}` : SOURCE_LABEL[i.source] ?? i.source;
  box.innerHTML = `<p class="tiny strong ${i.isResolved ? 'text-green' : 'text-red'}">${i.severity.toUpperCase()} · ${i.falseAlarm ? 'FALSE ALARM' : i.isResolved ? 'RESOLVED' : 'OPEN'} · #${i.id}</p>
    <h2 class="detail-title">${esc(i.message)}</h2>
    <dl class="facts">
      <div><dt>Where</dt><dd>${esc(i.zone)}</dd></div>
      <div><dt>Seen by</dt><dd>${esc(by)}${i.corroborated ? ' · confirmed by a smoke sensor' : ''}</dd></div>
      <div><dt>Fire size</dt><dd>${i.fireDetected ? esc(fireSeverityText(i.fireSeverity) ?? 'yes') : 'no fire'}</dd></div>
      <div><dt>Smoke</dt><dd>${i.smokeDetected ? 'seen by the AI' : 'no smoke seen'}</dd></div>
      <div><dt>People</dt><dd>${i.humanCount} seen · ${i.dangerCount} in danger</dd></div>
      <div><dt>Opened</dt><dd>${esc(dateTimeOf(i.timestamp))}</dd></div>
      ${i.resolvedAt ? `<div><dt>Resolved</dt><dd>${esc(dateTimeOf(i.resolvedAt))}</dd></div>` : ''}
    </dl>
    ${i.isResolved ? '' : `<div class="row">${resolveButtons(i)}</div>`}`;
}

$('incident-filter')?.addEventListener('click', (e) => {
  const b = e.target.closest('[data-filter]');
  if (!b) return;
  incidentFilter = b.dataset.filter;
  for (const x of $('incident-filter').children) x.setAttribute('aria-selected', String(x === b));
  renderIncidents();
});
async function onIncidentClick(e) {
  const picked = Number(e.target.closest('[data-pick-incident]')?.dataset.pickIncident);
  if (picked) { // select it: its details
    selectedIncident = picked;
    renderIncidents();
    return;
  }
  const button = e.target.closest('[data-resolve]');
  const id = Number(button?.dataset.resolve);
  if (!id || resolving.has(id)) return;
  resolving.add(id);
  renderIncidents();
  try {
    live.upsertIncident(await api(`/api/incidents/${id}/resolve`, { method: 'POST' }));
  } catch (err) {
    toast('Could not resolve incident', errorMessage(err), 'error');
  } finally {
    resolving.delete(id);
    renderIncidents();
  }
}
$('incident-rows')?.addEventListener('click', onIncidentClick);
$('incident-detail')?.addEventListener('click', onIncidentClick);
live.on('incidents', renderIncidents);
live.on('state', renderIncidents);

// ================================================================ fire & smoke tracking
const percent = (v) => (v === null || v === undefined ? '' : ` · confidence ${Math.round(v * 100)}%`);

function renderFireSmoke() {
  if (!$('fire-smoke') || !live.loaded) return;
  const stats = live.liveStats();
  const where = (s) => { const c = live.cameras.find((x) => x.id === s.cameraId); return c ? `${c.name} · ${c.locationZone}` : s.cameraId; };
  const item = (title, text) => `<li><b>${esc(title)}</b><span>${esc(text)}</span></li>`;
  const fireNow = stats.filter((s) => s.fireDetected);
  const fire = [...fireNow.map((s) => item(where(s), `AI camera, now${percent(s.fireConfidence)}${s.fireSeverity ? ` · ${fireSeverityText(s.fireSeverity)}` : ''}`)),
    ...live.openIncidents().filter((i) => i.fireDetected).map((i) => item(`Incident #${i.id} · ${locationOf(i)}`,
      `${i.severity}, open since ${timeOf(i.timestamp)} (${relativeTime(i.timestamp, live.now)})`))];
  const smokeNow = stats.filter((s) => s.smokeDetected);
  const smokeSensors = live.sensors.filter((s) => s.type === 'Smoke' && ['Warning', 'Alarm', 'Critical'].includes(s.state));
  const smoke = [...smokeNow.map((s) => item(where(s), `AI camera, now${percent(s.smokeConfidence)}`)),
    ...smokeSensors.map((s) => item(`Smoke sensor ${s.id} · ${s.locationZone}`, `${Math.round(s.currentValue)} ${s.unit}, ${s.state} · ${relativeTime(s.lastReadingAt, live.now)}`))];
  const card = (kind, label, count, items, clear) => `<article class="fs-card fs-${kind} ${items.length ? 'active' : ''}">
    <div class="fs-head"><span>${label}</span><b>${count}</b></div>
    <p class="tiny">${count ? `${count} camera(s) see it now` : items.length ? 'not seen by a camera now' : clear}</p>
    ${items.length ? `<ul class="fs-list">${items.join('')}</ul>` : ''}</article>`;
  $('fire-smoke').innerHTML = `<div class="fs-grid">${card('fire', 'Fire', fireNow.length, fire, 'No fire detected right now.')}
    ${card('smoke', 'Smoke', smokeNow.length, smoke, 'No smoke detected right now.')}</div>`;
}
for (const name of ['stats', 'incidents', 'sensors', 'cameras', 'snapshot', 'tick']) live.on(name, renderFireSmoke);

// ================================================================ system health (GET /api/system/health, polled by shell.js)
const HEALTH_TONE = { healthy: 'text-green', loading: 'text-amber', degraded: 'text-amber', offline: 'text-red', critical: 'text-red' };
const healthCell = (status, stale) => `<span class="strong ${stale ? 'muted' : HEALTH_TONE[status] ?? 'muted'}">${esc(status)}${stale ? ' (old)' : ''}</span>`;
let healthHtml = '';

function renderHealth() {
  const h = live.health;
  const failed = live.healthError;
  const stale = Boolean(h) && (Boolean(failed) || live.now - live.healthAt > HEALTH_STALE_MS); // never shown as current
  const components = { ...h?.components };
  if (h && live.state !== 'connected') { // the server only sees its own streams; this browser knows its own link
    components.liveUpdates = { ...components.liveUpdates, status: 'offline', message: `This browser's live link is ${live.state}. ${components.liveUpdates.message}` };
  }
  // No answer = Django (or its database) not answering: critical. An old answer without an error (e.g. a sleeping tab): unknown.
  const overall = failed ? 'critical' : !h ? null : stale ? 'unknown'
    : h.status === 'healthy' && components.liveUpdates.status !== 'healthy' ? 'degraded' : h.status;
  const overallEl = $('health-overall');
  if (overallEl) {
    overallEl.textContent = overall ? overall.toUpperCase() : 'CHECKING…';
    overallEl.className = `small strong ${HEALTH_TONE[overall] ?? 'muted'}`;
    overallEl.title = failed ? `Health check failed: ${failed}` : h?.message ?? '';
  }
  if ($('health-checked')) $('health-checked').textContent = !h ? (failed ? `Health check failed: ${failed}` : '')
    : `Last successful check ${timeOf(h.checkedAt)} (${relativeTime(new Date(live.healthAt).toISOString(), live.now)})${failed ? ` · latest check failed: ${failed}` : stale ? ' · out of date' : ''}`;
  const rows = [];
  for (const c of Object.values(components)) {
    rows.push(`<tr><td class="nowrap">${esc(c.name)}${c.optional ? ' <span class="muted">(optional)</span>' : ''}</td><td>${healthCell(c.status, stale)}</td><td>${esc(c.message)}</td></tr>`);
    for (const e of c.details?.cameras ?? c.details?.sensors ?? []) {
      rows.push(`<tr><td class="nowrap dim">↳ ${esc(e.name ?? `${e.type} ${e.id}`)}</td><td>${healthCell(e.state, stale)}</td><td>${esc(e.message)}</td></tr>`);
    }
  }
  const html = h ? `<table class="data"><thead><tr><th>Component</th><th>Status</th><th>Details</th></tr></thead><tbody>${rows.join('')}</tbody></table>`
    : `<p class="empty">${failed ? 'Health check failed.' : 'Checking system health…'}</p>`;
  if ($('health') && html !== healthHtml) $('health').innerHTML = healthHtml = html; // the clock re-renders every second: rebuild only on change
  const strip = failed && !h ? '<div class="hs hs-danger"><span class="hs-icon">×</span><div><div class="hs-name">Django</div><div class="hs-state">Server jawab nahi de raha</div></div></div>'
    : !h ? '<p class="empty">Checking system health…</p>'
      : Object.entries(components).map(([key, c]) => {
        const tone = stale ? 'muted' : c.status === 'healthy' ? 'ok' : c.status === 'offline' ? 'danger' : c.status === 'unknown' ? 'muted' : 'warn';
        const label = HEALTH_SPECIFIC[key]?.[c.status] ?? HEALTH_PLAIN[c.status] ?? c.status;
        return `<div class="hs hs-${tone}" title="${esc(c.message)}"><span class="hs-icon" aria-hidden="true">${{ ok: '✓', danger: '×', warn: '!', muted: '?' }[tone]}</span>
          <div><div class="hs-name">${esc(c.name)}${c.optional ? ' <span class="muted">(optional)</span>' : ''}</div><div class="hs-state">${esc(label)}${stale ? ' (purani khabar)' : ''}</div></div></div>`;
      }).join('');
  if ($('health-strip') && strip !== healthStrip) $('health-strip').innerHTML = healthStrip = strip;
}
let healthStrip = '';
$('health-details-toggle')?.addEventListener('click', (e) => {
  const open = $('health-details').classList.toggle('hidden') === false;
  e.currentTarget.setAttribute('aria-expanded', String(open));
  e.currentTarget.textContent = open ? 'Hide details' : 'Show details';
});

const HEALTH_PLAIN = { healthy: 'Healthy', loading: 'Shuru ho raha hai', degraded: 'Masla hai', offline: 'Band hai', unknown: 'Maloom nahi' };
const HEALTH_SPECIFIC = {
  database: { offline: 'Database Connection Failed' }, ai: { offline: 'AI Service Band Hai', loading: 'AI Models load ho rahe hain' },
  models: { offline: 'AI Model Load Nahi Hua', degraded: 'Kuch AI Models Load Nahi Hue', loading: 'Load ho rahe hain' },
  cameras: { offline: 'Camera Offline', degraded: 'Kuch Cameras Offline', loading: 'Cameras jur rahe hain' },
  sensors: { offline: 'Sensors Offline', degraded: 'Kuch Sensors Offline' }, liveUpdates: { offline: 'Live Updates Band Hain' },
};
for (const name of ['health', 'state', 'tick']) live.on(name, renderHealth);

renderKpis();

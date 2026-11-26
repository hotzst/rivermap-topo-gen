// River Inspector – development / validation viewer for rivergen assets.
// World coordinates are the asset's local frame in metres (x east, y north, origin = SW corner).
import { loadRiverAsset } from './riverasset.js';

const $ = (id) => document.getElementById(id);
const canvas = $('map');
const ctx = canvas.getContext('2d');

const state = {
  river: null, assetUrl: null, server: false,
  edits: null, savedEdits: null, selected: null, placing: null, polyDraft: [],
  view: { cx: 0, cy: 0, scale: 1 },
  layerCanvas: {}, ortho: null, features: null,
};

// ---------------------------------------------------------------- colour maps
const CMAPS = {
  depth: { stops: ['#f7fbff', '#c6dbef', '#6baed6', '#2171b5', '#08306b'], unit: 'm' },
  speed: { stops: ['#30123b', '#4686fb', '#1ae4b6', '#a2fc3c', '#fabb39', '#e4460a', '#7a0403'], unit: 'm/s' },
  speed_std: { stops: ['#000004', '#3b0f70', '#8c2981', '#de4968', '#fe9f6d', '#fcfdbf'], unit: 'm/s' },
  froude: { stops: ['#2166ac', '#92c5de', '#f7f7f7', '#f4a582', '#b2182b'], unit: '-', range: [0, 2] },
  wse: { stops: ['#440154', '#3b528b', '#21918c', '#5ec962', '#fde725'], unit: 'm' },
  bed: { stops: ['#0b3d5c', '#2c7f8f', '#a6c48a', '#d9c27a', '#a0703c', '#f2efe9'], unit: 'm' },
  manning_n: { stops: ['#ffffcc', '#a1dab4', '#41b6c4', '#225ea8'], unit: 's/m^⅓' },
};
const CLASS_COLORS = [[120, 120, 120, 0], [40, 110, 220, 255], [230, 200, 120, 255], [230, 80, 60, 255], [255, 0, 255, 255]];
const CLASS_NAMES = ['land', 'water (survey)', 'gravel bar', 'obstacle (raised bed)', 'solid obstacle'];

function hex(c) { return [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16)); }
function cmap(name, t) {
  const s = CMAPS[name].stops.map(hex);
  t = Math.min(1, Math.max(0, t)) * (s.length - 1);
  const i = Math.min(s.length - 2, Math.floor(t)), f = t - i;
  return s[i].map((v, k) => v + (s[i + 1][k] - v) * f);
}

function layerRange(name) {
  const r = state.river, a = r.layers[name];
  if (CMAPS[name]?.range) return CMAPS[name].range;
  const wet = r.layers.flags;
  let lo = Infinity, hi = -Infinity;
  const onlyWet = ['depth', 'speed', 'speed_std', 'wse'].includes(name);
  const vals = [];
  for (let i = 0; i < a.length; i += 7) {
    if (onlyWet && !(wet[i] & 1)) continue;
    if (Number.isFinite(a[i])) vals.push(a[i]);
  }
  vals.sort((x, y) => x - y);
  lo = vals[Math.floor(vals.length * 0.01)] ?? 0;
  hi = vals[Math.floor(vals.length * 0.995)] ?? 1;
  if (['depth', 'speed', 'speed_std'].includes(name)) lo = 0;
  return [lo, hi > lo ? hi : lo + 1];
}

// Rasterise a layer once into an offscreen canvas (grid resolution).
function buildLayer(name) {
  const r = state.river;
  const c = document.createElement('canvas');
  c.width = r.nx; c.height = r.ny;
  const g = c.getContext('2d');
  const img = g.createImageData(r.nx, r.ny);
  const d = img.data;
  const flags = r.layers.flags;
  if (name === 'classes') {
    const a = r.layers.classes;
    for (let i = 0; i < a.length; i++) d.set(CLASS_COLORS[a[i]], 4 * i);
  } else if (name === 'bedshade') {
    const z = r.layers.bed, [lo, hi] = layerRange('bed');
    for (let row = 0; row < r.ny; row++) for (let col = 0; col < r.nx; col++) {
      const i = row * r.nx + col;
      const zx = z[row * r.nx + Math.min(col + 1, r.nx - 1)] - z[row * r.nx + Math.max(col - 1, 0)];
      const zy = z[Math.max(row - 1, 0) * r.nx + col] - z[Math.min(row + 1, r.ny - 1) * r.nx + col];
      const hs = Math.min(1, Math.max(0.15, 0.7 - 0.9 * (zx - zy) / (2 * r.cell)));
      const col3 = cmap('bed', (z[i] - lo) / (hi - lo));
      d[4 * i] = col3[0] * hs; d[4 * i + 1] = col3[1] * hs; d[4 * i + 2] = col3[2] * hs; d[4 * i + 3] = 255;
    }
  } else {
    const a = r.layers[name], [lo, hi] = layerRange(name);
    const onlyWet = !['bed', 'manning_n'].includes(name);
    for (let i = 0; i < a.length; i++) {
      if ((onlyWet && !(flags[i] & 1)) || !Number.isFinite(a[i])) { d[4 * i + 3] = 0; continue; }
      const col3 = cmap(name, (a[i] - lo) / (hi - lo));
      d[4 * i] = col3[0]; d[4 * i + 1] = col3[1]; d[4 * i + 2] = col3[2]; d[4 * i + 3] = 255;
    }
  }
  g.putImageData(img, 0, 0);
  return c;
}
function layer(name) { return (state.layerCanvas[name] ||= buildLayer(name)); }

// ---------------------------------------------------------------- view transform
function w2s(x, y) {
  const v = state.view;
  return [(x - v.cx) * v.scale + canvas.width / 2, canvas.height / 2 - (y - v.cy) * v.scale];
}
function s2w(px, py) {
  const v = state.view;
  return [(px - canvas.width / 2) / v.scale + v.cx, (canvas.height / 2 - py) / v.scale + v.cy];
}
const dpr = () => window.devicePixelRatio || 1;
function resize() {
  const r = canvas.getBoundingClientRect();
  canvas.width = Math.round(r.width * dpr()); canvas.height = Math.round(r.height * dpr());
  draw();
}
function fit() {
  const r = state.river;
  state.view.cx = r.width / 2; state.view.cy = r.height / 2;
  state.view.scale = Math.min(canvas.width / r.width, canvas.height / r.height) * 0.95;
}

// ---------------------------------------------------------------- obstacles (from edits, LV95)
const toLocal = (p) => state.river.toLocal(p[0], p[1]);
function obstacleRing(o) {
  const s = o.shape;
  if (s.type === 'polygon') return s.coords.map(toLocal);
  const [cx, cy] = toLocal(s.center);
  const rx = s.type === 'circle' ? s.r : s.rx, ry = s.type === 'circle' ? s.r : s.ry;
  const a = ((s.angle_deg || 0) * Math.PI) / 180;
  const pts = [];
  for (let k = 0; k < 48; k++) {
    const t = (k / 48) * 2 * Math.PI, ex = rx * Math.cos(t), ey = ry * Math.sin(t);
    pts.push([cx + ex * Math.cos(a) - ey * Math.sin(a), cy + ex * Math.sin(a) + ey * Math.cos(a)]);
  }
  return pts;
}
function pointInRing(p, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i], [xj, yj] = ring[j];
    if ((yi > p[1]) !== (yj > p[1]) && p[0] < ((xj - xi) * (p[1] - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
function hitObstacle(p) {
  const obs = state.edits?.obstacles || [];
  // smallest first so a pier inside an island can be picked
  const hits = obs.filter((o) => pointInRing(p, obstacleRing(o)));
  hits.sort((a, b) => area(obstacleRing(a)) - area(obstacleRing(b)));
  return hits[0] || null;
}
function area(r) { let s = 0; for (let i = 0, j = r.length - 1; i < r.length; j = i++) s += (r[j][0] + r[i][0]) * (r[j][1] - r[i][1]); return Math.abs(s / 2); }

// ---------------------------------------------------------------- drawing
function drawRing(ring, close = true) {
  ctx.beginPath();
  ring.forEach((p, i) => { const [x, y] = w2s(...p); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  if (close) ctx.closePath();
}
function drawGeo(geom) {
  const rings = geom.type === 'Polygon' ? geom.coordinates : geom.type === 'MultiPolygon' ? geom.coordinates.flat() : null;
  if (rings) { ctx.beginPath(); for (const ring of rings) ring.forEach((p, i) => { const [x, y] = w2s(...toLocal(p)); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); }); return 'poly'; }
  if (geom.type === 'LineString') { drawRing(geom.coordinates.map(toLocal), false); return 'line'; }
  return null;
}

function draw() {
  if (!state.river) return;
  const r = state.river;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.fillStyle = getComputedStyle(document.body).getPropertyValue('--map') || '#222';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.imageSmoothingEnabled = false;
  const [x0, y0] = w2s(0, r.height), [x1, y1] = w2s(r.width, 0);
  const base = document.querySelector('input[name=base]:checked').value;
  if (base === 'ortho' && state.ortho) { ctx.imageSmoothingEnabled = true; ctx.drawImage(state.ortho, x0, y0, x1 - x0, y1 - y0); ctx.imageSmoothingEnabled = false; }
  if (base === 'bed') ctx.drawImage(layer('bedshade'), x0, y0, x1 - x0, y1 - y0);
  const rname = $('raster').value;
  if (rname !== 'none') {
    ctx.globalAlpha = +$('opacity').value;
    ctx.drawImage(layer(rname), x0, y0, x1 - x0, y1 - y0);
    ctx.globalAlpha = 1;
  }
  ctx.save();  // overlays: only inside the asset extent (evidence may extend into the boundary buffer)
  ctx.beginPath(); ctx.rect(x0, y0, x1 - x0, y1 - y0); ctx.clip();
  if ($('showGrid').checked) drawGrid();
  if ($('showFeatures').checked && state.features) drawFeatures();
  if ($('arrows').checked) drawArrows();
  if ($('showObstacles').checked) drawObstacles();
  if (state.fusion) drawFusion();
  if ($('showTrack').checked) drawTrack();
  if (state.polyDraft.length) {
    ctx.strokeStyle = '#ff0'; ctx.lineWidth = 2; drawRing(state.polyDraft, false); ctx.stroke();
  }
  ctx.restore();
  drawScale();
}

function drawGrid() {
  const r = state.river, step = 50;
  ctx.strokeStyle = 'rgba(255,255,255,.35)'; ctx.lineWidth = 1; ctx.fillStyle = '#fff'; ctx.font = `${11 * dpr()}px system-ui`;
  const [E0, N0] = r.origin;
  for (let E = Math.ceil(E0 / step) * step; E < E0 + r.width; E += step) {
    const [x] = w2s(E - E0, 0); ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, canvas.height); ctx.stroke(); ctx.fillText(E, x + 3, 12 * dpr());
  }
  for (let N = Math.ceil(N0 / step) * step; N < N0 + r.height; N += step) {
    const [, y] = w2s(0, N - N0); ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(canvas.width, y); ctx.stroke(); ctx.fillText(N, 3, y - 3);
  }
}

function drawFeatures() {
  for (const f of state.features.features) {
    const k = f.properties.kind;
    if (k === 'water_survey') continue;
    const t = drawGeo(f.geometry);
    if (k === 'gravel_bar') { ctx.strokeStyle = 'rgba(255,215,120,.9)'; ctx.lineWidth = 1; ctx.setLineDash([4, 3]); ctx.stroke(); ctx.setLineDash([]); }
    else if (k === 'bridge_deck') { ctx.fillStyle = 'rgba(255,255,255,.12)'; ctx.fill('evenodd'); ctx.strokeStyle = '#fff'; ctx.lineWidth = 1.5; ctx.setLineDash([8, 4]); ctx.stroke(); ctx.setLineDash([]); }
    else if (k === 'centerline' && t === 'line') { ctx.strokeStyle = 'rgba(0,255,255,.6)'; ctx.lineWidth = 1; ctx.setLineDash([2, 4]); ctx.stroke(); ctx.setLineDash([]); }
  }
}

function drawArrows() {
  const r = state.river, sp = +$('arrowSpacing').value * dpr();
  const step = sp / state.view.scale;
  const [wx0, wy1] = s2w(0, 0), [wx1, wy0] = s2w(canvas.width, canvas.height);
  ctx.lineWidth = Math.max(1, dpr());
  const vmax = r.manifest.textures.flow.velocity_scale || 4;
  for (let y = Math.max(step / 2, Math.floor(wy0 / step) * step + step / 2); y < Math.min(r.height, wy1); y += step) {
    for (let x = Math.max(step / 2, Math.floor(wx0 / step) * step + step / 2); x < Math.min(r.width, wx1); x += step) {
      const s = r.sample(x, y);
      if (!s.wet || !(s.speed > 0.03)) continue;
      const len = Math.min(1, s.speed / vmax) * sp * 0.95 + 3;
      const [px, py] = w2s(x, y);
      const ang = Math.atan2(-s.v, s.u);
      const ex = px + Math.cos(ang) * len / 2, ey = py + Math.sin(ang) * len / 2;
      const bx = px - Math.cos(ang) * len / 2, by = py - Math.sin(ang) * len / 2;
      for (const [col, w] of [['rgba(0,0,0,.55)', 3], ['#fff', 1.2]]) {
        ctx.strokeStyle = col; ctx.lineWidth = w * dpr();
        ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(ex, ey);
        const h = Math.min(6 * dpr(), len * 0.4);
        ctx.moveTo(ex, ey); ctx.lineTo(ex - h * Math.cos(ang - 0.45), ey - h * Math.sin(ang - 0.45));
        ctx.moveTo(ex, ey); ctx.lineTo(ex - h * Math.cos(ang + 0.45), ey - h * Math.sin(ang + 0.45));
        ctx.stroke();
      }
    }
  }
}

function drawObstacles() {
  for (const o of state.edits?.obstacles || []) {
    const ring = obstacleRing(o);
    drawRing(ring);
    const sel = state.selected === o;
    const off = o.enabled === false;
    ctx.fillStyle = o.solid ? 'rgba(255,0,200,.35)' : 'rgba(255,120,60,.25)';
    if (!off) ctx.fill();
    ctx.strokeStyle = sel ? '#ffeb3b' : o.solid ? '#ff40d0' : '#ff8a50';
    ctx.lineWidth = (sel ? 3 : 1.5) * dpr();
    ctx.setLineDash(off ? [4, 4] : []);
    ctx.stroke(); ctx.setLineDash([]);
    if (state.view.scale > 1.2 || sel) {
      const c = ring.reduce((a, p) => [a[0] + p[0] / ring.length, a[1] + p[1] / ring.length], [0, 0]);
      const [x, y] = w2s(...c);
      ctx.font = `${11 * dpr()}px system-ui`; ctx.fillStyle = '#fff'; ctx.strokeStyle = '#000'; ctx.lineWidth = 3;
      ctx.strokeText(o.id, x + 8, y - 8); ctx.fillText(o.id, x + 8, y - 8);
    }
  }
}

function drawScale() {
  const target = 120 * dpr() / state.view.scale;
  const p = Math.pow(10, Math.floor(Math.log10(target)));
  const m = [1, 2, 5].map((k) => k * p).filter((v) => v <= target).pop() || p;
  $('scale').textContent = `${m} m = ${Math.round((m * state.view.scale) / dpr())} px`;
}

function drawLegend() {
  const c = $('legend'), g = c.getContext('2d'), name = $('raster').value;
  g.clearRect(0, 0, c.width, c.height);
  if (name === 'none' || !state.river) return;
  g.font = '11px system-ui'; g.fillStyle = getComputedStyle(document.body).color;
  if (name === 'classes') {
    CLASS_NAMES.forEach((n, i) => { if (i === 0) return; g.fillStyle = `rgb(${CLASS_COLORS[i].slice(0, 3)})`; g.fillRect((i - 1) * 65, 2, 10, 10); g.fillStyle = getComputedStyle(document.body).color; g.fillText(n.split(' ')[0], (i - 1) * 65 + 13, 11); });
    return;
  }
  const [lo, hi] = layerRange(name);
  for (let x = 0; x < c.width; x++) { const col = cmap(name, x / (c.width - 1)); g.fillStyle = `rgb(${col})`; g.fillRect(x, 0, 1, 14); }
  g.fillStyle = getComputedStyle(document.body).color;
  g.fillText(lo.toFixed(2), 0, 30);
  const u = `${hi.toFixed(2)} ${CMAPS[name].unit}`; g.fillText(u, c.width - g.measureText(u).width, 30);
}

// ---------------------------------------------------------------- readout
function readout(ev) {
  const r = state.river; if (!r) return;
  const rect = canvas.getBoundingClientRect();
  const [x, y] = s2w((ev.clientX - rect.left) * dpr(), (ev.clientY - rect.top) * dpr());
  if (x < 0 || y < 0 || x > r.width || y > r.height) { $('readout').textContent = ''; return; }
  const s = r.sample(x, y), [E, N] = r.toLV95(x, y);
  const dir = (Math.atan2(s.u, s.v) * 180 / Math.PI + 360) % 360;
  const lines = [`E ${E.toFixed(1)}  N ${N.toFixed(1)}  (LV95)`, `bed ${s.bed.toFixed(2)} m   class ${CLASS_NAMES[s.cls]}`];
  if (s.wet) {
    lines.push(`depth ${s.depth.toFixed(2)} m   WSE ${s.wse.toFixed(2)} m`);
    lines.push(`speed ${s.speed.toFixed(2)} m/s  → ${dir.toFixed(0)}°   Fr ${s.froude.toFixed(2)}   σ ${s.speed_std.toFixed(2)}`);
  } else lines.push(s.solid ? 'solid obstacle' : 'dry');
  $('readout').textContent = lines.join('\n');
}

// ---------------------------------------------------------------- interaction
let drag = null;
canvas.addEventListener('pointerdown', (ev) => {
  const rect = canvas.getBoundingClientRect();
  const sx = (ev.clientX - rect.left) * dpr(), sy = (ev.clientY - rect.top) * dpr();
  const w = s2w(sx, sy);
  if (state.placing) { place(w, ev); return; }
  const hit = state.server && $('showObstacles').checked ? hitObstacle(w) : null;
  if (hit) { select(hit); drag = { mode: 'obstacle', o: hit, last: w }; }
  else drag = { mode: 'pan', sx, sy, cx: state.view.cx, cy: state.view.cy };
  canvas.setPointerCapture(ev.pointerId);
  canvas.classList.add('dragging');
});
canvas.addEventListener('pointermove', (ev) => {
  readout(ev);
  if (!drag) return;
  const rect = canvas.getBoundingClientRect();
  const sx = (ev.clientX - rect.left) * dpr(), sy = (ev.clientY - rect.top) * dpr();
  if (drag.mode === 'pan') {
    state.view.cx = drag.cx - (sx - drag.sx) / state.view.scale;
    state.view.cy = drag.cy + (sy - drag.sy) / state.view.scale;
  } else {
    const w = s2w(sx, sy), dx = w[0] - drag.last[0], dy = w[1] - drag.last[1];
    drag.last = w; moveObstacle(drag.o, dx, dy); markDirty(); renderForm();
  }
  draw();
});
canvas.addEventListener('pointerup', () => { drag = null; canvas.classList.remove('dragging'); });
canvas.addEventListener('wheel', (ev) => {
  ev.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const sx = (ev.clientX - rect.left) * dpr(), sy = (ev.clientY - rect.top) * dpr();
  const before = s2w(sx, sy);
  state.view.scale = Math.min(80, Math.max(0.2, state.view.scale * Math.exp(-ev.deltaY * 0.0015)));
  const after = s2w(sx, sy);
  state.view.cx += before[0] - after[0]; state.view.cy += before[1] - after[1];
  draw();
}, { passive: false });
canvas.addEventListener('dblclick', (ev) => { if (state.placing === 'polygon' && state.polyDraft.length >= 3) finishPolygon(); else if (!state.placing) { fit(); draw(); } });

function moveObstacle(o, dx, dy) {
  const s = o.shape;
  const r3 = (v) => Math.round(v * 100) / 100;
  if (s.center) s.center = [r3(s.center[0] + dx), r3(s.center[1] + dy)];
  if (s.coords) s.coords = s.coords.map((p) => [r3(p[0] + dx), r3(p[1] + dy)]);
}

// ---------------------------------------------------------------- editor
const TEMPLATES = {
  pier: (c) => ({ kind: 'pier', shape: { type: 'circle', center: c, r: 1.5 }, elevation: { mode: 'height_above_bed', value: 6.0, profile: 'flat' }, roughness_n: 0.015, solid: true }),
  boulder: (c) => ({ kind: 'boulder', shape: { type: 'ellipse', center: c, rx: 1.5, ry: 1.0, angle_deg: 0 }, elevation: { mode: 'height_above_bed', value: 1.2, profile: 'dome' }, roughness_n: 0.05, solid: false }),
  polygon: (coords) => ({ kind: 'sill', shape: { type: 'polygon', coords }, elevation: { mode: 'height_above_bed', value: 0.5, profile: 'flat' }, roughness_n: 0.05, solid: false }),
};
function newId(kind) {
  const ids = new Set(state.edits.obstacles.map((o) => o.id));
  let i = 1; while (ids.has(`${kind}-${i}`)) i++; return `${kind}-${i}`;
}
function place(w, ev) {
  const lv = state.river.toLV95(...w).map((v) => Math.round(v * 100) / 100);
  if (state.placing === 'observation') { addObservation(lv); stopPlacing(); return; }
  if (state.placing === 'polygon') { state.polyDraft.push(w); draw(); return; }
  const o = { id: newId(state.placing), ...TEMPLATES[state.placing](lv), source: 'manual (viewer)', confidence: 'user' };
  state.edits.obstacles.push(o); stopPlacing(); select(o); markDirty();
}
function finishPolygon() {
  const coords = state.polyDraft.map((p) => state.river.toLV95(...p).map((v) => Math.round(v * 100) / 100));
  coords.push(coords[0]);
  const o = { id: newId('polygon'), ...TEMPLATES.polygon(coords), source: 'manual (viewer)', confidence: 'user' };
  state.edits.obstacles.push(o); stopPlacing(); select(o); markDirty();
}
function stopPlacing() { state.placing = null; state.polyDraft = []; canvas.classList.remove('placing'); $('addHint').hidden = true; draw(); }
document.querySelectorAll('[data-add]').forEach((b) => b.addEventListener('click', () => {
  if (!state.server) return;
  state.placing = b.dataset.add; state.polyDraft = [];
  canvas.classList.add('placing');
  $('addHint').hidden = false;
  $('addHint').textContent = state.placing === 'polygon' ? 'Click vertices on the map, double-click to finish (Esc cancels).' : 'Click on the map to place (Esc cancels).';
}));
window.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape') stopPlacing();
  if ((ev.key === 'Delete') && state.selected && document.activeElement === document.body) deleteSelected();
});

function select(o) { state.selected = o; renderList(); renderForm(); draw(); }
function deleteSelected() {
  state.edits.obstacles = state.edits.obstacles.filter((o) => o !== state.selected);
  state.selected = null; markDirty(); renderList(); renderForm(); draw();
}

function renderList() {
  const ul = $('obsList'); ul.innerHTML = '';
  for (const o of state.edits?.obstacles || []) {
    const li = document.createElement('li');
    li.className = o === state.selected ? 'sel' : '';
    li.innerHTML = `<span>${o.id}</span><span class="k">${o.kind}${o.solid ? ' · solid' : ''}${o.enabled === false ? ' · off' : ''}</span>`;
    li.onclick = () => { select(o); const ring = obstacleRing(o); state.view.cx = ring[0][0]; state.view.cy = ring.reduce((a, p) => a + p[1], 0) / ring.length; state.view.scale = Math.max(state.view.scale, 6); draw(); };
    ul.appendChild(li);
  }
}

function field(label, value, onchange, opts = {}) {
  const l = document.createElement('label');
  if (opts.full) l.className = 'full';
  l.textContent = label;
  let inp;
  if (opts.options) { inp = document.createElement('select'); opts.options.forEach((v) => { const op = new Option(v, v); inp.add(op); }); inp.value = value; }
  else if (opts.checkbox) { inp = document.createElement('input'); inp.type = 'checkbox'; inp.checked = !!value; }
  else if (opts.textarea) { inp = document.createElement('textarea'); inp.rows = 3; inp.value = value ?? ''; }
  else { inp = document.createElement('input'); inp.type = opts.text ? 'text' : 'number'; inp.step = opts.step || 'any'; inp.value = value ?? ''; }
  inp.addEventListener('change', () => {
    const v = opts.checkbox ? inp.checked : (opts.text || opts.options || opts.textarea) ? inp.value : parseFloat(inp.value);
    onchange(v); markDirty(); renderList(); draw();
  });
  l.appendChild(inp);
  $('obsForm').appendChild(l);
}

function renderForm() {
  const f = $('obsForm'); f.innerHTML = '';
  const o = state.selected;
  if (!o || !state.server) { f.hidden = true; return; }
  f.hidden = false;
  const s = o.shape;
  field('id', o.id, (v) => { o.id = v; }, { text: true });
  field('kind', o.kind, (v) => { o.kind = v; }, { text: true });
  field('shape', s.type, (v) => { convertShape(o, v); renderForm(); }, { options: ['circle', 'ellipse', 'polygon'] });
  field('solid (wall)', o.solid, (v) => { o.solid = v; }, { checkbox: true });
  if (s.center) {
    field('E [LV95]', s.center[0], (v) => { s.center[0] = v; });
    field('N [LV95]', s.center[1], (v) => { s.center[1] = v; });
  }
  if (s.type === 'circle') field('radius [m]', s.r, (v) => { s.r = v; }, { step: 0.1 });
  if (s.type === 'ellipse') {
    field('rx [m]', s.rx, (v) => { s.rx = v; }, { step: 0.1 });
    field('ry [m]', s.ry, (v) => { s.ry = v; }, { step: 0.1 });
    field('angle [°]', s.angle_deg || 0, (v) => { s.angle_deg = v; }, { step: 5 });
  }
  if (s.type === 'polygon') field('coords (LV95 JSON)', JSON.stringify(s.coords), (v) => { try { s.coords = JSON.parse(v); } catch { alert('invalid JSON'); } }, { textarea: true, full: true });
  const el = (o.elevation ||= { mode: 'height_above_bed', value: 1, profile: 'flat' });
  field('elevation mode', el.mode, (v) => { el.mode = v; }, { options: ['height_above_bed', 'absolute_top', 'below_water_surface'] });
  field('value [m]', el.value, (v) => { el.value = v; }, { step: 0.1 });
  field('profile', el.profile || 'flat', (v) => { el.profile = v; }, { options: ['flat', 'dome'] });
  field('Manning n', o.roughness_n, (v) => { o.roughness_n = v; }, { step: 0.005 });
  field('enabled', o.enabled !== false, (v) => { o.enabled = v; }, { checkbox: true });
  field('source / note', o.source || '', (v) => { o.source = v; }, { textarea: true, full: true });
  const d = state.river.obstacles.find((x) => x.id === o.id);
  const info = document.createElement('div'); info.className = 'full small muted';
  info.textContent = d ? `last build: base ${d.base_elevation} m, top ${d.top_elevation} m, height ${d.height} m` : 'not in the current asset yet (run to apply)';
  f.appendChild(info);
  const del = document.createElement('button'); del.type = 'button'; del.className = 'danger full'; del.textContent = 'Delete obstacle';
  del.onclick = deleteSelected; f.appendChild(del);
}

function convertShape(o, type) {
  const ring = obstacleRing(o).map((p) => state.river.toLV95(...p));
  const c = ring.reduce((a, p) => [a[0] + p[0] / ring.length, a[1] + p[1] / ring.length], [0, 0]).map((v) => Math.round(v * 100) / 100);
  const R = Math.sqrt(area(obstacleRing(o)) / Math.PI);
  if (type === 'circle') o.shape = { type, center: c, r: +R.toFixed(2) };
  if (type === 'ellipse') o.shape = { type, center: c, rx: +R.toFixed(2), ry: +R.toFixed(2), angle_deg: 0 };
  if (type === 'polygon') o.shape = { type, coords: ring.filter((_, i) => i % 6 === 0).concat([ring[0]]).map((p) => p.map((v) => Math.round(v * 100) / 100)) };
}

// ---------------------------------------------------------------- params, save, run
function bindParams() {
  const e = state.edits;
  e.simulation ||= {};
  const bind = (id, get, set) => { const el = $(id); el.value = get(); el.disabled = !state.server; el.onchange = () => { set(parseFloat(el.value)); markDirty(); }; };
  bind('pQ', () => e.simulation.discharge ?? state.river.manifest.simulation.discharge_m3s, (v) => { e.simulation.discharge = v; });
  bind('pQref', () => e.bathymetry.reference_discharge, (v) => { e.bathymetry.reference_discharge = v; });
  bind('pDepthScale', () => e.bathymetry.depth_scale, (v) => { e.bathymetry.depth_scale = v; });
  bind('pN', () => e.bathymetry.manning_n, (v) => { e.bathymetry.manning_n = v; });
  bind('pTilt', () => e.bathymetry.bed_tilt_permille, (v) => { e.bathymetry.bed_tilt_permille = v; });
}
function markDirty() { $('dirty').hidden = JSON.stringify(state.edits) === state.savedEdits; }
async function save() {
  const r = await fetch('/api/edits', { method: 'PUT', body: JSON.stringify(state.edits) });
  const j = await r.json();
  if (!r.ok) { alert(`Save failed: ${j.error}`); return false; }
  state.savedEdits = JSON.stringify(state.edits); markDirty(); return true;
}
async function run(quick, stagesOverride) {
  if (!(await save())) return;
  if (state.videos && !(await saveVideos())) return;
  const stages = stagesOverride || ['import:video', 'build', 'simulate', 'validate', 'export'];
  const r = await fetch('/api/run', { method: 'POST', body: JSON.stringify({ quick, stages }) });
  if (!r.ok) { alert((await r.json()).error); return; }
  $('log').hidden = false; $('log').textContent = '';
  ['runQuick', 'runFull'].forEach((id) => { $(id).disabled = true; });
  const poll = async () => {
    const s = await (await fetch('/api/status')).json();
    $('log').textContent = s.log.join('\n'); $('log').scrollTop = 1e9;
    if (s.running) { setTimeout(poll, 1000); return; }
    ['runQuick', 'runFull'].forEach((id) => { $(id).disabled = false; });
    if (!s.error) await loadAsset(true); else await loadFusion();
  };
  poll();
}
$('save').onclick = save;
$('runQuick').onclick = () => run(true);
$('runFull').onclick = () => run(false);

// ---------------------------------------------------------------- loading
function simInfo() {
  const s = state.river.manifest.simulation;
  const rows = [
    ['Discharge', `${s.discharge_m3s} m³/s`], ['Simulated', `${s.simulated_time_s} s (avg ${s.averaging_time_s} s)`],
    ['Q check 10/50/90 %', s.discharge_check_m3s.map((q) => q.toFixed(1)).join(' / ')],
    ['Mass balance error', `${(s.mass_balance_error * 100).toFixed(1)} %`],
    ['Max speed / depth', `${s.max_speed_ms} m/s / ${s.max_depth_m} m`], ['Max Froude', s.max_froude],
    ['Wet area', `${(s.wet_area_m2 / 1e4).toFixed(2)} ha`], ['Run type', s.quick ? 'QUICK (not converged)' : 'full'],
  ];
  $('simInfo').innerHTML = rows.map(([k, v]) => `<div><span class="muted">${k}</span><span>${v}</span></div>`).join('');
}

async function loadAsset(keepView = false) {
  const bust = `?t=${Date.now()}`;
  const river = await loadRiverAsset(state.assetUrl, { read: async (p) => { const r = await fetch(state.assetUrl + p + bust); if (!r.ok) throw new Error(`${p}: ${r.status}`); return r.arrayBuffer(); } });
  state.river = river; state.layerCanvas = {};
  state.features = await (await fetch(state.assetUrl + river.manifest.geometry.features_lv95 + bust)).json();
  const img = new Image(); img.src = state.assetUrl + river.manifest.textures.ortho.file + bust;
  img.onload = () => { state.ortho = img; draw(); };
  if (state.server) {
    state.edits = await (await fetch('/api/edits')).json();
  } else {
    // static mode: show the obstacles stored in the asset (read-only)
    const gj = await (await fetch(state.assetUrl + river.manifest.geometry.obstacles_lv95 + bust)).json();
    state.edits = { obstacles: gj.features.map((f) => ({ id: f.id, kind: f.properties.kind, shape: f.properties.shape, solid: f.properties.solid })) };
  }
  state.savedEdits = JSON.stringify(state.edits);
  state.selected = state.selected && state.edits.obstacles.find((o) => o.id === state.selected.id);
  $('title').textContent = river.manifest.title;
  $('subtitle').textContent = `${river.nx}×${river.ny} cells @ ${river.cell} m · ${river.manifest.crs.horizontal}`;
  $('editState').textContent = state.server ? '' : '(read-only: start `rivergen serve` to edit)';
  if (state.server) { bindParams(); await loadFusion(); }
  simInfo(); renderList(); renderForm(); markDirty(); drawLegend();
  if (!keepView) fit();
  draw();
}

async function init() {
  const params = new URLSearchParams(location.search);
  try {
    const r = await fetch('/api/project');
    if (r.ok) { const p = await r.json(); state.server = true; state.assetUrl = params.get('asset') || p.asset; }
  } catch { /* static hosting */ }
  if (!state.assetUrl) state.assetUrl = params.get('asset') || '../assets/bad-ragaz-rail-a13/';
  if (!state.server) {
    document.querySelectorAll('#params button, [data-add]').forEach((b) => { b.disabled = true; });
    ['channels', 'videoSec', 'valSec'].forEach((id) => { $(id).hidden = true; });
  }
  resize();
  try { await loadAsset(); } catch (e) { $('subtitle').textContent = `Could not load asset at ${state.assetUrl}: ${e.message}. Run \`rivergen all\` first.`; }
}

['raster', 'opacity'].forEach((id) => $(id).addEventListener('input', () => { drawLegend(); draw(); }));
document.querySelectorAll('input[name=base], #arrows, #arrowSpacing, #showObstacles, #showFeatures, #showGrid, #showTrack, #showEvidence, #showHints').forEach((el) => el.addEventListener('input', draw));


// ================================================================ input channels, fusion & video
const CAND_COLORS = { auto: '#43a047', suggested: '#fbc02d', modelled: '#ffffff', hint: '#4dd0e1', rejected: '#9e9e9e' };

async function loadFusion() {
  try {
    state.fusion = await (await fetch('/api/fusion')).json();
    state.videos = await (await fetch('/api/videos')).json();
    state.savedVideos = JSON.stringify(state.videos);
  } catch (e) { console.warn('fusion data unavailable', e); return; }
  buildCenterline();
  renderChannels(); renderCandidates(); renderVideoPanel(); renderValidation(); draw();
}

function renderChannels() {
  const f = state.fusion, ev = f.evidence;
  const row = (name, txt) => `<div><b>${name}</b> <span class="muted">${txt}</span></div>`;
  const lm = Object.values(f.landmarks).map((l) => l.id).join(', ') || 'none';
  const vids = state.videos.videos.length;
  $('chanStatus').innerHTML =
    row('Topo', `${f.channels.topo.provider} · ${ev.topo.length} emergent objects · landmarks: ${lm}`) +
    row('Imagery', `${f.channels.imagery.provider} · ${ev.imagery.length} whitewater patches`) +
    row('Video', `${vids} video(s) · ${ev.video.length} observations · ${f.segments.length} speed segments`);
}

function renderCandidates() {
  const ul = $('candList'); ul.innerHTML = '';
  const showHints = $('showHints').checked;
  for (const c of state.fusion.candidates) {
    if (c.status === 'hint' && !showHints) continue;
    const li = document.createElement('li');
    li.innerHTML = `<span><span class="badge st-${c.status}">${c.status}</span> ${c.kind}</span>
      <span class="k">${(c.confidence * 100).toFixed(0)}% · ${c.channels.join('+')}</span>`;
    li.title = `evidence: ${c.evidence.join(', ')}${c.explained_by.length ? '\nexplained by: ' + c.explained_by.join(', ') : ''}`;
    li.onclick = () => { const [x, y] = toLocal(c.position); state.view.cx = x; state.view.cy = y; state.view.scale = Math.max(state.view.scale, 5); draw(); };
    if (c.obstacle && ['suggested', 'auto'].includes(c.status)) {
      const acc = document.createElement('button'); acc.textContent = 'accept';
      acc.title = 'copy into the manual edits (then it is yours to adjust)';
      acc.onclick = (e) => { e.stopPropagation(); acceptCandidate(c); };
      const rej = document.createElement('button'); rej.textContent = 'reject';
      rej.onclick = (e) => { e.stopPropagation(); rejectCandidate(c); };
      li.append(acc, rej);
    }
    ul.appendChild(li);
  }
  if (!ul.children.length) ul.innerHTML = '<li class="muted">no candidates (add video observations to create some)</li>';
}

function acceptCandidate(c) {
  if (state.edits.obstacles.some((o) => o.id === c.id)) return;
  state.edits.obstacles.push(JSON.parse(JSON.stringify(c.obstacle)));
  c.status = 'modelled'; markDirty(); renderList(); renderCandidates(); draw();
}
function rejectCandidate(c) {
  state.edits.rejected_candidates ||= [];
  if (!state.edits.rejected_candidates.includes(c.id)) state.edits.rejected_candidates.push(c.id);
  c.status = 'rejected'; markDirty(); renderCandidates(); draw();
}

function renderValidation() {
  const v = state.fusion.validation;
  if (!v) { $('valInfo').textContent = 'run a simulation first'; return; }
  const s = v.summary;
  const pct = s.whitewater_area_total_m2 ? (100 * s.whitewater_area_matched_m2 / s.whitewater_area_total_m2).toFixed(0) : '–';
  let html = `<div><span class="muted">Imagery whitewater reproduced</span><span>${s.whitewater_patches_matched} patches (${pct}% of area)</span></div>
    <div><span class="muted">Video features reproduced</span><span>${s.video_features_matched}</span></div>`;
  for (const sg of v.speed_segments) {
    html += `<div><span class="muted">${sg.from}→${sg.to}</span><span>obs ${sg.speed_ms} / model ${sg.model_surface_speed_ms} m/s${sg.drift_fraction >= 0.8 ? ' (drift)' : ''}</span></div>`;
  }
  if (v.calibration?.suggested_manning_n) html += `<div><span class="muted">Suggested Manning n</span><span>${v.calibration.suggested_manning_n} (now ${v.calibration.current_manning_n})</span></div>`;
  else html += `<div class="muted">${v.calibration?.note || ''}</div>`;
  $('valInfo').innerHTML = html;
}

// ---------------------------------------------------------------- evidence drawing
function drawFusion() {
  const f = state.fusion;
  if ($('showEvidence').checked) {
    for (const e of f.evidence.imagery) {
      if (drawGeo(e.geometry) !== 'poly') continue;
      ctx.fillStyle = 'rgba(77,208,225,.28)'; ctx.fill('evenodd');
      ctx.strokeStyle = 'rgba(77,208,225,.9)'; ctx.lineWidth = 1; ctx.stroke();
    }
    for (const e of f.evidence.topo) {
      if (drawGeo(e.geometry) !== 'poly') continue;
      ctx.strokeStyle = '#ff9800'; ctx.lineWidth = 2 * dpr(); ctx.setLineDash([3, 2]); ctx.stroke(); ctx.setLineDash([]);
    }
    for (const e of f.evidence.video) {
      const [x, y] = w2s(...toLocal(e.geometry.coordinates));
      const r = Math.max(4 * dpr(), e.properties.uncertainty_m * state.view.scale);
      ctx.beginPath(); ctx.arc(x, y, r, 0, 2 * Math.PI); ctx.strokeStyle = 'rgba(236,64,122,.7)'; ctx.lineWidth = 1; ctx.stroke();
      ctx.beginPath(); ctx.arc(x, y, 4 * dpr(), 0, 2 * Math.PI); ctx.fillStyle = '#ec407a'; ctx.fill();
    }
  }
  const showHints = $('showHints').checked;
  for (const c of f.candidates) {
    if (c.status === 'hint' && !showHints) continue;
    const [x, y] = w2s(...toLocal(c.position));
    const r = (c.status === 'hint' ? 3 : 6) * dpr();
    ctx.beginPath(); ctx.moveTo(x, y - r); ctx.lineTo(x + r, y); ctx.lineTo(x, y + r); ctx.lineTo(x - r, y); ctx.closePath();
    ctx.fillStyle = CAND_COLORS[c.status]; ctx.fill(); ctx.strokeStyle = '#000'; ctx.lineWidth = 1; ctx.stroke();
  }
  for (const l of Object.values(f.landmarks)) {
    const [x, y] = w2s(...toLocal(l.point));
    ctx.font = `${11 * dpr()}px system-ui`; ctx.fillStyle = '#fff'; ctx.strokeStyle = '#000'; ctx.lineWidth = 3;
    ctx.strokeText(`⌂ ${l.id}`, x + 6, y + 14); ctx.fillText(`⌂ ${l.id}`, x + 6, y + 14);
  }
}

// ---------------------------------------------------------------- video registration (client mirror of channels/video.py)
function buildCenterline() {
  const f = state.features?.features.find((x) => x.properties.kind === 'centerline');
  if (!f) { state.cl = null; return; }
  const pts = f.geometry.coordinates.map(toLocal), cum = [0];
  for (let i = 1; i < pts.length; i++) cum.push(cum[i - 1] + Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]));
  state.cl = { pts, cum };
}
function clAt(s) {
  const { pts, cum } = state.cl;
  s = Math.min(cum[cum.length - 1], Math.max(0, s));
  let i = 1; while (i < cum.length - 1 && cum[i] < s) i++;
  const f = (s - cum[i - 1]) / Math.max(cum[i] - cum[i - 1], 1e-9);
  return [pts[i - 1][0] + f * (pts[i][0] - pts[i - 1][0]), pts[i - 1][1] + f * (pts[i][1] - pts[i - 1][1])];
}
const interp = (x, xs, ys) => {
  if (x <= xs[0]) return ys[0];
  if (x >= xs[xs.length - 1]) return ys[ys.length - 1];
  let i = 1; while (xs[i] < x) i++;
  return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - xs[i - 1]) / (xs[i] - xs[i - 1]);
};
function boatAt(v, t) {
  const tr = state.fusion?.tracks.find((x) => x.properties.video === v.id && x.properties.method === 'gps');
  if (tr) {
    const ts = tr.properties.t, c = tr.geometry.coordinates;
    if (t < ts[0] || t > ts[ts.length - 1]) return null;
    return toLocal([interp(t, ts, c.map((p) => p[0])), interp(t, ts, c.map((p) => p[1]))]);
  }
  if (!state.cl) return null;
  const lms = state.fusion.landmarks;
  const passes = (v.registration?.landmarks || []).filter((l) => lms[l.landmark]).map((l) => [+l.t, lms[l.landmark].station]).sort((a, b) => a[0] - b[0]);
  if (passes.length < 2) return null;
  const ts = passes.map((p) => p[0]), ss = passes.map((p) => p[1]);
  for (let i = 1; i < ss.length; i++) if (ss[i] <= ss[i - 1]) return null;
  const v0 = (ss[1] - ss[0]) / (ts[1] - ts[0]), n = ts.length, v1 = (ss[n - 1] - ss[n - 2]) / (ts[n - 1] - ts[n - 2]);
  if (t < ts[0] - 30 || t > ts[n - 1] + 30) return null;
  const s = t < ts[0] ? ss[0] - (ts[0] - t) * v0 : t > ts[n - 1] ? ss[n - 1] + (t - ts[n - 1]) * v1 : interp(t, ts, ss);
  return clAt(s);
}
function currentVideo() { return state.videos?.videos.find((v) => v.id === $('videoSel').value) || null; }

function drawTrack() {
  const v = currentVideo(); if (!v || !state.fusion) return;
  const dur = state.fusion.videos[v.id]?.probe?.duration_s || $('video').duration || 0;
  const pts = [];
  for (let t = 0; t <= dur; t += 1) { const p = boatAt(v, t); if (p) pts.push(p); }
  if (pts.length > 1) { ctx.strokeStyle = 'rgba(236,64,122,.85)'; ctx.lineWidth = 2 * dpr(); ctx.setLineDash([6, 4]); drawRing(pts, false); ctx.stroke(); ctx.setLineDash([]); }
  const p = boatAt(v, $('video').currentTime || 0);
  if (p) {
    const [x, y] = w2s(...p);
    ctx.beginPath(); ctx.arc(x, y, 7 * dpr(), 0, 2 * Math.PI); ctx.fillStyle = '#ec407a'; ctx.fill();
    ctx.strokeStyle = '#fff'; ctx.lineWidth = 2 * dpr(); ctx.stroke();
  }
}

// ---------------------------------------------------------------- video panel
const fmtT = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, '0')}`;
function renderVideoPanel() {
  const sel = $('videoSel'), cur = sel.value;
  sel.innerHTML = '';
  for (const v of state.videos.videos) sel.add(new Option(v.id, v.id));
  if (!state.videos.videos.length) sel.add(new Option('— no video registered —', ''));
  sel.value = state.videos.videos.some((v) => v.id === cur) ? cur : (state.videos.videos[0]?.id || '');
  loadVideoElement(); renderVideoDetails();
}
function loadVideoElement() {
  const v = currentVideo(), el = $('video');
  $('videoBox').hidden = !v;
  if (!v) return;
  const src = `/media/${encodeURIComponent(v.id)}`;
  if (!el.src.endsWith(src)) el.src = src;
}
function renderVideoDetails() {
  const v = currentVideo();
  ['lmList', 'sugList', 'driftList', 'vobsList', 'videoMeta'].forEach((id) => { $(id).innerHTML = ''; });
  $('videoQ').value = v?.discharge_m3s ?? '';
  if (!v) { $('videoMeta').textContent = 'Put a video file inside the project folder (e.g. data/video/run.mp4) and register it with “+ Video”.'; return; }
  const info = state.fusion.videos[v.id] || {};
  $('videoMeta').textContent = info.probe ? `${v.file} · ${info.probe.duration_s.toFixed(0)} s · ${info.probe.width}×${info.probe.height} @ ${info.probe.fps.toFixed(1)} fps`
    : info.file_exists ? `${v.file} · not imported yet (press Fuse)` : `${v.file} · FILE NOT FOUND`;
  v.registration ||= { landmarks: [] };
  for (const l of Object.values(state.fusion.landmarks)) {
    const e = v.registration.landmarks.find((x) => x.landmark === l.id);
    const d = document.createElement('div');
    d.innerHTML = `<span title="${l.label}, station ${l.station} m">${l.id}</span><span>${e ? fmtT(e.t) : '<span class="muted">–</span>'}</span>`;
    const b = document.createElement('button'); b.textContent = 'passing now';
    b.onclick = () => { v.registration.landmarks = v.registration.landmarks.filter((x) => x.landmark !== l.id);
      v.registration.landmarks.push({ landmark: l.id, t: +$('video').currentTime.toFixed(2) }); videosDirty(); renderVideoDetails(); draw(); };
    d.appendChild(b);
    if (e) { const go = document.createElement('button'); go.textContent = '▶'; go.onclick = () => { $('video').currentTime = e.t; }; d.appendChild(go); }
    $('lmList').appendChild(d);
  }
  const sug = info.suggestions?.passes || [];
  if (sug.length) {
    $('sugList').innerHTML = '<div class="muted">auto-detected dark passes (probably bridges):</div>';
    for (const s of sug) {
      const d = document.createElement('div');
      d.innerHTML = `<span>${fmtT(s.t)} <span class="muted">(${s.duration_s}s, −${Math.round(s.darkening * 100)}%)</span></span>`;
      const b = document.createElement('button'); b.textContent = 'seek'; b.onclick = () => { $('video').currentTime = s.t; };
      d.appendChild(b); $('sugList').appendChild(d);
    }
  }
  for (const [i, seg] of (v.drift_segments || []).entries()) {
    const d = document.createElement('div');
    d.innerHTML = `<span>${fmtT(seg[0])} – ${fmtT(seg[1])}</span>`;
    const b = document.createElement('button'); b.textContent = '✕';
    b.onclick = () => { v.drift_segments.splice(i, 1); videosDirty(); renderVideoDetails(); };
    d.appendChild(b); $('driftList').appendChild(d);
  }
  $('driftBtn').textContent = state.driftStart != null ? `End drift (started ${fmtT(state.driftStart)})` : 'Start drift';
  for (const o of v.observations || []) {
    const li = document.createElement('li');
    li.innerHTML = `<span>${fmtT(o.t)} ${o.type}</span><span class="k">${o.position ? 'map ±5 m' : 'at boat ±15 m'}</span>`;
    li.onclick = () => { $('video').currentTime = o.t; };
    const del = document.createElement('button'); del.textContent = '✕';
    del.onclick = (e) => { e.stopPropagation(); v.observations = v.observations.filter((x) => x !== o); videosDirty(); renderVideoDetails(); };
    li.appendChild(del); $('vobsList').appendChild(li);
  }
}
function videosDirty() { $('videoSave').textContent = JSON.stringify(state.videos) === state.savedVideos ? 'Save video inputs' : 'Save video inputs *'; }
async function saveVideos() {
  const r = await fetch('/api/videos', { method: 'PUT', body: JSON.stringify(state.videos) });
  const j = await r.json();
  if (!r.ok) { alert(`Saving video inputs failed: ${j.error}`); return false; }
  state.savedVideos = JSON.stringify(state.videos); videosDirty(); return true;
}
function addObservation(position) {
  const v = currentVideo(); if (!v) return;
  v.observations ||= [];
  let k = v.observations.length + 1; while (v.observations.some((o) => o.id === `obs-${k}`)) k++;
  v.observations.push({ id: `obs-${k}`, t: +$('video').currentTime.toFixed(2), type: $('obsType').value,
    position, confidence: position ? 0.7 : 0.6, note: '' });
  videosDirty(); renderVideoDetails(); draw();
}

$('videoSel').addEventListener('change', () => { loadVideoElement(); renderVideoDetails(); draw(); });
$('videoAdd').addEventListener('click', () => {
  const file = prompt('Video file path relative to the project folder (e.g. data/video/run-2025-06.mp4):');
  if (!file) return;
  const id = (prompt('Short id for this video:', file.split('/').pop().replace(/\.[^.]+$/, '')) || '').replace(/[^A-Za-z0-9_.-]/g, '-');
  if (!id || state.videos.videos.some((v) => v.id === id)) { alert('missing or duplicate id'); return; }
  state.videos.videos.push({ id, file, discharge_m3s: null, registration: { landmarks: [] }, drift_segments: [], observations: [] });
  videosDirty(); renderVideoPanel(); $('videoSel').value = id; loadVideoElement(); renderVideoDetails();
});
$('videoQ').addEventListener('change', () => { const v = currentVideo(); if (!v) return; v.discharge_m3s = $('videoQ').value === '' ? null : +$('videoQ').value; videosDirty(); });
$('driftBtn').addEventListener('click', () => {
  const v = currentVideo(); if (!v) return;
  const t = +$('video').currentTime.toFixed(2);
  if (state.driftStart == null) state.driftStart = t;
  else { const a = Math.min(state.driftStart, t), b = Math.max(state.driftStart, t); (v.drift_segments ||= []).push([a, b]); state.driftStart = null; videosDirty(); }
  renderVideoDetails();
});
$('obsAtBoat').addEventListener('click', () => {
  const v = currentVideo(); if (!v) return;
  if (!boatAt(v, $('video').currentTime)) { alert('Register the video first (at least two landmarks or a GPX track) or use “On map”.'); return; }
  addObservation(null);
});
$('obsOnMap').addEventListener('click', () => {
  if (!currentVideo()) return;
  $('video').pause(); state.placing = 'observation'; canvas.classList.add('placing');
  $('addHint').hidden = false; $('addHint').textContent = 'Click where the observed feature is (Esc cancels).';
});
$('videoSave').addEventListener('click', saveVideos);
$('fuseRun').addEventListener('click', () => run(false, ['import:video', 'build']));
$('showHints').addEventListener('change', renderCandidates);
$('video').addEventListener('timeupdate', () => {
  const v = currentVideo(); if (!v) return;
  const t = $('video').currentTime, p = boatAt(v, t);
  $('videoTime').textContent = `t = ${fmtT(t)}` + (p ? `   boat ≈ E ${state.river.toLV95(...p)[0].toFixed(0)} N ${state.river.toLV95(...p)[1].toFixed(0)}` : '   (not registered at this time)');
  if ($('showTrack').checked) draw();
});

window.addEventListener('resize', resize);
init();

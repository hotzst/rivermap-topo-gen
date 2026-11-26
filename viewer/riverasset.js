// Minimal, dependency-free loader for rivergen river assets (format version 1).
// Works in browsers and in Node >= 18 (global fetch, or pass a custom `read(path) -> ArrayBuffer`).
//
//   import { loadRiverAsset } from './riverasset.js';
//   const river = await loadRiverAsset('assets/bad-ragaz-rail-a13/');
//   const s = river.sample(320.5, 410.2);  // local metres (x east, y north from the SW corner)
//   // -> { bed, depth, wse, u, v, speed, speed_std, froude, wet, solid, cls }
//
// Sampling is bilinear for float layers and nearest for class/flag layers.

export async function loadRiverAsset(baseUrl, { layers = null, read = null } = {}) {
  const base = baseUrl.endsWith('/') ? baseUrl : baseUrl + '/';
  const get = read || (async (p) => {
    const r = await fetch(base + p);
    if (!r.ok) throw new Error(`${p}: HTTP ${r.status}`);
    return r.arrayBuffer();
  });
  const text = async (p) => new TextDecoder().decode(await get(p));
  const manifest = JSON.parse(await text('manifest.json'));
  if (manifest.format !== 'rivergen-river-asset' || manifest.format_version !== 1) {
    throw new Error(`unsupported asset ${manifest.format} v${manifest.format_version}`);
  }
  const want = layers || Object.keys(manifest.layers);
  const data = {};
  await Promise.all(want.map(async (name) => {
    const L = manifest.layers[name];
    const buf = await get(L.file);
    data[name] = L.dtype === 'float32' ? new Float32Array(buf) : new Uint8Array(buf);
  }));
  const obstacles = JSON.parse(await text(manifest.geometry.obstacles)).obstacles;
  return new RiverAsset(manifest, data, obstacles);
}

export class RiverAsset {
  constructor(manifest, data, obstacles) {
    this.manifest = manifest;
    this.layers = data;
    this.obstacles = obstacles;
    const g = manifest.grid;
    this.nx = g.nx; this.ny = g.ny; this.cell = g.cell_size;
    this.width = g.nx * g.cell_size;   // metres (local x extent)
    this.height = g.ny * g.cell_size;  // metres (local y extent)
    this.origin = manifest.crs.origin; // LV95 of local (0,0) = SW corner
  }

  /** LV95 -> local metres */
  toLocal(E, N) { return [E - this.origin[0], N - this.origin[1]]; }
  /** local metres -> LV95 */
  toLV95(x, y) { return [x + this.origin[0], y + this.origin[1]]; }

  /** fractional (col,row) of a local point; row 0 is the north edge */
  gridPos(x, y) { return [x / this.cell - 0.5, (this.height - y) / this.cell - 0.5]; }

  index(col, row) {
    const c = Math.min(this.nx - 1, Math.max(0, Math.round(col)));
    const r = Math.min(this.ny - 1, Math.max(0, Math.round(row)));
    return r * this.nx + c;
  }

  /** bilinear sample of a float layer at local (x,y); NaNs are ignored when possible */
  bilinear(name, x, y) {
    const a = this.layers[name];
    if (!a) return undefined;
    let [c, r] = this.gridPos(x, y);
    c = Math.min(this.nx - 1, Math.max(0, c));
    r = Math.min(this.ny - 1, Math.max(0, r));
    const c0 = Math.floor(c), r0 = Math.floor(r);
    const c1 = Math.min(c0 + 1, this.nx - 1), r1 = Math.min(r0 + 1, this.ny - 1);
    const fx = c - c0, fy = r - r0;
    const w = [(1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy];
    const v = [a[r0 * this.nx + c0], a[r0 * this.nx + c1], a[r1 * this.nx + c0], a[r1 * this.nx + c1]];
    let s = 0, ws = 0;
    for (let k = 0; k < 4; k++) if (Number.isFinite(v[k])) { s += w[k] * v[k]; ws += w[k]; }
    return ws > 0 ? s / ws : NaN;
  }

  nearest(name, x, y) {
    const a = this.layers[name];
    if (!a) return undefined;
    const [c, r] = this.gridPos(x, y);
    return a[this.index(c, r)];
  }

  /** everything a physics engine typically needs at one point */
  sample(x, y) {
    const flags = this.nearest('flags', x, y) ?? 0;
    return {
      bed: this.bilinear('bed', x, y),
      depth: this.bilinear('depth', x, y),
      wse: this.bilinear('wse', x, y),
      u: this.bilinear('velocity_u', x, y),
      v: this.bilinear('velocity_v', x, y),
      speed: this.bilinear('speed', x, y),
      speed_std: this.bilinear('speed_std', x, y),
      froude: this.bilinear('froude', x, y),
      wet: (flags & 1) === 1,
      solid: (flags & 2) === 2,
      cls: this.nearest('classes', x, y),
    };
  }
}

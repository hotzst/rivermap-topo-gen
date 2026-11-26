// Example: consume a river asset from another application (Node >= 18).
//   node examples/load_asset.mjs assets/bad-ragaz-rail-a13
// In a browser, call loadRiverAsset('/assets/bad-ragaz-rail-a13/') instead (no `read` needed).
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { loadRiverAsset } from '../viewer/riverasset.js';

const dir = process.argv[2] || 'assets/bad-ragaz-rail-a13';
const read = async (p) => {
  const b = await readFile(path.join(dir, p));
  return b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength);
};
const river = await loadRiverAsset(dir, { read });
const m = river.manifest;
console.log(`${m.title}: ${river.nx}x${river.ny} cells @ ${river.cell} m, Q = ${m.simulation.discharge_m3s} m3/s`);

// Trace a passive float (a 'leaf') through the mean flow field, starting in the channel upstream.
let best = null;
for (let x = 0; x < river.width; x += 2) {          // wettest point along the southern edge
  const s = river.sample(x, 5);
  if (s.wet && (!best || s.speed > best.s.speed)) best = { x, s };
}
let [x, y] = [best.x, 5];
const dt = 0.5;
console.log('t[s]   E[LV95]     N[LV95]    depth  speed  froude');
for (let t = 0; t <= 600; t += dt) {
  const s = river.sample(x, y);
  if (!s.wet || y > river.height - 2) break;
  if (t % 30 === 0) {
    const [E, N] = river.toLV95(x, y);
    console.log(`${t.toFixed(0).padStart(4)} ${E.toFixed(1)} ${N.toFixed(1)}  ${s.depth.toFixed(2)}  ${s.speed.toFixed(2)}   ${s.froude.toFixed(2)}`);
  }
  // midpoint (RK2) integration
  const m1 = river.sample(x + 0.5 * dt * s.u, y + 0.5 * dt * s.v);
  x += dt * m1.u; y += dt * m1.v;
}
console.log('obstacles:', river.obstacles.map((o) => `${o.id} (${o.kind}${o.solid ? ', solid' : ''})`).join(', '));

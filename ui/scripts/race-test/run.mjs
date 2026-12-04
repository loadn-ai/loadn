// 一键跑全部场景：rolldown 打包 harness.ts → 逐场景独立 node 进程（模块级冷却互不污染）。
import { readFileSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const bundle = join(here, '.bundle.mjs');
const t0 = Date.now();
const b = spawnSync('npx', ['rolldown', join(here, 'harness.ts'), '--file', bundle,
  '--format', 'esm', '--platform', 'node'], { encoding: 'utf8' });
if (b.status !== 0) { console.error(b.stderr || b.stdout); process.exit(2); }
const names = [...readFileSync(join(here, 'harness.ts'), 'utf8').matchAll(/^\s+async ([a-z0-9_]+)\(\) \{/gm)]
  .map(m => m[1]);
let failed = 0;
for (const n of names) {
  const r = spawnSync('node', [bundle, n], { encoding: 'utf8' });
  const line = (r.stdout + r.stderr).split('\n').find(l => /^(PASS|FAIL)/.test(l)) || `FAIL ${n} (no output)`;
  console.log(line);
  if (r.status !== 0) failed++;
}
console.log(`${names.length - failed}/${names.length} passed in ${((Date.now() - t0) / 1000).toFixed(1)}s`);
process.exit(failed ? 1 : 0);

// Post-build contract for packages/qp-web/src/qp_web/static (run by `npm run build`).
// Checks the *shape* of the output only; third-party bundle contents are not keyword-scanned because
// React/react-router legitimately contain strings such as createElement(`style`) and import(.
// Writes build-manifest.json, which the Node-free pytest suite re-verifies on every OS.
import { createHash } from 'node:crypto';
import { readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const FRONTEND = fileURLToPath(new URL('..', import.meta.url));
const STATIC = join(FRONTEND, '..', 'src', 'qp_web', 'static');
const MANIFEST = 'build-manifest.json';
const KIB = 1024;

const SUFFIXES = new Set(['.html', '.js', '.css', '.svg', '.json', '.txt', '.md']); // == qp_web.assets.MIME_TYPES
const LIMITS = { js: 900 * KIB, css: 200 * KIB, licenses: 512 * KIB, any: KIB * KIB };
const DATA_URI = /data:\s*[a-z]+\/[a-z0-9.+-]+\s*[;,]/i;
const EXTERNAL_URL = /https?:\/\//i;

// Packages that inject <style>/<script>, pull in react-remove-scroll, or are otherwise out of scope.
export const LOCKFILE_DENYLIST = [
  'react-remove-scroll', 'react-remove-scroll-bar', 'react-style-singleton', 'use-sidecar', 'sonner', 'vaul',
  'input-otp', 'cmdk', 'radix-ui', '@radix-ui/react-dialog', '@radix-ui/react-alert-dialog',
  '@radix-ui/react-popover', '@radix-ui/react-select', '@radix-ui/react-dropdown-menu', '@radix-ui/react-menu',
  '@radix-ui/react-context-menu', '@radix-ui/react-menubar', '@radix-ui/react-navigation-menu',
  '@radix-ui/react-scroll-area', 'lightweight-charts', 'lightweight-charts-react-components', 'tw-animate-css',
  'vite-plugin-singlefile', 'framer-motion', 'motion', 'gsap', 'lenis', '@studio-freight/lenis',
];

// Inputs that determine the build output (tests excluded: they never reach the bundle).
const SOURCE_ROOTS = ['index.html', 'public', 'src', 'package.json', 'vite.config.ts', 'eslint.config.js'];
const isTest = (p) => /\.test\.tsx?$/.test(p);

const errors = [];
const fail = (msg) => errors.push(msg);
const posix = (p) => p.split(sep).join('/');
const sha256 = (buf) => createHash('sha256').update(buf).digest('hex');

function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir).sort()) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else out.push(full);
  }
  return out;
}

export function sourceSha256(frontend = FRONTEND) {
  const files = [];
  for (const root of [...SOURCE_ROOTS, ...readdirSync(frontend).filter((n) => /^tsconfig.*\.json$/.test(n))]) {
    const full = join(frontend, root);
    const list = statSync(full).isDirectory() ? walk(full) : [full];
    for (const f of list) {
      const rel = posix(relative(frontend, f));
      if (!isTest(rel)) files.push(rel);
    }
  }
  const lines = [...new Set(files)].sort().map((rel) => `${rel}\0${sha256(readFileSync(join(frontend, rel)))}\n`);
  return sha256(lines.join(''));
}

function checkShape(files) {
  const keys = files.map((f) => posix(relative(STATIC, f))).filter((k) => k !== MANIFEST);
  const js = keys.filter((k) => /^assets\/index-[A-Za-z0-9_-]+\.js$/.test(k));
  const css = keys.filter((k) => /^assets\/index-[A-Za-z0-9_-]+\.css$/.test(k));
  if (js.length !== 1) fail(`expected exactly one assets/index-*.js, found ${js.length}`);
  if (css.length !== 1) fail(`expected exactly one assets/index-*.css, found ${css.length}`);
  const expected = new Set(['index.html', 'theme-init.js', 'favicon.svg', 'THIRD-PARTY-LICENSES.md', ...js, ...css]);
  for (const k of keys) {
    if (!expected.has(k)) fail(`unexpected file in static/: ${k}`);
    if (k.split('/').some((part) => part.startsWith('.'))) fail(`dot path in static/: ${k}`);
    const dot = k.lastIndexOf('.');
    if (!SUFFIXES.has(dot >= 0 ? k.slice(dot) : '')) fail(`suffix not servable by qp_web.assets: ${k}`);
  }
  for (const k of expected) if (!keys.includes(k)) fail(`missing file in static/: ${k}`);
  return { keys, js: js[0], css: css[0] };
}

function checkSizes(keys) {
  for (const k of keys) {
    const size = statSync(join(STATIC, k)).size;
    if (size >= LIMITS.any) fail(`${k} is ${size} B (limit < 1 MiB)`);
    if (k.endsWith('.js') && k.startsWith('assets/') && size > LIMITS.js) fail(`${k} exceeds ${LIMITS.js} B`);
    if (k.endsWith('.css') && size > LIMITS.css) fail(`${k} exceeds ${LIMITS.css} B`);
    if (k === 'THIRD-PARTY-LICENSES.md' && size > LIMITS.licenses) fail(`${k} exceeds ${LIMITS.licenses} B`);
  }
}

function checkIndex(keys, js, css) {
  const html = readFileSync(join(STATIC, 'index.html'), 'utf8');
  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)];
  const classic = '<script src="/static/theme-init.js"></script>';
  const moduleTag = `<script type="module" crossorigin src="/static/${js}"></script>`;
  if (scripts.length !== 2) fail(`index.html must have exactly 2 scripts, found ${scripts.length}`);
  if (scripts.some(([, , body]) => body.trim() !== '')) fail('index.html contains an inline script body');
  const iClassic = html.indexOf(classic);
  const iModule = html.indexOf(moduleTag);
  if (iClassic < 0) fail(`index.html lacks ${classic}`);
  if (iModule < 0) fail(`index.html lacks ${moduleTag}`);
  if (iClassic >= 0 && iModule >= 0 && iClassic > iModule) fail('theme-init.js must load before the module script');
  if (!html.includes(`<link rel="stylesheet" crossorigin href="/static/${css}">`)) fail('index.html lacks the stylesheet link');
  if (!html.includes('<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">')) fail('index.html lacks the favicon link');
  if (/<style/i.test(html)) fail('index.html contains <style');
  if (/\sstyle=/i.test(html)) fail('index.html contains a style attribute');
  if (/\son[a-z]+=/i.test(html)) fail('index.html contains an inline event handler');
  for (const [, ref] of html.matchAll(/(?:href|src)="([^"]+)"/g)) {
    if (!ref.startsWith('/static/')) fail(`index.html reference outside /static/: ${ref}`);
    else if (!keys.includes(ref.slice('/static/'.length))) fail(`index.html reference to a missing file: ${ref}`);
  }
}

function checkContent(keys) {
  for (const k of keys) {
    if (!/\.(js|css|html|svg)$/.test(k)) continue;
    const text = readFileSync(join(STATIC, k), 'utf8');
    if (DATA_URI.test(text)) fail(`data: URI in ${k}`);
    // Comments cannot load anything (and keep license banners such as Tailwind's); only live CSS/HTML is checked.
    const live = text.replace(/\/\*[\s\S]*?\*\//g, '').replace(/<!--[\s\S]*?-->/g, '');
    if (/\.(css|html)$/.test(k) && EXTERNAL_URL.test(live)) fail(`external URL in ${k}`);
  }
}

export function lockfileViolations(lock) {
  const names = new Set(Object.keys(lock.packages ?? {}).map((p) => p.replace(/^.*node_modules\//, '')));
  return LOCKFILE_DENYLIST.filter((n) => names.has(n));
}

function writeManifest(keys) {
  const lockBytes = readFileSync(join(FRONTEND, 'package-lock.json'));
  const files = {};
  for (const k of [...keys].sort()) {
    const body = readFileSync(join(STATIC, k));
    files[k] = { bytes: body.length, sha256: sha256(body) };
  }
  const vite = JSON.parse(readFileSync(join(FRONTEND, 'node_modules', 'vite', 'package.json'), 'utf8')).version;
  const manifest = {
    schema: 1,
    node: process.versions.node.split('.')[0],
    vite,
    lockfile_sha256: sha256(lockBytes),
    source_sha256: sourceSha256(),
    files,
  };
  writeFileSync(join(STATIC, MANIFEST), `${JSON.stringify(manifest, null, 2)}\n`);
}

function main() {
  const files = walk(STATIC);
  const { keys, js, css } = checkShape(files);
  checkSizes(keys);
  if (js && css) checkIndex(keys, js, css);
  checkContent(keys);
  const lock = JSON.parse(readFileSync(join(FRONTEND, 'package-lock.json'), 'utf8'));
  for (const name of lockfileViolations(lock)) fail(`denied package in package-lock.json: ${name}`);
  if (errors.length) {
    for (const e of errors) console.error(`check-dist: ${e}`);
    process.exit(1);
  }
  writeManifest(keys);
  console.log(`check-dist: OK (${keys.length} files + ${MANIFEST})`);
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) main();

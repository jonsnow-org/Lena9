// Entry point of `npm start` (the command Google AI Studio runs).
// AI Studio cannot pull from GitHub, so a published copy fetches the newest release that
// GitHub built from main (branch `web-release`, see publish-web-release.yml) and runs that.
// Publish once; later merges to main arrive by themselves. Render does not use this file:
// its Dockerfile starts dist/server.cjs directly and Render redeploys on its own.
// Any failure here falls back to the code that was published. LITERIUM_SELF_UPDATE=off disables it.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const REPO = 'jonsnow-org/Lena9';
const BRANCH = 'web-release';
const MANIFEST_URL = process.env.LITERIUM_RELEASE_MANIFEST
  || `https://raw.githubusercontent.com/${REPO}/${BRANCH}/release.json`;
const ARCHIVE_URL = process.env.LITERIUM_RELEASE_ARCHIVE
  || `https://codeload.github.com/${REPO}/tar.gz/`;
const CHECK_EVERY_MS = Number(process.env.LITERIUM_UPDATE_CHECK_MS || 10 * 60 * 1000);

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const require = createRequire(import.meta.url);
const readJson = (file) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return {}; } };
const sha = (file) => createHash('sha256').update(fs.readFileSync(file)).digest('hex');

async function get(url) {
  const res = await fetch(url, { signal: AbortSignal.timeout(20000) });
  if (!res.ok) throw new Error(`HTTP ${res.status} for ${url}`);
  return res;
}

async function latestCommit() {
  const { commit } = await (await get(MANIFEST_URL)).json();
  if (!/^[a-f0-9]{40}$/.test(commit || '')) throw new Error('release.json has no commit');
  return commit;
}

async function download() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'literium-release-'));
  const archive = `${dir}.tar.gz`;
  // The archive is named by branch; the commit that counts is the one inside its release.json.
  const url = ARCHIVE_URL.endsWith('/') ? `${ARCHIVE_URL}refs/heads/${BRANCH}` : ARCHIVE_URL;
  fs.writeFileSync(archive, Buffer.from(await (await get(url)).arrayBuffer()));
  const tar = spawnSync('tar', ['-xzf', archive, '-C', dir, '--strip-components=1'], { stdio: 'inherit' });
  fs.rmSync(archive, { force: true });
  if (tar.status !== 0) throw new Error('could not unpack the release');
  if (!fs.existsSync(path.join(dir, 'dist/server.cjs'))) throw new Error('release has no server');

  // Same dependencies as the published copy: reuse them. Otherwise install the release's own.
  if (sha(path.join(dir, 'package-lock.json')) === sha(path.join(root, 'package-lock.json'))) {
    fs.symlinkSync(path.join(root, 'node_modules'), path.join(dir, 'node_modules'), 'dir');
  } else {
    const npm = spawnSync('npm', ['ci', '--omit=dev', '--no-audit', '--no-fund'], { cwd: dir, stdio: 'inherit', timeout: 180000 });
    if (npm.status !== 0) throw new Error('could not install the release dependencies');
  }
  if (fs.existsSync(path.join(root, '.env'))) fs.symlinkSync(path.join(root, '.env'), path.join(dir, '.env'));
  return dir;
}

// On a newer release, finish open requests and exit; the host starts a fresh instance that fetches it.
function watchForUpdates(running) {
  let server;
  const listen = http.Server.prototype.listen;
  http.Server.prototype.listen = function (...args) { server = this; return listen.apply(this, args); };
  const timer = setInterval(async () => {
    try {
      if ((await latestCommit()) === running) return;
      console.log('[boot] a newer release is available, restarting');
      clearInterval(timer);
      setTimeout(() => process.exit(0), 25000).unref();
      if (server) server.close(() => process.exit(0));
      else process.exit(0);
    } catch { /* try again at the next tick */ }
  }, CHECK_EVERY_MS);
  timer.unref();
}

async function main() {
  const builtIn = readJson(path.join(root, 'release.json')).commit;
  if (process.env.LITERIUM_SELF_UPDATE !== 'off') {
    try {
      const latest = await latestCommit();
      if (latest !== builtIn) {
        const dir = await download();
        const running = readJson(path.join(dir, 'release.json')).commit;
        process.chdir(dir);
        watchForUpdates(running);
        require(path.join(dir, 'dist/server.cjs'));
        console.log(`[boot] running release ${running}`);
        return;
      }
      watchForUpdates(builtIn);
    } catch (err) {
      console.error('[boot] self-update failed, running the published copy:', err.message);
    }
  }
  process.chdir(root);
  require(path.join(root, 'dist/server.cjs'));
}

main();

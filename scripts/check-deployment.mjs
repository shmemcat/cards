// Read-only smoke checks against a running combined Cards gateway.
import assert from 'node:assert/strict';
import { request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const ASSET_PATTERN = /(?:src|href)="([^"#]+\.(?:js|css)(?:\?[^"#]*)?)"/g;

export function extractAssets(html) {
  return [...html.matchAll(ASSET_PATTERN)].map(([, asset]) => asset);
}

async function runChecks() {
  const origin = new URL(process.argv[2] || 'http://localhost:3096');
  async function get(path, headers = {}) {
    // Fetch implementations can discard Host overrides; use the HTTP client for
    // virtual-host checks against a local gateway before public DNS is changed.
    if (headers.Host) {
      return new Promise((resolvePromise, reject) => {
        const request = (origin.protocol === 'https:' ? httpsRequest : httpRequest)(
          new URL(path, origin), { headers }, response => {
            const chunks = [];
            response.on('data', chunk => chunks.push(chunk));
            response.on('end', () => resolvePromise(new Response(Buffer.concat(chunks), {
              status: response.statusCode, headers: response.headers,
            })));
          });
        request.on('error', reject);
        request.end();
      });
    }
    return fetch(new URL(path, origin), { redirect: 'manual', headers });
  }
  for (const path of ['/', '/user/', '/hearts/', '/hearts/about', '/euchre/', '/euchre/about']) {
    const response = await get(path);
    assert.equal(response.status, 200, path);
    assert.match(response.headers.get('content-type'), /text\/html/, path);
    const html = await response.text();
    const assets = extractAssets(html);
    assert.ok(assets.length > 0, `expected JS/CSS assets in ${path}`);
    for (const asset of assets) {
      const assetUrl = new URL(asset, new URL(path, origin));
      const resource = await get(assetUrl.pathname + assetUrl.search);
      assert.equal(resource.status, 200, asset);
      assert.doesNotMatch(resource.headers.get('content-type'), /text\/html/, asset);
    }
  }
  for (const path of ['/__dev/mail/', '/.env', '/hearts/.env', '/euchre/.env', '/hearts/assets/missing.js', '/euchre/assets/missing.css']) {
    assert.equal((await get(path)).status, 404, path);
  }
  // Local redirects must keep the browser's HTTPS origin and never expose port 8080.
  for (const path of ['/hearts', '/euchre', '/golf', '/hand-and-foot', '/blackjack', '/user']) {
    const query = '?next=%2Fgolf%2F&value=one%20two';
    const response = await get(path + query);
    assert.equal(response.status, 308, path);
    assert.equal(response.headers.get('location'), path + '/' + query, path);
  }
  for (const [path, view] of [
    ['/verify-email', 'verify'], ['/reset-password', 'reset'],
    ['/hearts/verify-email', 'verify'], ['/hearts/reset-password', 'reset'],
  ]) {
    const response = await get(path + '?token=smoke%2Fonly');
    assert.equal(response.status, 302, path);
    assert.equal(response.headers.get('location'), `/user/?view=${view}&token=smoke%2Fonly`, path);
  }
  for (const [path, host, destination] of [
    ['/game/lobby/ABC123?invite=1', 'hearts.shmem.dev', 'https://cards.shmem.dev/hearts/game/lobby/ABC123?invite=1'],
    ['/game?resume=1', 'euchre.shmem.dev', 'https://cards.shmem.dev/euchre/game?resume=1'],
    ['/verify-email?token=smoke-only', 'hearts.shmem.dev', 'https://cards.shmem.dev/user/?view=verify&token=smoke-only'],
    ['/reset-password?token=smoke-only', 'hearts.shmem.dev', 'https://cards.shmem.dev/user/?view=reset&token=smoke-only'],
  ]) {
    const response = await get(path, { Host: host });
    assert.ok([302, 308].includes(response.status), path);
    assert.equal(response.headers.get('location'), destination, path);
  }
  assert.equal((await get('/api/health')).status, 200);
  assert.equal((await get('/api/hearts/health')).status, 200);
  // A dropped query would use the default valid category and incorrectly return 200.
  assert.equal((await get('/api/account/euchre/leaderboard?category=smoke-invalid')).status, 400);
  assert.equal((await get('/api/euchre/leaderboard?category=smoke-invalid')).status, 400);
  const session = await get('/api/account/session');
  assert.equal(session.status, 200);
  assert.equal(session.headers.get('cache-control'), 'no-store');
  assert.equal((await session.json()).user, null);
  for (const path of ['/socket.io', '/hearts/socket.io', '/euchre/socket.io']) {
    for (const slash of ['', '/']) {
      const transport = await get(`${path}${slash}?EIO=4&transport=polling`);
      assert.equal(transport.status, 200, path + slash);
      assert.match(await transport.text(), /^0\{"sid":/);
    }
  }
  console.log('Combined routes, game API aliases, assets, redirects, account API, and legacy/new Socket.IO checks passed.');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await runChecks();
}

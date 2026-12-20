import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { apiDestination, proxyTimeout } from './api-destination.mjs';
import { buildHub } from './build.mjs';
import { rewriteSplitProxy } from './split-stack.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');

test('rewriteSplitProxy rewrites handandfoot:5104 and all other service targets', async () => {
  const template = await readFile(resolve(root, 'deploy/split/proxy.conf'), 'utf8');
  const roles = ['accounts', 'hearts', 'euchre', 'golf', 'handandfoot'];
  const ports = {
    accounts: 6100,
    hearts: 6101,
    euchre: 6102,
    golf: 6103,
    handandfoot: 6104,
  };
  const rewritten = rewriteSplitProxy(template, roles, ports);
  assert.doesNotMatch(rewritten, /\bhandandfoot:5104\b/);
  assert.doesNotMatch(rewritten, /\bgolf:5003\b/);
  assert.doesNotMatch(rewritten, /\beuchre:5002\b/);
  assert.doesNotMatch(rewritten, /\bhearts:5001\b/);
  assert.doesNotMatch(rewritten, /\baccounts:5001\b/);
  assert.match(rewritten, /set \$cards_api 127\.0\.0\.1:6104;/);
  assert.match(rewritten, /set \$cards_api 127\.0\.0\.1:6103;/);
  assert.match(rewritten, /set \$cards_api 127\.0\.0\.1:6102;/);
  assert.match(rewritten, /set \$cards_api 127\.0\.0\.1:6101;/);
  assert.match(rewritten, /set \$cards_api 127\.0\.0\.1:6100;/);
});

test('proxyTimeout gives 120s to both slashless and slashed Socket.IO polling paths', () => {
  const targets = {
    accounts: new URL('http://127.0.0.1:5100/'),
    hearts: new URL('http://127.0.0.1:5101/'),
    euchre: new URL('http://127.0.0.1:5102/'),
    golf: new URL('http://127.0.0.1:5103/'),
    handandfoot: new URL('http://127.0.0.1:5104/'),
    legacy: null,
  };
  for (const path of [
    '/golf/socket.io',
    '/golf/socket.io/',
    '/hand-and-foot/socket.io',
    '/hand-and-foot/socket.io/',
    '/hearts/socket.io',
    '/hearts/socket.io/',
    '/euchre/socket.io',
    '/euchre/socket.io/',
  ]) {
    const dest = apiDestination(new URL(`http://localhost:3000${path}?EIO=4&transport=polling`), targets);
    assert.equal(proxyTimeout(dest.pathname), 120000, `expected 120s for ${path} -> ${dest.pathname}`);
  }
  for (const path of ['/api/account/session', '/api/golf/rooms', '/api/hand-and-foot/rooms']) {
    const dest = apiDestination(new URL(`http://localhost:3000${path}`), targets);
    assert.equal(proxyTimeout(dest.pathname), 15000, `expected 15s for ${path} -> ${dest.pathname}`);
  }
});

test('buildHub cache-busts hub, /user/ CSS, and JS module assets in dist without editing public', async () => {
  const out = await mkdtemp(resolve(tmpdir(), 'cards-build-'));
  const publicIndexBefore = await readFile(resolve(root, 'public/index.html'), 'utf8');
  const publicUserBefore = await readFile(resolve(root, 'public/user/index.html'), 'utf8');
  try {
    const versions = await buildHub({ sourceRoot: resolve(root, 'public'), output: out });
    const distIndex = await readFile(resolve(out, 'index.html'), 'utf8');
    const distUser = await readFile(resolve(out, 'user/index.html'), 'utf8');
    const distApp = await readFile(resolve(out, 'app.js'), 'utf8');
    const distAccount = await readFile(resolve(out, 'account.js'), 'utf8');
    const distClient = await readFile(resolve(out, 'account-client.js'), 'utf8');

    assert.match(distIndex, new RegExp(`href="/styles\\.css\\?v=${versions['styles.css']}"`));
    assert.match(distIndex, new RegExp(`src="/theme\\.js\\?v=${versions['theme.js']}"`));
    assert.match(distIndex, new RegExp(`src="/app\\.js\\?v=${versions['app.js']}"`));

    assert.match(distUser, new RegExp(`href="/styles\\.css\\?v=${versions['styles.css']}"`));
    assert.match(distUser, new RegExp(`href="/profile\\.css\\?v=${versions['profile.css']}"`));
    assert.match(distUser, new RegExp(`src="/theme\\.js\\?v=${versions['theme.js']}"`));
    assert.match(distUser, new RegExp(`src="/app\\.js\\?v=${versions['app.js']}"`));
    assert.match(distUser, new RegExp(`src="/account\\.js\\?v=${versions['account.js']}"`));

    // Shared ES module specifiers must match so the browser deduplicates module instances.
    assert.match(distApp, new RegExp(`'/account-client\\.js\\?v=${versions['account-client.js']}'`));
    assert.match(distAccount, new RegExp(`'/account-client\\.js\\?v=${versions['account-client.js']}'`));
    assert.match(distAccount, new RegExp(`'/profile-icons\\.js\\?v=${versions['profile-icons.js']}'`));
    assert.match(distClient, new RegExp(`'/profile-icons\\.js\\?v=${versions['profile-icons.js']}'`));

    assert.equal(await readFile(resolve(root, 'public/index.html'), 'utf8'), publicIndexBefore);
    assert.equal(await readFile(resolve(root, 'public/user/index.html'), 'utf8'), publicUserBefore);
  } finally {
    await rm(out, { recursive: true, force: true });
  }
});

async function runResetPasswordWhileSignedIn({ failPostResetSession = false } = {}) {
  const dir = await mkdtemp(resolve(tmpdir(), 'cards-account-js-'));
  const saved = {
    document: globalThis.document,
    window: globalThis.window,
    location: globalThis.location,
    history: globalThis.history,
    fetch: globalThis.fetch,
    FormData: globalThis.FormData,
    CustomEvent: globalThis.CustomEvent,
  };
  try {
    const iconsUrl = pathToFileURL(resolve(root, 'public/profile-icons.js')).href;
    const clientSrc = (await readFile(resolve(root, 'public/account-client.js'), 'utf8'))
      .replace("'/profile-icons.js'", JSON.stringify(iconsUrl));
    const clientPath = resolve(dir, 'account-client.mjs');
    await writeFile(clientPath, clientSrc);

    const accountSrc = (await readFile(resolve(root, 'public/account.js'), 'utf8'))
      .replace("'/account-client.js'", JSON.stringify(pathToFileURL(clientPath).href))
      .replace("'/profile-icons.js'", JSON.stringify(iconsUrl));
    const accountPath = resolve(dir, 'account.mjs');
    await writeFile(accountPath, accountSrc);

    const makeEl = () => {
      const listeners = new Map();
      const attrs = new Map();
      return {
        innerHTML: '',
        textContent: '',
        disabled: false,
        isConnected: true,
        dataset: {},
        style: {},
        classList: { toggle() {}, add() {} },
        setAttribute(k, v) { attrs.set(k, String(v)); },
        getAttribute(k) { return attrs.get(k); },
        addEventListener(type, fn) { (listeners.get(type) || listeners.set(type, []).get(type)).push(fn); },
        listeners,
        querySelector() { return null; },
        querySelectorAll() { return []; },
      };
    };

    const h1 = makeEl();
    const status = makeEl();
    const submitBtn = makeEl();
    const form = makeEl();
    form.querySelector = sel => (sel === '[type="submit"]' ? submitBtn : null);
    form.querySelectorAll = () => [];
    const navLabel = makeEl();
    navLabel.textContent = 'Alice';
    const navIcon = makeEl();
    const navLink = makeEl();
    navLink.querySelector = sel => (sel === 'span:last-child' ? navLabel : sel === '.user-icon' ? navIcon : null);

    const content = makeEl();
    content.querySelector = sel => {
      if (sel === '#account-status') return status;
      if (sel === 'form') return content.innerHTML.includes('<form') ? form : null;
      if (sel === '[type="submit"]') return submitBtn;
      return null;
    };
    content.querySelectorAll = () => [];

    const events = [];
    globalThis.CustomEvent = class CustomEvent {
      constructor(type, init = {}) { this.type = type; this.detail = init.detail; }
    };
    globalThis.FormData = class FormData {
      *[Symbol.iterator]() {
        yield ['password', 'new-password-123'];
        yield ['confirm', 'new-password-123'];
      }
    };
    globalThis.location = { search: '?view=reset&token=reset-token-1' };
    globalThis.history = { replaceState() {} };
    globalThis.window = { addEventListener() {} };
    globalThis.document = {
      title: '',
      getElementById: id => (id === 'account-content' ? content : null),
      querySelector: sel => (sel === '#account h1' ? h1 : null),
      querySelectorAll: sel => (sel === '.nav-account' ? [navLink] : []),
      dispatchEvent(event) { events.push(event); },
    };

    let sessionCalls = 0;
    let resetCompleted = false;
    globalThis.fetch = async url => {
      if (url === '/api/account/session') {
        sessionCalls += 1;
        if (resetCompleted && failPostResetSession) {
          return { ok: false, json: async () => ({ error: 'offline' }) };
        }
        const payload = resetCompleted
          ? { user: null, csrf_token: 'fresh-anon-csrf' }
          : {
              user: {
                id: '42',
                name: 'Alice',
                email: 'alice@example.test',
                profile_icon: 'cat',
                email_verified: true,
              },
              csrf_token: 'signed-in-csrf',
            };
        return { ok: true, json: async () => payload };
      }
      if (url === '/api/account/reset-password') {
        resetCompleted = true;
        return { ok: true, json: async () => ({ message: 'Password updated. Sign in with your new password.' }) };
      }
      throw new Error(`Unexpected fetch: ${url}`);
    };

    await import(`${pathToFileURL(accountPath).href}?t=${Date.now()}-${Math.random()}`);
    assert.equal(h1.textContent, 'Sign in');
    assert.equal(navLabel.textContent, 'Alice');

    const [onSubmit] = form.listeners.get('submit') || [];
    assert.ok(onSubmit, 'Reset form should attach a submit listener');
    await onSubmit({ preventDefault() {}, currentTarget: form });

    assert.equal(h1.textContent, 'Sign in');
    assert.equal(globalThis.document.title, 'Sign in · Cards');
    assert.doesNotMatch(content.innerHTML, /account-profile|Welcome Alice/);
    assert.match(content.innerHTML, /aria-label="Sign in"/);
    assert.equal(status.textContent, 'Password updated. Sign in with your new password.');
    assert.equal(navLabel.textContent, 'Guest');
    assert.ok(events.some(e => e.type === 'cards:session' && e.detail.user === null));
    assert.ok(sessionCalls >= 2);
  } finally {
    Object.assign(globalThis, saved);
    await rm(dir, { recursive: true, force: true });
  }
}

test('public/account.js delete dialog lists all games and password reset while signed in renders login view', async () => {
  const src = await readFile(resolve(root, 'public/account.js'), 'utf8');
  assert.match(
    src,
    /across Cards, Hearts, Euchre, Golf, and Hand &amp; Foot\./,
    'Delete confirmation dialog should mention Golf and Hand & Foot'
  );
  await runResetPasswordWhileSignedIn({ failPostResetSession: false });
  await runResetPasswordWhileSignedIn({ failPostResetSession: true });
});

test('public/profile-icons.js includes seal and unicorn with valid SVG markup and unique keys', async () => {
  const { PROFILE_ICONS } = await import('../public/profile-icons.js');
  const keys = PROFILE_ICONS.map(icon => icon.key);
  assert.equal(new Set(keys).size, keys.length);
  for (const key of ['seal', 'unicorn']) {
    const entry = PROFILE_ICONS.find(icon => icon.key === key);
    assert.ok(entry, `Missing ${key} in PROFILE_ICONS`);
    assert.match(entry.svg, /^<svg [^>]*viewBox="0 0 \d+ \d+"[^>]*><path fill="currentColor" d="[^"]+"><\/path><\/svg>$/);
  }
});

test('nginx configs preserve security headers across API, Socket.IO, static, and legacy vhosts', async () => {
  const nginxConf = await readFile(resolve(root, 'deploy/nginx.conf'), 'utf8');
  const apiProxy = await readFile(resolve(root, 'deploy/api-proxy.conf'), 'utf8');
  const socketProxy = await readFile(resolve(root, 'deploy/socket-proxy.conf'), 'utf8');
  const splitProxy = await readFile(resolve(root, 'deploy/split/proxy.conf'), 'utf8');

  for (const [name, content] of [
    ['deploy/api-proxy.conf', apiProxy],
    ['deploy/socket-proxy.conf', socketProxy],
  ]) {
    assert.match(content, /add_header Cache-Control "no-store" always;/, name);
    assert.match(content, /add_header X-Content-Type-Options nosniff always;/, name);
    assert.match(
      content,
      /add_header Referrer-Policy strict-origin-when-cross-origin always;/,
      name
    );
  }

  // Static asset location must re-declare security headers with `always`.
  const staticBlock = nginxConf.match(/location ~\* \\\.\(\?:js\|css[\s\S]*?\n    \}/)?.[0];
  assert.ok(staticBlock, 'Missing static asset location block');
  assert.match(staticBlock, /add_header X-Content-Type-Options nosniff always;/);
  assert.match(staticBlock, /add_header Referrer-Policy strict-origin-when-cross-origin always;/);

  // Every server block (main + 3 legacy vhosts) must set client_max_body_size and security headers.
  const serverBlocks = [...nginxConf.matchAll(/server \{[\s\S]*?\n\}/g)].map(m => m[0]);
  assert.equal(serverBlocks.length, 4);
  for (const block of serverBlocks) {
    assert.match(block, /client_max_body_size 128k;/);
    assert.match(block, /add_header X-Content-Type-Options nosniff always;/);
    assert.match(block, /add_header Referrer-Policy strict-origin-when-cross-origin always;/);
  }

  // Retired /socket.io 426 responses must advertise application/json.
  assert.match(
    splitProxy,
    /location = \/socket\.io \{ default_type application\/json; return 426 /
  );
  assert.match(
    splitProxy,
    /location \^~ \/socket\.io\/ \{ default_type application\/json; return 426 /
  );
});

test('public/account-client.js reuses cached CSRF token and falls back once on CSRF_INVALID', async () => {
  const dir = await mkdtemp(resolve(tmpdir(), 'cards-client-js-'));
  const saved = {
    document: globalThis.document,
    fetch: globalThis.fetch,
    CustomEvent: globalThis.CustomEvent,
  };
  try {
    const iconsUrl = pathToFileURL(resolve(root, 'public/profile-icons.js')).href;
    const clientSrc = (await readFile(resolve(root, 'public/account-client.js'), 'utf8'))
      .replace("'/profile-icons.js'", JSON.stringify(iconsUrl));
    const clientPath = resolve(dir, 'account-client.mjs');
    await writeFile(clientPath, clientSrc);

    globalThis.CustomEvent = class CustomEvent {
      constructor(type, init = {}) { this.type = type; this.detail = init.detail; }
    };
    globalThis.document = { dispatchEvent() {} };

    let sessionFetches = 0;
    let profileCalls = 0;
    const csrfHeaders = [];
    let mode = 'normal';

    globalThis.fetch = async (url, init = {}) => {
      if (url === '/api/account/session') {
        sessionFetches += 1;
        if (mode === 'switched-user') {
          return {
            ok: true,
            status: 200,
            json: async () => ({ user: { id: '99' }, csrf_token: `csrf-${sessionFetches}` }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ user: { id: '42' }, csrf_token: `csrf-${sessionFetches}` }),
        };
      }
      if (url === '/api/account/profile') {
        profileCalls += 1;
        csrfHeaders.push(init.headers['X-CSRF-Token']);
        if (mode === 'stale-once') {
          mode = 'normal';
          return {
            ok: false,
            status: 403,
            json: async () => ({ code: 'CSRF_INVALID', error: 'Refresh' }),
          };
        }
        if (mode === 'switched-user') {
          return {
            ok: false,
            status: 403,
            json: async () => ({ code: 'CSRF_INVALID', error: 'Refresh' }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ user: { id: '42' }, csrf_token: init.headers['X-CSRF-Token'] }),
        };
      }
      throw new Error(`Unexpected fetch: ${url}`);
    };

    const { getSession, accountRequest } = await import(`${pathToFileURL(clientPath).href}?t=${Date.now()}`);

    await getSession();
    assert.equal(sessionFetches, 1);

    // First mutation reuses cached CSRF token without another GET /api/account/session.
    await accountRequest('profile', { profile_icon: 'dog' }, '42');
    assert.equal(sessionFetches, 1);
    assert.deepEqual(csrfHeaders, ['csrf-1']);

    // Stale CSRF triggers a single getSession() refresh and retries with the new token.
    mode = 'stale-once';
    await accountRequest('profile', { profile_icon: 'cat' }, '42');
    assert.equal(sessionFetches, 2);
    assert.deepEqual(csrfHeaders, ['csrf-1', 'csrf-1', 'csrf-2']);

    // If account changed in another tab on CSRF refresh, abort without retrying the mutation.
    mode = 'switched-user';
    const beforeSwitched = profileCalls;
    await assert.rejects(
      accountRequest('profile', { profile_icon: 'owl' }, '42'),
      /Your account changed/
    );
    assert.equal(sessionFetches, 3);
    assert.equal(profileCalls, beforeSwitched + 1);
  } finally {
    Object.assign(globalThis, saved);
    await rm(dir, { recursive: true, force: true });
  }
});

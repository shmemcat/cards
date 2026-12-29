import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer, request as httpRequest } from 'node:http';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { apiDestination, proxyTimeout } from './api-destination.mjs';
import { buildHub } from './build.mjs';
import { extractAssets } from './check-deployment.mjs';
import { rewriteSplitProxy } from './split-stack.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');

test('rewriteSplitProxy rewrites handandfoot:5104, blackjack:5105, and all other service targets', async () => {
  const template = await readFile(resolve(root, 'deploy/split/proxy.conf'), 'utf8');
  const roles = ['accounts', 'hearts', 'euchre', 'golf', 'handandfoot', 'blackjack'];
  const ports = {
    accounts: 6100,
    hearts: 6101,
    euchre: 6102,
    golf: 6103,
    handandfoot: 6104,
    blackjack: 6105,
  };
  const rewritten = rewriteSplitProxy(template, roles, ports);
  assert.doesNotMatch(rewritten, /\bblackjack:5105\b/);
  assert.doesNotMatch(rewritten, /\bhandandfoot:5104\b/);
  assert.doesNotMatch(rewritten, /\bgolf:5003\b/);
  assert.doesNotMatch(rewritten, /\beuchre:5002\b/);
  assert.doesNotMatch(rewritten, /\bhearts:5001\b/);
  assert.doesNotMatch(rewritten, /\baccounts:5001\b/);
  assert.match(rewritten, /set \$cards_api 127\.0\.0\.1:6105;/);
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
    blackjack: new URL('http://127.0.0.1:5105/'),
    legacy: null,
  };
  for (const path of [
    '/golf/socket.io',
    '/golf/socket.io/',
    '/hand-and-foot/socket.io',
    '/hand-and-foot/socket.io/',
    '/blackjack/socket.io',
    '/blackjack/socket.io/',
    '/hearts/socket.io',
    '/hearts/socket.io/',
    '/euchre/socket.io',
    '/euchre/socket.io/',
  ]) {
    const dest = apiDestination(new URL(`http://localhost:3000${path}?EIO=4&transport=polling`), targets);
    assert.equal(proxyTimeout(dest.pathname), 120000, `expected 120s for ${path} -> ${dest.pathname}`);
  }
  for (const path of ['/api/account/session', '/api/golf/rooms', '/api/hand-and-foot/rooms', '/api/blackjack/rooms']) {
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
    /across Cards, Hearts, Euchre, Golf, Hand &amp; Foot, Blackjack, and Score\./,
    'Delete confirmation dialog should mention Golf, Hand & Foot, Blackjack, and Score'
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
    assert.match(content, /proxy_hide_header Cache-Control;/, name);
    assert.match(content, /proxy_hide_header X-Content-Type-Options;/, name);
    assert.match(content, /proxy_hide_header Referrer-Policy;/, name);
    assert.match(content, /add_header Cache-Control "no-store" always;/, name);
    assert.match(content, /add_header X-Content-Type-Options nosniff always;/, name);
    assert.match(
      content,
      /add_header Referrer-Policy strict-origin-when-cross-origin always;/,
      name
    );
    for (const header of ['Cache-Control', 'X-Content-Type-Options', 'Referrer-Policy']) {
      const hideIdx = content.indexOf(`proxy_hide_header ${header};`);
      const addIdx = content.indexOf(`add_header ${header} `);
      assert.ok(
        hideIdx !== -1 && addIdx !== -1 && hideIdx < addIdx,
        `${name}: proxy_hide_header ${header} must precede add_header`
      );
    }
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

async function runDeleteDialogScenario(scenario) {
  const dir = await mkdtemp(resolve(tmpdir(), 'cards-delete-dialog-'));
  const saved = {
    document: globalThis.document,
    window: globalThis.window,
    location: globalThis.location,
    history: globalThis.history,
    fetch: globalThis.fetch,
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

    const makeEl = (tag = 'div') => {
      const listeners = new Map();
      const attrs = new Map();
      const el = {
        tagName: tag.toUpperCase(),
        innerHTML: '',
        textContent: '',
        value: '',
        disabled: false,
        isConnected: true,
        open: false,
        closedCount: 0,
        removedCount: 0,
        dataset: {},
        style: {},
        classList: { toggle() {}, add() {} },
        setAttribute(k, v) { attrs.set(k, String(v)); },
        getAttribute(k) { return attrs.get(k); },
        addEventListener(type, fn) { (listeners.get(type) || listeners.set(type, []).get(type)).push(fn); },
        dispatch(type, event = { preventDefault() {} }) {
          for (const fn of listeners.get(type) || []) fn(event);
        },
        focus() {},
        append() {},
        showModal() { el.open = true; },
        close() {
          el.open = false;
          el.closedCount += 1;
          el.dispatch('close');
        },
        remove() {
          el.isConnected = false;
          el.removedCount += 1;
        },
        listeners,
        querySelector() { return null; },
        querySelectorAll() { return []; },
      };
      return el;
    };

    const h1 = makeEl('h1');
    const status = makeEl('p');
    const welcome = makeEl('p');
    const iconPreviewLabel = makeEl('span');
    const iconPreviewCircle = makeEl('button');
    const pickerInner = makeEl('div');
    const emailInput = makeEl('input');
    const emailSaveBtn = makeEl('button');
    const emailRow = makeEl('form');
    const verificationStatus = makeEl('p');
    const deleteAccountBtn = makeEl('button');
    const logoutBtn = makeEl('button');
    const loginForm = makeEl('form');
    const content = makeEl('div');
    content.querySelector = sel => ({
      '#account-status': status,
      '.account-welcome': welcome,
      '.iconPreviewLabel': iconPreviewLabel,
      '.iconPreviewCircle': iconPreviewCircle,
      '.pickerInner': pickerInner,
      '#profile-email': emailInput,
      '.emailSaveBtn': emailSaveBtn,
      '.emailRow': emailRow,
      '.verificationStatus': verificationStatus,
      '#delete-account': deleteAccountBtn,
      '#logout': logoutBtn,
      form: content.innerHTML.includes('<form') ? loginForm : null,
    }[sel] || null);
    content.querySelectorAll = () => [];

    const navLabel = makeEl('span');
    const navIcon = makeEl('span');
    const navLink = makeEl('a');
    navLink.querySelector = sel => (sel === 'span:last-child' ? navLabel : sel === '.user-icon' ? navIcon : null);

    let createdDialog = null;
    const dialogYes = makeEl('button');
    const dialogNo = makeEl('button');
    const dialogCancel = makeEl('button');
    const dialogInput = makeEl('input');
    const dialogStatus = makeEl('p');
    const dialogForm = makeEl('form');

    const windowListeners = new Map();
    globalThis.CustomEvent = class CustomEvent {
      constructor(type, init = {}) { this.type = type; this.detail = init.detail; }
    };
    globalThis.location = { search: '' };
    globalThis.history = { replaceState() {} };
    globalThis.window = {
      addEventListener(type, fn) {
        (windowListeners.get(type) || windowListeners.set(type, []).get(type)).push(fn);
      },
    };
    globalThis.document = {
      title: '',
      body: { append() {} },
      createElement(tag) {
        if (tag !== 'dialog') return makeEl(tag);
        const dialog = makeEl('dialog');
        dialog.querySelector = sel => ({
          '#delete-yes': dialogYes,
          '#delete-no': dialogNo,
          '#delete-cancel': dialogCancel,
          input: dialogInput,
          '#delete-status': dialogStatus,
          form: dialogForm,
        }[sel] || null);
        dialog.querySelectorAll = () => [dialogInput, dialogCancel];
        createdDialog = dialog;
        return dialog;
      },
      getElementById: id => (id === 'account-content' ? content : null),
      querySelector: sel => (sel === '#account h1' ? h1 : null),
      querySelectorAll: sel => (sel === '.nav-account' ? [navLink] : []),
      dispatchEvent() {},
    };

    const alice = {
      id: '42',
      name: 'Alice',
      email: 'alice@example.test',
      profile_icon: 'cat',
      email_verified: true,
    };
    const bob = {
      id: '99',
      name: 'Bob',
      email: 'bob@example.test',
      profile_icon: 'dog',
      email_verified: true,
    };

    let currentServerSession = { user: alice, csrf_token: 'alice-csrf' };
    const deleteCalls = [];
    globalThis.fetch = async (url, init = {}) => {
      if (url === '/api/account/session') {
        return { ok: true, status: 200, json: async () => currentServerSession };
      }
      if (url === '/api/account/delete') {
        deleteCalls.push(init.headers['X-CSRF-Token']);
        if (init.headers['X-CSRF-Token'] !== currentServerSession.csrf_token) {
          return {
            ok: false,
            status: 403,
            json: async () => ({ code: 'CSRF_INVALID', error: 'Refresh' }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ user: null, csrf_token: 'post-delete-csrf', message: 'Account deleted.' }),
        };
      }
      throw new Error(`Unexpected fetch: ${url}`);
    };

    await import(`${pathToFileURL(accountPath).href}?t=${Date.now()}-${Math.random()}`);
    assert.equal(navLabel.textContent, 'Alice');

    // Open Delete Account dialog as Alice and advance to the password step.
    deleteAccountBtn.dispatch('click');
    assert.ok(createdDialog && createdDialog.open);
    dialogYes.dispatch('click');
    dialogInput.value = 'alice-secret-password';

    const [onFocus] = windowListeners.get('focus') || [];
    const [onDeleteSubmit] = dialogForm.listeners.get('submit') || [];
    assert.ok(onFocus && onDeleteSubmit);

    if (scenario === 'sign-out-focus') {
      currentServerSession = { user: null, csrf_token: 'anon-csrf' };
      await onFocus();
      assert.equal(createdDialog.open, false);
      assert.equal(createdDialog.isConnected, false);
      assert.equal(navLabel.textContent, 'Guest');
      // Even if a stale submit fires, it must not throw TypeError or delete anything.
      await onDeleteSubmit({ preventDefault() {} });
      assert.deepEqual(deleteCalls, []);
      assert.doesNotMatch(dialogStatus.textContent, /TypeError|Cannot read/);
      assert.match(dialogStatus.textContent, /Your account changed/);
    } else if (scenario === 'switch-user-focus') {
      currentServerSession = { user: bob, csrf_token: 'bob-csrf' };
      await onFocus();
      assert.equal(createdDialog.open, false);
      assert.equal(createdDialog.isConnected, false);
      assert.equal(navLabel.textContent, 'Bob');
      // Even if a stale submit fires after refresh, expectedUserId stays Alice ('42'),
      // so accountRequest refuses to post delete against Bob's session.
      await onDeleteSubmit({ preventDefault() {} });
      assert.deepEqual(deleteCalls, []);
      assert.match(dialogStatus.textContent, /Your account changed/);
    } else if (scenario === 'switch-user-no-focus') {
      // Another tab switched to Bob without triggering focus here; Alice's cached CSRF
      // fails with 403 CSRF_INVALID and refresh sees Bob ('99' !== '42'), aborting retry.
      currentServerSession = { user: bob, csrf_token: 'bob-csrf' };
      await onDeleteSubmit({ preventDefault() {} });
      assert.deepEqual(deleteCalls, ['alice-csrf']);
      assert.match(dialogStatus.textContent, /Your account changed/);
    }
  } finally {
    Object.assign(globalThis, saved);
    await rm(dir, { recursive: true, force: true });
  }
}

test('public/account.js closes stale delete dialog on session change and preserves expectedUserId', async () => {
  await runDeleteDialogScenario('sign-out-focus');
  await runDeleteDialogScenario('switch-user-focus');
  await runDeleteDialogScenario('switch-user-no-focus');
});

test('check-deployment extractAssets matches all cache-busted JS and CSS assets in built HTML', async () => {
  const out = await mkdtemp(resolve(tmpdir(), 'cards-check-deploy-'));
  try {
    const versions = await buildHub({ sourceRoot: resolve(root, 'public'), output: out });
    const distIndex = await readFile(resolve(out, 'index.html'), 'utf8');
    const distUser = await readFile(resolve(out, 'user/index.html'), 'utf8');

    assert.deepEqual(extractAssets(distIndex), [
      `/styles.css?v=${versions['styles.css']}`,
      `/theme.js?v=${versions['theme.js']}`,
      `/app.js?v=${versions['app.js']}`,
    ]);
    assert.deepEqual(extractAssets(distUser), [
      `/styles.css?v=${versions['styles.css']}`,
      `/profile.css?v=${versions['profile.css']}`,
      `/theme.js?v=${versions['theme.js']}`,
      `/app.js?v=${versions['app.js']}`,
      `/account.js?v=${versions['account.js']}`,
    ]);
    assert.deepEqual(
      extractAssets('<link rel="stylesheet" href="/hearts/assets/app.css"><script src="/hearts/assets/app.js"></script><a href="/user/#top"></a>'),
      ['/hearts/assets/app.css', '/hearts/assets/app.js']
    );
  } finally {
    await rm(out, { recursive: true, force: true });
  }
});

async function runFocusSessionRaceScenario(scenario) {
  const dir = await mkdtemp(resolve(tmpdir(), 'cards-focus-race-'));
  const saved = {
    document: globalThis.document,
    window: globalThis.window,
    location: globalThis.location,
    history: globalThis.history,
    fetch: globalThis.fetch,
    FormData: globalThis.FormData,
    CustomEvent: globalThis.CustomEvent,
    localStorage: globalThis.localStorage,
    matchMedia: globalThis.matchMedia,
  };
  try {
    const iconsUrl = pathToFileURL(resolve(root, 'public/profile-icons.js')).href;
    const clientSrc = (await readFile(resolve(root, 'public/account-client.js'), 'utf8'))
      .replace("'/profile-icons.js'", JSON.stringify(iconsUrl));
    const clientPath = resolve(dir, 'account-client.mjs');
    await writeFile(clientPath, clientSrc);
    const clientUrl = pathToFileURL(clientPath).href;

    const accountSrc = (await readFile(resolve(root, 'public/account.js'), 'utf8'))
      .replace("'/account-client.js'", JSON.stringify(clientUrl))
      .replace("'/profile-icons.js'", JSON.stringify(iconsUrl));
    const accountPath = resolve(dir, 'account.mjs');
    await writeFile(accountPath, accountSrc);

    const appSrc = (await readFile(resolve(root, 'public/app.js'), 'utf8'))
      .replace("'/account-client.js'", JSON.stringify(clientUrl));
    const appPath = resolve(dir, 'app.mjs');
    await writeFile(appPath, appSrc);

    const makeEl = () => {
      const listeners = new Map();
      const attrs = new Map();
      return {
        innerHTML: '',
        textContent: '',
        value: '',
        disabled: false,
        hidden: false,
        isConnected: true,
        offsetWidth: 0,
        content: '',
        dataset: { theme: 'light' },
        style: {},
        classList: { toggle() {}, add() {}, remove() {} },
        setAttribute(k, v) { attrs.set(k, String(v)); },
        getAttribute(k) { return attrs.get(k); },
        addEventListener(type, fn) { (listeners.get(type) || listeners.set(type, []).get(type)).push(fn); },
        listeners,
        focus() {},
        append() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
      };
    };

    const h1 = makeEl();
    const status = makeEl();
    const welcome = makeEl();
    const iconPreviewLabel = makeEl();
    const iconPreviewCircle = makeEl();
    const pickerInner = makeEl();
    const emailInput = makeEl();
    const emailSaveBtn = makeEl();
    const emailRow = makeEl();
    const verificationStatus = makeEl();
    const deleteAccountBtn = makeEl();
    const logoutBtn = makeEl();
    const submitBtn = makeEl();
    const loginForm = makeEl();
    loginForm.querySelector = sel => (sel === '[type="submit"]' ? submitBtn : null);
    loginForm.querySelectorAll = () => [];
    const content = makeEl();
    content.querySelector = sel => ({
      '#account-status': status,
      '.account-welcome': welcome,
      '.iconPreviewLabel': iconPreviewLabel,
      '.iconPreviewCircle': iconPreviewCircle,
      '.pickerInner': pickerInner,
      '#profile-email': emailInput,
      '.emailSaveBtn': emailSaveBtn,
      '.emailRow': emailRow,
      '.verificationStatus': verificationStatus,
      '#delete-account': deleteAccountBtn,
      '#logout': logoutBtn,
      form: content.innerHTML.includes('<form') ? loginForm : null,
      '[type="submit"]': submitBtn,
    }[sel] || null);
    content.querySelectorAll = () => [];

    const navLabel = makeEl();
    const navIcon = makeEl();
    const navLink = makeEl();
    navLink.querySelector = sel => (sel === 'span:last-child' ? navLabel : sel === '.user-icon' ? navIcon : null);

    const themeIcon = makeEl();
    const themeToggle = makeEl();
    themeToggle.querySelector = sel => (sel === '.theme-icon' ? themeIcon : null);
    const themeMeta = makeEl();
    const docEl = makeEl();

    const windowListeners = new Map();
    const docListeners = new Map();
    globalThis.CustomEvent = class CustomEvent {
      constructor(type, init = {}) { this.type = type; this.detail = init.detail; }
    };
    globalThis.FormData = class FormData {
      *[Symbol.iterator]() {
        yield ['username', 'Alice'];
        yield ['password', 'secret-password'];
      }
    };
    globalThis.localStorage = { setItem() {}, getItem() { return null; } };
    globalThis.matchMedia = () => ({ matches: true });
    globalThis.location = { search: '' };
    globalThis.history = { replaceState() {} };
    globalThis.window = {
      addEventListener(type, fn) {
        (windowListeners.get(type) || windowListeners.set(type, []).get(type)).push(fn);
      },
    };
    globalThis.document = {
      title: '',
      documentElement: docEl,
      createElement: () => makeEl(),
      getElementById: id => (id === 'account-content' ? content : id === 'theme-toggle' ? themeToggle : null),
      querySelector: sel => (sel === '#account h1' ? h1 : sel === 'meta[name="theme-color"]' ? themeMeta : null),
      querySelectorAll: sel => (sel === '.nav-account' ? [navLink] : []),
      addEventListener(type, fn) {
        (docListeners.get(type) || docListeners.set(type, []).get(type)).push(fn);
      },
      dispatchEvent(event) {
        for (const fn of docListeners.get(event.type) || []) fn(event);
      },
    };

    const alice = {
      id: '42',
      name: 'Alice',
      email: 'alice@example.test',
      profile_icon: 'cat',
      email_verified: true,
    };
    const signedInSession = { user: alice, csrf_token: 'alice-csrf' };
    const signedOutSession = { user: null, csrf_token: 'anon-csrf' };

    let initialSessionDone = false;
    let holdFocusSession = false;
    let releaseFocusSession;
    let holdLogout = false;
    let releaseLogout;
    const mutationCsrfTokens = [];

    globalThis.fetch = (url, init = {}) => {
      if (url === '/api/account/session') {
        if (!initialSessionDone) {
          initialSessionDone = true;
          const initial = scenario === 'login' ? signedOutSession : signedInSession;
          return Promise.resolve({ ok: true, status: 200, json: async () => initial });
        }
        if (holdFocusSession) {
          holdFocusSession = false;
          const stale = scenario === 'login' ? signedOutSession : signedInSession;
          return new Promise(resolveFetch => {
            releaseFocusSession = () => resolveFetch({ ok: true, status: 200, json: async () => stale });
          });
        }
        const current = scenario === 'login' ? signedInSession : signedOutSession;
        return Promise.resolve({ ok: true, status: 200, json: async () => current });
      }
      if (url === '/api/account/logout') {
        mutationCsrfTokens.push(init.headers['X-CSRF-Token']);
        const reply = { ok: true, status: 200, json: async () => ({ user: null, csrf_token: 'post-logout-csrf' }) };
        if (holdLogout) {
          holdLogout = false;
          return new Promise(resolveFetch => {
            releaseLogout = () => resolveFetch(reply);
          });
        }
        return Promise.resolve(reply);
      }
      if (url === '/api/account/login') {
        mutationCsrfTokens.push(init.headers['X-CSRF-Token']);
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ user: alice, csrf_token: 'post-login-csrf' }),
        });
      }
      if (url === '/api/account/forgot-password') {
        mutationCsrfTokens.push(init.headers['X-CSRF-Token']);
        return Promise.resolve({ ok: true, status: 200, json: async () => ({ message: 'Sent.' }) });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    };

    await import(`${pathToFileURL(appPath).href}?t=${Date.now()}-${Math.random()}`);
    await import(`${pathToFileURL(accountPath).href}?t=${Date.now()}-${Math.random()}`);
    // Wait a tick for app.js's dynamic import('/account-client.js') listener wiring.
    await new Promise(r => setImmediate(r));

    const focusListeners = windowListeners.get('focus') || [];
    assert.equal(focusListeners.length, 2, 'Both app.js and account.js should attach focus listeners');

    if (scenario === 'logout') {
      assert.equal(h1.textContent, 'User');
      assert.equal(navLabel.textContent, 'Alice');

      // Window focus starts a slow GET /api/account/session before Sign Out click runs.
      holdFocusSession = true;
      const focusPromises = focusListeners.map(fn => fn());
      const [onLogout] = logoutBtn.listeners.get('click') || [];
      assert.ok(onLogout);
      await onLogout({ currentTarget: logoutBtn });

      assert.equal(h1.textContent, 'Sign in');
      assert.equal(navLabel.textContent, 'Guest');

      // Stale pre-logout GET /api/account/session now resolves with Alice.
      releaseFocusSession();
      await Promise.all(focusPromises);
      await new Promise(r => setImmediate(r));

      assert.equal(h1.textContent, 'Sign in');
      assert.equal(navLabel.textContent, 'Guest');

      // Verify cachedSession was NOT clobbered back to 'alice-csrf'.
      const { accountRequest } = await import(clientUrl);
      await accountRequest('forgot-password', { email: 'alice@example.test' });
      assert.deepEqual(mutationCsrfTokens, ['alice-csrf', 'post-logout-csrf']);
    } else if (scenario === 'login') {
      assert.equal(h1.textContent, 'Sign in');
      assert.equal(navLabel.textContent, 'Guest');

      holdFocusSession = true;
      const focusPromises = focusListeners.map(fn => fn());
      const [onSubmit] = loginForm.listeners.get('submit') || [];
      assert.ok(onSubmit);
      await onSubmit({ preventDefault() {}, currentTarget: loginForm });

      assert.equal(h1.textContent, 'User');
      assert.equal(navLabel.textContent, 'Alice');

      // Stale pre-login GET /api/account/session now resolves with Guest.
      releaseFocusSession();
      await Promise.all(focusPromises);
      await new Promise(r => setImmediate(r));

      assert.equal(h1.textContent, 'User');
      assert.equal(navLabel.textContent, 'Alice');

      const { accountRequest } = await import(clientUrl);
      await accountRequest('forgot-password', { email: 'alice@example.test' });
      assert.deepEqual(mutationCsrfTokens, ['anon-csrf', 'post-login-csrf']);
    } else if (scenario === 'logout-resolves-while-busy') {
      assert.equal(h1.textContent, 'User');
      assert.equal(navLabel.textContent, 'Alice');

      holdFocusSession = true;
      holdLogout = true;
      const focusPromises = focusListeners.map(fn => fn());
      const [onLogout] = logoutBtn.listeners.get('click') || [];
      const logoutPromise = onLogout({ currentTarget: logoutBtn });

      // Stale focus GET resolves while POST /logout is still in flight (busy === true).
      releaseFocusSession();
      await Promise.all(focusPromises);
      await new Promise(r => setImmediate(r));

      releaseLogout();
      await logoutPromise;
      await new Promise(r => setImmediate(r));

      assert.equal(h1.textContent, 'Sign in');
      assert.equal(navLabel.textContent, 'Guest');

      const { accountRequest } = await import(clientUrl);
      await accountRequest('forgot-password', { email: 'alice@example.test' });
      assert.deepEqual(mutationCsrfTokens, ['alice-csrf', 'post-logout-csrf']);
    }
  } finally {
    Object.assign(globalThis, saved);
    await rm(dir, { recursive: true, force: true });
  }
}

test('public/account-client.js, account.js, and app.js ignore stale window.focus session responses across mutations', async () => {
  await runFocusSessionRaceScenario('logout');
  await runFocusSessionRaceScenario('login');
  await runFocusSessionRaceScenario('logout-resolves-while-busy');
});

test('Cards ships a valid standalone PWA manifest, icons, service worker, and nginx rules', async () => {
  const manifest = JSON.parse(await readFile(resolve(root, 'public/manifest.webmanifest'), 'utf8'));
  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.start_url, '/');
  assert.equal(manifest.scope, '/');
  assert.ok(Array.isArray(manifest.icons) && manifest.icons.length >= 3);
  for (const icon of manifest.icons) {
    assert.equal(icon.type, 'image/png');
    const rel = icon.src.replace(/^\//, '');
    const bytes = await readFile(resolve(root, 'public', rel));
    assert.deepEqual([...bytes.subarray(0, 4)], [0x89, 0x50, 0x4e, 0x47], icon.src);
  }
  const sw = await readFile(resolve(root, 'public/sw.js'), 'utf8');
  assert.match(sw, /addEventListener\('fetch'/);

  for (const page of ['public/index.html', 'public/user/index.html']) {
    const html = await readFile(resolve(root, page), 'utf8');
    assert.match(html, /<link rel="manifest" href="\/manifest\.webmanifest">/);
    assert.match(html, /<link rel="apple-touch-icon" sizes="180x180" href="\/icons\/apple-touch-icon\.png">/);
  }

  const nginxConf = await readFile(resolve(root, 'deploy/nginx.conf'), 'utf8');
  assert.match(nginxConf, /location = \/manifest\.webmanifest \{[\s\S]*?default_type application\/manifest\+json;[\s\S]*?Cache-Control "no-cache" always;/);
  assert.match(nginxConf, /location = \/sw\.js \{[\s\S]*?Cache-Control "no-cache" always;/);
});

test('nginx game-frontend proxies preserve upstream Cache-Control without duplicating security headers', async () => {
  const nginxConf = await readFile(resolve(root, 'deploy/nginx.conf'), 'utf8');

  // The Cache-Control fallback map must live at http scope (before the first server block).
  const firstServerIndex = nginxConf.indexOf('server {');
  assert.ok(firstServerIndex > 0, 'Missing server block in deploy/nginx.conf');
  const httpPreamble = nginxConf.slice(0, firstServerIndex);
  assert.match(
    httpPreamble,
    /map \$upstream_http_cache_control \$cards_upstream_cache_control \{\s*'' 'no-cache';\s*default '';\s*\}/
  );

  for (const prefix of ['/hearts/', '/euchre/', '/golf/', '/hand-and-foot/', '/blackjack/']) {
    const escaped = prefix.replace(/\//g, '\\/');
    const block = nginxConf.match(new RegExp(`location \\^~ ${escaped} \\{[\\s\\S]*?\\n    \\}`))?.[0];
    assert.ok(block, `Missing proxy location block for ${prefix}`);
    assert.match(block, /proxy_hide_header X-Content-Type-Options;/, prefix);
    assert.match(block, /proxy_hide_header Referrer-Policy;/, prefix);
    assert.match(block, /add_header Cache-Control \$cards_upstream_cache_control always;/, prefix);
    assert.match(block, /add_header X-Content-Type-Options nosniff always;/, prefix);
    assert.match(block, /add_header Referrer-Policy strict-origin-when-cross-origin always;/, prefix);
    assert.doesNotMatch(block, /add_header Cache-Control\s+["']?no-cache["']?/, prefix);
  }
});

test('scripts/serve.mjs redirects /score and /score/... to SCORE_LOCAL_URL in local dev mode', async () => {
  const probe = createServer().listen(0, '127.0.0.1');
  await once(probe, 'listening');
  const port = probe.address().port;
  await new Promise(resolveClose => probe.close(resolveClose));

  const child = spawn(process.execPath, [resolve(root, 'scripts/serve.mjs')], {
    cwd: root,
    windowsHide: true,
    env: {
      ...process.env,
      NODE_ENV: 'development',
      HOST: '127.0.0.1',
      PORT: String(port),
      SCORE_LOCAL_URL: 'http://localhost:4306/',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  let logs = '';
  const ready = new Promise((resolveReady, rejectReady) => {
    const timer = setTimeout(() => rejectReady(new Error(`serve.mjs did not start:\n${logs}`)), 5000);
    child.stdout.on('data', chunk => {
      logs += chunk;
      if (logs.includes('Cards preview:')) {
        clearTimeout(timer);
        resolveReady();
      }
    });
    child.stderr.on('data', chunk => { logs += chunk; });
    child.once('exit', code => {
      clearTimeout(timer);
      rejectReady(new Error(`serve.mjs exited early (${code}):\n${logs}`));
    });
  });

  const get = path => new Promise((resolveReq, rejectReq) => {
    const req = httpRequest(
      { hostname: '127.0.0.1', port, path, method: 'GET', headers: { host: `localhost:${port}` } },
      res => {
        res.resume();
        resolveReq({ status: res.statusCode, location: res.headers.location });
      }
    );
    req.on('error', rejectReq);
    req.end();
  });

  try {
    await ready;
    assert.deepEqual(await get('/score'), { status: 302, location: 'http://localhost:4306/' });
    assert.deepEqual(await get('/score/'), { status: 302, location: 'http://localhost:4306/' });
    assert.deepEqual(await get('/score/game/42?round=2'), {
      status: 302,
      location: 'http://localhost:4306/game/42?round=2',
    });
    assert.equal((await get('/scoreboard')).status, 404);
  } finally {
    if (child.exitCode === null && child.signalCode === null && child.pid) {
      child.kill();
      await once(child, 'exit');
    }
  }
});

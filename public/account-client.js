import { PROFILE_ICONS } from '/profile-icons.js';
let pendingSession;
let cachedSession;
let sessionEpoch = 0;

export function getSessionEpoch() {
  return sessionEpoch;
}

export async function getSession() {
  if (!pendingSession) {
    const epoch = sessionEpoch;
    const request = fetch('/api/account/session', { credentials: 'same-origin', cache: 'no-store' })
      .then(async response => {
        const data = await response.json().catch(() => ({}));
        if (!response.ok || typeof data.csrf_token !== 'string') throw new Error(data.error || 'Unable to reach your account. Please try again.');
        if (epoch === sessionEpoch) cachedSession = data;
        return data;
      }).finally(() => { if (pendingSession === request) pendingSession = undefined; });
    pendingSession = request;
  }
  return pendingSession;
}

export async function accountRequest(path, data, expectedUserId) {
  let usedCache = Boolean(
    cachedSession &&
    typeof cachedSession.csrf_token === 'string' &&
    (!expectedUserId || cachedSession.user?.id === expectedUserId)
  );
  let session = usedCache ? cachedSession : await getSession();
  if (expectedUserId && session.user?.id !== expectedUserId) throw new Error('Your account changed. Please refresh and try again.');

  const send = csrfToken => {
    sessionEpoch += 1;
    pendingSession = undefined;
    return fetch('/api/account/' + path, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
      body: JSON.stringify(data || {})
    });
  };

  let response = await send(session.csrf_token);
  let result = await response.json().catch(() => ({}));
  if (usedCache && response.status === 403 && result.code === 'CSRF_INVALID') {
    cachedSession = undefined;
    session = await getSession();
    if (expectedUserId && session.user?.id !== expectedUserId) throw new Error('Your account changed. Please refresh and try again.');
    response = await send(session.csrf_token);
    result = await response.json().catch(() => ({}));
  }
  if (!response.ok) throw new Error(result.error || 'Unable to update your account. Please try again.');
  sessionEpoch += 1;
  pendingSession = undefined;
  if (typeof result.csrf_token === 'string') {
    cachedSession = { ...(cachedSession || {}), ...result };
  } else if (path === 'reset-password') {
    cachedSession = undefined;
  }
  if ('user' in result) document.dispatchEvent(new CustomEvent('cards:session', { detail: result }));
  return result;
}

export function paintAccount(session) {
  document.querySelectorAll('.nav-account').forEach(link => {
    const label = link.querySelector('span:last-child');
    if (label) label.textContent = session.user?.name || 'Guest';
    link.setAttribute('aria-label', session.user ? 'Your account' : 'Login and user settings');
    const icon = link.querySelector('.user-icon');
    if (icon) {
      const key = session.user?.profile_icon === 'robot' ? 'user-robot' : session.user?.profile_icon;
      const selected = session.user && PROFILE_ICONS.find(entry => entry.key === key);
      icon.innerHTML = selected ? selected.svg : '';
      icon.style.mask = selected ? 'none' : '';
      icon.style.webkitMask = selected ? 'none' : '';
      icon.style.background = selected ? 'none' : '';
      const svg = icon.querySelector('svg');
      if (svg) { svg.style.width = '19px'; svg.style.height = '20px'; }
    }
  });
}

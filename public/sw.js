self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (event) => {
  if (event.request.mode !== 'navigate') return;
  event.respondWith(
    fetch(event.request).catch(
      () =>
        new Response(
          '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Cards · Offline</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;padding:2rem;background:#191b22;color:#e8e2dc;font-family:system-ui,sans-serif;text-align:center}p{color:#b0a7ad}</style></head><body><main><h1>You are offline</h1><p>Reconnect to the internet to continue playing.</p></main></body></html>',
          { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
        )
    )
  );
});

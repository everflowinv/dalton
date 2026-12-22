// Dalton Web Push service worker.
// Handles push, notificationclick, and pushsubscriptionchange only — never
// intercepts fetch requests or caches any assets.

function resolveTargetUrl(data) {
  const origin = self.location.origin;
  const raw = data && typeof data.url === 'string' && data.url.trim() ? data.url.trim() : '/';
  try {
    const resolved = new URL(raw, origin);
    return resolved.origin === origin ? resolved.href : `${origin}/`;
  } catch {
    return `${origin}/`;
  }
}

async function findMatchingClient(targetPath, timeoutMs = 300) {
  const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  const sameOrigin = clients.filter((c) => c.url.startsWith(self.location.origin));
  if (!sameOrigin.length) return null;
  return new Promise((resolve) => {
    let settled = false;
    let remaining = sameOrigin.length;
    const finish = (hit) => { if (!settled) { settled = true; clearTimeout(timer); resolve(hit); } };
    const timer = setTimeout(() => finish(null), timeoutMs);
    for (const client of sameOrigin) {
      const ch = new MessageChannel();
      ch.port1.onmessage = (e) => {
        if (e.data && e.data.match) finish(client);
        else if (--remaining === 0) finish(null);
      };
      client.postMessage({ type: 'dalton-web-push-match-path', path: targetPath }, [ch.port2]);
    }
  });
}

self.addEventListener('push', (event) => {
  let payload = {};
  if (event.data) {
    try {
      payload = event.data.json() || {};
    } catch {
      payload = { body: event.data.text() };
    }
  }
  const title = typeof payload.title === 'string' && payload.title.trim() ? payload.title.trim() : '';
  const body = typeof payload.body === 'string' ? payload.body : '';
  const tag = typeof payload.tag === 'string' && payload.tag.trim() ? payload.tag.trim() : undefined;
  const url = typeof payload.url === 'string' ? payload.url : undefined;
  event.waitUntil(self.registration.showNotification(title, { body, tag, data: { url } }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = resolveTargetUrl(event.notification.data);
  const targetPath = new URL(targetUrl).pathname;
  event.waitUntil((async () => {
    // Only focus a window that confirms it is currently on this conversation.
    const open = await findMatchingClient(targetPath);
    if (open) {
      await open.focus();
      return;
    }
    if (typeof self.clients.openWindow === 'function') {
      await self.clients.openWindow(targetUrl);
    }
  })());
});

// An open page knows who is signed in and whether they want push, so it makes the
// new subscription; with none open, the next page to open does.
self.addEventListener('pushsubscriptionchange', (event) => {
  event.waitUntil((async () => {
    const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of clients) {
      client.postMessage({ type: 'dalton-web-push-subscription-changed' });
    }
  })());
});

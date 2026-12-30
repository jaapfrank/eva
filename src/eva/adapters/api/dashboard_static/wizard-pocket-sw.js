/* Eva Pocket Service Worker — Offline Shell & RFC 8291/8292 Web Push */
self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let data = { title: 'Eva Pocket', body: 'Eva heeft een bericht voor je.', url: '/?pocket=1', tag: 'eva-pocket' };
  try {
    if (event.data) {
      const parsed = event.data.json();
      if (parsed && typeof parsed === 'object') {
        data = Object.assign(data, parsed);
      }
    }
  } catch (_e) {
    try {
      const txt = event.data ? event.data.text() : '';
      if (txt) data.body = txt;
    } catch (_e2) {}
  }
  event.waitUntil(
    self.registration.showNotification(data.title || 'Eva Pocket', {
      body: data.body || '',
      icon: '/internal/v1/appliance/pocket-icon.svg',
      badge: '/internal/v1/appliance/pocket-icon.svg',
      tag: data.tag || 'eva-pocket',
      renotify: true,
      data: { url: data.url || '/?pocket=1' }
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification && event.notification.data && event.notification.data.url) || '/?pocket=1';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ('focus' in client) {
          client.focus();
          if ('navigate' in client && targetUrl) {
            try { client.navigate(targetUrl); } catch (_e) {}
          }
          return;
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});

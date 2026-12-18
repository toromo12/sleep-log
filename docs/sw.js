/* Service Worker for Sleep Advice PWA
 * Handles incoming Web Push notifications and opens/focuses the dashboard on tap.
 */

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  let payload = {
    title: "🌙 睡眠アドバイス",
    body: "今夜の推奨就寝時刻が更新されました。タップして詳細を確認してください。",
    url: "./",
    tag: "sleep-advice-daily",
    icon: "./icon-192.png?v=3",
    badge: "./icon-192.png?v=3",
  };

  if (event.data) {
    try {
      const parsed = event.data.json();
      payload = { ...payload, ...parsed };
    } catch {
      const text = event.data.text();
      if (text) {
        payload.body = text;
      }
    }
  }

  const options = {
    body: payload.body,
    icon: payload.icon || "./icon-192.png?v=3",
    badge: payload.badge || "./icon-192.png?v=3",
    tag: payload.tag || "sleep-advice-daily",
    renotify: true,
    vibrate: [120, 60, 120],
    data: {
      url: payload.url || "./",
    },
  };

  event.waitUntil(self.registration.showNotification(payload.title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();

  const rawUrl = (event.notification.data && event.notification.data.url) || "./";
  const targetUrl = new URL(rawUrl, self.registration.scope).href;

  event.waitUntil(
    self.clients
      .matchAll({ type: "window", includeUncontrolled: true })
      .then((clientList) => {
        for (const client of clientList) {
          if (client.url.startsWith(self.registration.scope) && "focus" in client) {
            return client.focus().then((focused) => {
              if (focused && "navigate" in focused && focused.url !== targetUrl) {
                return focused.navigate(targetUrl);
              }
              return focused;
            });
          }
        }
        if (self.clients.openWindow) {
          return self.clients.openWindow(targetUrl);
        }
        return undefined;
      })
  );
});

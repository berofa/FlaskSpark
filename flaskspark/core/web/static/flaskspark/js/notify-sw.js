/**
 * The service worker of browser push (flaskspark.core.eventlog.webpush), served at /sw.js: shows every pushed message
 * as a notification, also when no page of the application is open, and handles a click on it.
 *
 * A message: {title, body, url, tag, severity, ts, actions: [{action, title, url}]}. A click opens `url` (or focuses
 * a page that shows it already); an action's button POSTs its signed link (/eventlog/action/<token>) and shows the
 * answer. A critical message stays until it is dismissed. An application with a service worker of its own sets
 * config.yaml `notifications.service_worker` to it and loads this one there: importScripts("/sw.js").
 */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { title: event.data ? event.data.text() : "" };
  }
  const actions = Array.isArray(data.actions) ? data.actions : [];
  const options = {
    body: data.body || "",
    tag: data.tag || undefined,
    renotify: Boolean(data.tag),
    timestamp: data.ts ? Math.round(data.ts * 1000) : Date.now(),
    requireInteraction: data.severity === "critical",
    data: { url: data.url || "/", actions },
    actions: actions.map(({ action, title }) => ({ action, title })),
  };
  event.waitUntil(self.registration.showNotification(data.title || self.location.host, options));
});

async function focusOrOpen(url) {
  const pages = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const open = pages.find((page) => page.url === url && "focus" in page);
  if (open) return open.focus();
  return self.clients.openWindow(url);
}

async function runAction(chosen, tag) {
  let message = chosen.title;
  try {
    const response = await fetch(chosen.url, {
      method: "POST",
      headers: { Accept: "application/json" },
      credentials: "same-origin",
    });
    const answer = await response.json().catch(() => ({}));
    message = answer.message || message;
  } catch (error) {
    message = `${chosen.title}: ${error.message || error}`;
  }
  return self.registration.showNotification(message, { tag: tag ? `${tag}-action` : undefined });
}

self.addEventListener("notificationclick", (event) => {
  const data = event.notification.data || {};
  event.notification.close();
  const chosen = (data.actions || []).find((a) => a.action === event.action);
  if (chosen) {
    event.waitUntil(runAction(chosen, event.notification.tag));
    return;
  }
  event.waitUntil(focusOrOpen(new URL(data.url || "/", self.location.origin).href));
});

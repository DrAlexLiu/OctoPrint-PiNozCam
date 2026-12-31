// What a browser gets from push.ts: the service worker that shows a message,
// and the manifest that makes the printer's page a web app on an iPhone.
import { homeOf } from "./platform.ts";
import type { At } from "./platform.ts";

// It has no "fetch" listener, and its scope is its own folder: it never sees
// a request of OctoPrint and keeps nothing. Every message must show a
// notification, or the browser ends the subscription.
const SCRIPT = `self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("push", (event) => {
  let m = {};
  try { m = event.data.json(); } catch { /* shown without a text */ }
  const at = new Date(m.time || Date.now());
  const clock = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const options = { body: (m.body || "Open OctoPrint to see your printer.") + "\\n" + clock, timestamp: at.getTime(),
    data: { url: m.url || "../" } };
  if (m.tag) Object.assign(options, { tag: m.tag, renotify: true });
  if (m.image) options.image = m.image;
  event.waitUntil(self.registration.showNotification(m.title || "PiNozCam", options));
});
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(event.notification.data.url, self.location.href);
  event.waitUntil((async () => {
    const pages = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const page = pages.find((c) => new URL(c.url).pathname.startsWith(url.pathname));
    const open = () => self.clients.openWindow(url.href);
    return page ? page.focus().catch(open) : open();
  })());
});
`;

export function serviceWorker(): Response {
  return new Response(SCRIPT, {
    headers: { "Content-Type": "text/javascript; charset=utf-8", "Cache-Control": "no-store",
      "Content-Security-Policy": "default-src 'none'", "X-Content-Type-Options": "nosniff" },
  });
}

// OctoPrint's own manifest opens "/", where the gateway has nothing.
export function manifest(at: At): Response {
  const home = homeOf(at), name = at.printer;
  return new Response(JSON.stringify({
    id: home, name, short_name: name, start_url: home, scope: home, display: "standalone", background_color: "#ffffff",
    icons: [{ src: home + "static/img/apple-touch-icon-144x144.png", type: "image/png", sizes: "144x144" }],
  }), { headers: { "Content-Type": "application/manifest+json", "Cache-Control": "no-store" } });
}

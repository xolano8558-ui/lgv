// Offline support. Every request tries the PC first, so a new build reaches the phone on the next
// open; the last good copy is kept and shown only when the PC cannot be reached.
// Hashed /assets/ files never change, so they are served from cache when present.
// Cached API data never leaves the phone.
//
// Two kinds of cache, on purpose:
//  - SHELL (page + hashed code): named after VERSION, rebuilt on every upgrade; old ones are deleted at activate.
//  - API (the last good answers, what the phone shows when the PC is off): ONE fixed name, never deleted by an upgrade.
//    v8 once named it after VERSION: the upgrade deleted it, and anyone who opened the app once, then lost the PC,
//    saw "no data". Caches left by older versions (longevity-api-vN) are copied into the fixed one before they go.
const VERSION = 'v9'   // v9: notifications from Vercel too, a tap opens Lịch trình. v8: new name + icon, API cache kept across upgrades. v7: six pillars tab. v6: never cache a failed asset answer (a 404 cached in v5 left a white screen)
const SHELL = 'longevity-shell-' + VERSION, API = 'longevity-api'
self.addEventListener('install', (e) => { self.skipWaiting(); e.waitUntil(precache()) })
self.addEventListener('activate', (e) => e.waitUntil(
  keepOldApiData().then(cleanOldShells).then(() => self.clients.claim())))

// Page, manifest, icon, and the hashed files the page itself names (found by reading it), so a phone that upgrades
// and then loses the PC before its next open still has the code that goes with the new page. Only answers that
// are ok are stored (v6 rule), and a file that fails here never blocks the install.
async function precache() {
  const c = await caches.open(SHELL)
  await c.addAll(['./', 'manifest.webmanifest', 'icon-192.png'])
  try {
    const html = await (await c.match('./')).text()
    const scope = new URL('./', self.registration.scope)
    const files = [...new Set([...html.matchAll(/(?:src|href)="(\.?\/?assets\/[^"?#]+)"/g)].map((m) => new URL(m[1].replace(/^\//, ''), scope).href))]
    await Promise.all(files.map((u) => fetch(u, { cache: 'no-store' }).then((r) => { if (r.ok) return c.put(u, r) }).catch(() => {})))
  } catch { /* the page still works online; offline needs one normal open */ }
}
// Copy answers cached by older versions (longevity-api-vN) into the fixed API cache; a newer answer already there wins.
// Old caches are deleted only after every copy worked, so a failure here loses nothing.
async function keepOldApiData() {
  try {
    const old = (await caches.keys()).filter((k) => /^longevity-api-v\d+$/.test(k))
    if (!old.length) return
    const dst = await caches.open(API)
    for (const k of old) {
      const src = await caches.open(k)
      for (const req of await src.keys()) {
        if (await dst.match(req)) continue
        const r = await src.match(req)
        if (r) await dst.put(req, r)
      }
    }
    await Promise.all(old.map((k) => caches.delete(k)))
  } catch { /* keep the old caches; the next activate tries again */ }
}
async function cleanOldShells() {
  const ks = await caches.keys()
  await Promise.all(ks.filter((k) => k.startsWith('longevity-shell-') && k !== SHELL).map((k) => caches.delete(k)))
}

// Cached answers are marked with x-offline so the app can say "đang xem dữ liệu cũ".
function markOffline(r) {
  const h = new Headers(r.headers); h.set('x-offline', '1')
  return r.blob().then((b) => new Response(b, { status: r.status, headers: h }))
}
function networkFirst(req, cacheName, offlineBody) {
  return fetch(req, { cache: 'no-store' }).then((r) => { if (r.ok) { const c = r.clone(); caches.open(cacheName).then((x) => x.put(req, c)) } return r })
    .catch(() => caches.match(req).then((r) => r ? (offlineBody ? markOffline(r) : r) : (offlineBody ? new Response(offlineBody, { status: 503 }) : caches.match('./'))))
}

self.addEventListener('fetch', (e) => {
  const u = new URL(e.request.url)
  if (e.request.method !== 'GET' || u.origin !== location.origin) return
  if (u.pathname.endsWith('/api/life/ics')) return   // the browser must get the calendar file itself
  if (u.pathname.endsWith('/api/garmin') && e.request.headers.has('authorization')) return   // cloud door: never cached
  if (u.pathname.includes('/api/')) {
    e.respondWith(networkFirst(e.request, API, JSON.stringify({ offline: true })))
  } else if (u.pathname.includes('/assets/')) {
    e.respondWith(caches.match(e.request).then((r) => r || fetch(e.request).then((resp) => { if (resp.ok) { const c = resp.clone(); caches.open(SHELL).then((x) => x.put(e.request, c)) } return resp })))
  } else {
    e.respondWith(networkFirst(e.request, SHELL))
  }
})

// Reminder notifications from the PC (core/longevity/push.py) or Vercel (cloud/api/push.py). The message holds only a time.
// Every push must show something, or the iPhone takes the permission away.
self.addEventListener('push', (e) => {
  let d = {}
  try { d = e.data.json() } catch { /* empty or unreadable: show the plain name */ }
  const body = d.body || 'Có mốc nhắc'
  const tag = body + ' ' + new Date().toDateString()   // with the day, so tomorrow's rings again
  e.waitUntil(self.registration.showNotification(d.title || 'LUCID', { body, tag, icon: 'icon-192.png' }))
})
// A tap opens the schedule (Lịch trình), where the reminder can be marked done or snoozed.
const ON_TAP = './#/lich'
self.addEventListener('notificationclick', (e) => {
  e.notification.close()
  const url = new URL(ON_TAP, self.registration.scope).href
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
    const w = list[0]
    if (!w) return self.clients.openWindow(url)
    return (w.navigate ? w.navigate(url).catch(() => w) : Promise.resolve(w)).then((x) => (x || w).focus())
  }))
})

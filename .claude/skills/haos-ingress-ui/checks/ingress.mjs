// haos ingress UI checks — drive the built SPA through the fake Home
// Assistant ingress proxy and assert it never leaves the ingress prefix.
//
// Started by ../harness.py (which boots the stack and passes everything in
// INGRESS_* env vars); not meant to be run by hand. Writes
// $INGRESS_OUT/results.json, requests.json and screenshots/*.png.
//
// Every wait is a wait-for-condition with a timeout — no fixed sleeps, no
// retries. A check that times out fails with the condition it waited for.
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import zlib from 'node:zlib'
import puppeteer from 'puppeteer-core'

const env = name => {
  const v = process.env[name]
  if (v === undefined) throw new Error(`${name} not set — run via harness.py`)
  return v
}
const PROXY = env('INGRESS_PROXY')
const BACKEND = env('INGRESS_BACKEND')
const SUPERVISOR = env('INGRESS_SUPERVISOR')
const PREFIX = env('INGRESS_PREFIX')
const OUT = env('INGRESS_OUT')
const CHROME = env('INGRESS_CHROME')
const ROUTER_TS = env('INGRESS_ROUTER_TS')
const ONLY = new Set((process.env.INGRESS_ONLY || '').split(',').map(s => s.trim()).filter(Boolean))
const APP = `${PROXY}${PREFIX}/`
const SHOTS = path.join(OUT, 'screenshots')
const BACKEND_LOG = path.join(OUT, 'logs', 'backend.log')
// UI copy comes from the English catalogue so a reworded string doesn't
// break a check that only cares about which screen is up.
const EN = JSON.parse(fs.readFileSync(path.join(path.dirname(ROUTER_TS), 'i18n', 'locales', 'en.json'), 'utf8'))
const T = key => {
  if (!(key in EN)) throw new Error(`i18n key ${key} missing from en.json`)
  return EN[key]
}

const VIEWPORTS = {
  desktop: { width: 1280, height: 720 },
  mobile: { width: 390, height: 844, isMobile: true, hasTouch: true, deviceScaleFactor: 2 },
}
const STEP_TIMEOUT = 20_000
const MAX_CONSECUTIVE_ROUTE_FAILURES = 3

const results = []
const browserRequests = []
const consoleLog = []
const pageErrors = []

// ── helpers ────────────────────────────────────────────────────────────

const shotName = s => s.replace(/^\//, '').replace(/[^a-zA-Z0-9-]+/g, '_') || 'root'
const pathOf = page => new URL(page.url()).pathname
const underPrefix = p => p === PREFIX || p.startsWith(PREFIX + '/')

async function proxyCtl(q) {
  const r = await fetch(PROXY + q)
  if (!r.ok) throw new Error(`proxy control ${q} → ${r.status}`)
  return r.json()
}

// Seed through the backend directly, stamping the headers the Supervisor
// would. Seeding is test setup, not the thing under test.
async function asUser(user, method, p, { json, raw } = {}) {
  const headers = { 'X-Hass-Source': 'core.ingress', 'X-Remote-User-Name': user, 'X-Ingress-Path': PREFIX }
  let body
  if (json !== undefined) { headers['Content-Type'] = 'application/json'; body = JSON.stringify(json) }
  if (raw) { headers['Content-Type'] = raw.type; body = raw.data }
  const r = await fetch(BACKEND + p, { method, headers, body })
  const text = await r.text()
  let parsed
  try { parsed = JSON.parse(text) } catch { parsed = text }
  if (r.status >= 400) throw new Error(`seed ${user} ${method} ${p} → ${r.status} ${String(text).slice(0, 200)}`)
  return parsed
}

// 64×48 solid PNG.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAEAAAAAwCAIAAAAuKetIAAAAPklEQVR4nO3PMQ0AIBDAQMC/58cCYbgsrYJuuzNrlHU2T3K1AAdoAQ7QAhygBThAC3CAFuAALcABWoADtMAHfDkCHu8YcTgAAAAASUVORK5CYII=', 'base64')

async function waitFor(desc, fn, timeout = STEP_TIMEOUT, every = 100) {
  const deadline = Date.now() + timeout
  for (;;) {
    const v = await fn()
    if (v) return v
    if (Date.now() > deadline) throw new Error(`timed out after ${timeout} ms waiting for ${desc}`)
    await new Promise(r => setTimeout(r, every))
  }
}

// Label a wait so a timeout says *what* never happened.
async function step(desc, promise) {
  try { return await promise } catch (e) { throw new Error(`${desc}: ${e.message || e}`) }
}

const backendLog = () => (fs.existsSync(BACKEND_LOG) ? fs.readFileSync(BACKEND_LOG, 'utf8') : '')
const wsConnectedCount = () => (backendLog().match(/ws connected: user=/g) || []).length

let browser
let activePage = null

async function newPage(vp) {
  const ctx = await browser.createBrowserContext()
  const page = await ctx.newPage()
  await page.setViewport(VIEWPORTS[vp])
  page.setDefaultTimeout(STEP_TIMEOUT)
  page.on('request', r => browserRequests.push({
    vp, method: r.method(), url: r.url(), type: r.resourceType(), authorization: 'authorization' in r.headers(),
  }))
  // Idle ledger straight from raw CDP Network events, scoped to the
  // *current* document of each frame. Not ``page.waitForNetworkIdle``:
  // right after the haos setup, ``loadInstanceConfig()`` fires the App's
  // ``/api/me`` probe in the same tick as ``location.href = basePath``;
  // that fetch dies with the old document and Chrome intermittently
  // never reports it finished or failed — puppeteer's page-wide counter
  // (and a naive CDP ledger) then hold it forever and every later wait
  // on the page times out. A request from a replaced document can't
  // affect the page any more, so it's dropped from the ledger.
  const inflight = new Map()
  const loaders = new Map() // frameId → loaderId of its current document
  page.inflight = inflight
  page.lastActivity = Date.now()
  const cdp = await page.createCDPSession()
  cdp.on('Network.requestWillBeSent', e => {
    page.lastActivity = Date.now()
    const current = loaders.get(e.frameId)
    if (e.type !== 'Document' && current !== undefined && e.loaderId !== current) return
    inflight.set(e.requestId, { method: e.request.method, url: e.request.url, type: e.type, since: Date.now(), frameId: e.frameId, loaderId: e.loaderId })
  })
  const done = e => { inflight.delete(e.requestId); page.lastActivity = Date.now() }
  cdp.on('Network.loadingFinished', done)
  cdp.on('Network.loadingFailed', done)
  cdp.on('Page.frameNavigated', ({ frame }) => {
    loaders.set(frame.id, frame.loaderId)
    for (const [id, r] of inflight) {
      if (r.frameId === frame.id && r.loaderId !== frame.loaderId) inflight.delete(id)
    }
  })
  await cdp.send('Network.enable')
  await cdp.send('Page.enable')
  page.on('console', m => {
    if (['error', 'warn'].includes(m.type())) consoleLog.push(`[${vp}] ${m.type()}: ${m.text()}`.slice(0, 400))
  })
  page.on('pageerror', e => pageErrors.push({ vp, url: page.url(), error: String(e).slice(0, 400) }))
  activePage = page
  return { ctx, page }
}

// The SPA has painted *a* terminal screen: the app shell, the haos
// setup wizard, IngressAuthFailed or the error boundary — then the
// network has gone quiet (lazy route chunks + first API calls done).
async function settled(page) {
  await step(
    'the SPA to paint a screen (app shell, setup wizard or sign-in state)',
    page.waitForFunction(() => !!document.querySelector('#main, .sh-setup-title, .sh-login'), { timeout: STEP_TIMEOUT }),
  )
  await networkIdle(page)
}

// No request in flight for ``idleMs`` (lazy route chunks + first API
// calls done). The realtime WebSocket doesn't count.
async function networkIdle(page, idleMs = 300) {
  try {
    await waitFor('the network to go idle', () => page.inflight.size === 0 && Date.now() - page.lastActivity >= idleMs, STEP_TIMEOUT, 50)
  } catch (e) {
    const stuck = [...page.inflight.values()].map(r => `${r.method} ${r.url} [${r.type}, ${Date.now() - r.since} ms]`)
    throw new Error(`${e.message}; still in flight: ${stuck.join(', ')}`)

  }
}

// ``GET /api/x ×3`` — collapse repeats so the report stays readable.
function tally(lines) {
  const counts = new Map()
  for (const l of lines) counts.set(l, (counts.get(l) || 0) + 1)
  return [...counts].map(([l, n]) => (n > 1 ? `${l} ×${n}` : l))
}

async function clickButton(page, label) {
  await page.waitForFunction(t => [...document.querySelectorAll('button')].some(b => b.textContent.trim() === t), {}, label)
  await page.evaluate(t => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === t).click(), label)
}

async function screenState(page) {
  return page.evaluate((authFailed, crashed) => ({
    baseURI: document.baseURI,
    authFailed: document.body.innerText.includes(authFailed),
    crashed: document.body.innerText.includes(crashed),
    hasMain: !!document.querySelector('#main'),
  }), T('ingress_failed.title'), T('error_boundary.title'))
}

async function check(name, fn, { browser = true } = {}) {
  if (ONLY.size && !ONLY.has(name) && !name.startsWith('setup') && !name.startsWith('request-audit')) return
  const errorsBefore = pageErrors.length
  const violationsBefore = (await proxyCtl('/_proxy/log')).filter(e => e.violation).length
  // Name the most likely cause first: a request that escaped the prefix
  // during this check is why a screen never painted.
  const escaped = async () => {
    if (!browser) return []
    const v = (await proxyCtl('/_proxy/log')).filter(e => e.violation).slice(violationsBefore)
    return v.length ? [`${v.length} request(s) escaped the ingress prefix during this check: ${tally(v.map(e => `${e.method} ${e.path}`)).slice(0, 5).join(', ')}`] : []
  }
  let r
  try {
    const d = (await fn()) || {}
    const newErrors = pageErrors.slice(errorsBefore)
    const problems = [...(await escaped()), ...(d.problems || [])]
    if (newErrors.length) problems.push(...newErrors.map(e => `uncaught page error on ${e.url}: ${e.error}`))
    r = { name, ok: problems.length === 0, detail: { ...d, problems } }
  } catch (e) {
    r = { name, ok: false, detail: { problems: [...(await escaped()), String(e.message || e)], pageErrors: pageErrors.slice(errorsBefore) } }
  }
  if (!r.ok && activePage && !activePage.isClosed()) {
    try { await activePage.screenshot({ path: path.join(SHOTS, `FAIL-${name}.png`) }) } catch { /* page gone */ }
  }
  results.push(r)
  console.log(`${r.ok ? 'PASS' : 'FAIL'} ${name}${r.ok ? '' : '\n  ' + r.detail.problems.join('\n  ')}`)
}

// Routes straight from the SPA's route table, so a new page is walked
// the day it lands. ``:id`` params are filled from seeded content; a
// route whose param we can't fill is skipped (and listed in the report).
function routeTable(ids) {
  const src = fs.readFileSync(ROUTER_TS, 'utf8')
  const keys = [...src.matchAll(/^\s*'(\/[^']*)'\s*:/gm)].map(m => m[1])
  const fill = { '/spaces/:id': ids.spaceId, '/dms/:id': ids.dmId, '/post/:id': ids.postId }
  const walk = []
  const skipped = []
  for (const k of keys) {
    // Optional / rest tails (``/:section?``, ``/:sub*``) walk as the bare
    // path: ``/gallery/:sub*`` is ``/gallery``.
    let r = k.replace(/(\/:[^/]+[?*])+$/, '') || '/'
    for (const [stem, val] of Object.entries(fill)) {
      if (r.startsWith(stem)) r = r.replace(':id', val)
    }
    if (r.includes(':')) skipped.push(k)
    else walk.push(r)
  }
  walk.push('/search?q=hello')
  // A notification's deep links: a post with its comment picked out, a
  // space post in the space's Feed.
  walk.push(`/post/${ids.postId}?comment=${ids.commentId}`)
  walk.push(`/spaces/${ids.spaceId}?post=${ids.spacePostId}`)
  // Every album and photo has its own address (household + a space's
  // Gallery section): a shared link or a refresh opens it under the prefix.
  walk.push(`/gallery/albums/${ids.albumId}`)
  if (ids.galleryItemId) walk.push(`/gallery/albums/${ids.albumId}/${ids.galleryItemId}`)
  if (ids.spaceAlbumId) walk.push(`/spaces/${ids.spaceId}/gallery/albums/${ids.spaceAlbumId}`)
  // The household gallery's trash (a space has none).
  walk.push('/gallery/trash')
  return { walk, skipped }
}

// ── run ────────────────────────────────────────────────────────────────

fs.mkdirSync(SHOTS, { recursive: true })
await proxyCtl('/_proxy/user?name=alice')
await proxyCtl('/_proxy/reset')
browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: true,
  protocolTimeout: 120_000,
  args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--hide-scrollbars', '--lang=en-US'],
  env: { ...process.env, LANG: 'en_US.UTF-8', LANGUAGE: 'en_US' },
})

const { ctx: mainCtx, page } = await newPage('desktop')
const ids = {}

// 1. Fresh instance → the haos setup wizard through ingress. No token
//    anywhere: the complete endpoint returns {username}, the SPA stores
//    nothing, and lands in the app shell under the prefix.
await check('setup-haos-flow', async () => {
  const problems = []
  await page.goto(APP, { waitUntil: 'load' })
  await step('setup wizard paints', settled(page))
  await page.screenshot({ path: path.join(SHOTS, 'setup-1-welcome.png') })
  await step(`welcome CTA "${T('setup.haos.continue')}"`, clickButton(page, T('setup.haos.continue')))
  const input = await step('household-name field', page.waitForSelector('input[name=household_name]'))
  await input.type('Ingress House')
  await page.screenshot({ path: path.join(SHOTS, 'setup-2-name.png') })
  const [resp] = await Promise.all([
    page.waitForResponse(r => r.url().endsWith('/api/setup/haos/complete') && r.request().method() === 'POST'),
    page.click('form.sh-setup-form button[type=submit]'),
  ])
  const body = await resp.json().catch(() => null)
  if (!underPrefix(new URL(resp.url()).pathname)) problems.push(`setup POST went to ${resp.url()} (outside the prefix)`)
  if (resp.status() !== 200) problems.push(`setup POST → ${resp.status()}`)
  if (body && 'token' in body) problems.push('POST /api/setup/haos/complete returned a token — haos must not')
  // ``window.location.href = basePath`` reloads into the app; a brand-new
  // member gets the onboarding tour first — skip it (its "done" call
  // goes through the api client, so it is under test too).
  await step('the onboarding tour after setup', clickButton(page, T('onboarding.skip')))
  await step('app shell after the tour', page.waitForSelector('#main'))
  await settled(page)
  const stored = await page.evaluate(() => localStorage.getItem('sh_token'))
  if (stored !== null) problems.push(`localStorage sh_token = ${stored} — haos SPA must never hold a token`)
  if (!underPrefix(pathOf(page))) problems.push(`landed on ${pathOf(page)}, outside the prefix`)
  await page.screenshot({ path: path.join(SHOTS, 'setup-3-app.png') })
  return { problems, setupResponse: body, landedOn: pathOf(page) }
})

// Seed content now that alice (the HA owner) is the admin; provision
// bob + carol from the Home Assistant user list.
await check('setup-seed-content', async () => {
  await asUser('alice', 'POST', '/api/me/onboarding-complete')
  for (const u of ['bob', 'carol']) {
    await asUser('alice', 'POST', `/api/admin/ha-users/${u}/provision`, { json: {} })
    await asUser(u, 'POST', '/api/me/onboarding-complete')
  }
  const hello = await asUser('alice', 'POST', '/api/feed/posts', { json: { type: 'text', content: 'Hello through the ingress proxy' } })
  ids.postId = hello.id
  const reply = await asUser('bob', 'POST', `/api/feed/posts/${ids.postId}/comments`, { json: { content: 'A comment via ingress' } })
  ids.commentId = reply.id
  const boundary = '----ingress'
  const mp = Buffer.concat([
    Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\nContent-Type: image/png\r\n\r\n`),
    PNG, Buffer.from(`\r\n--${boundary}--\r\n`),
  ])
  const up = await asUser('alice', 'POST', '/api/media/upload', { raw: { type: `multipart/form-data; boundary=${boundary}`, data: mp } })
  await asUser('alice', 'POST', '/api/feed/posts', { json: { type: 'image', content: 'Image via ingress', image_urls: [up.url] } })
  const dm = await asUser('alice', 'POST', '/api/conversations/dm', { json: { username: 'bob' } })
  ids.dmId = dm.id || dm.conversation_id
  await asUser('bob', 'POST', `/api/conversations/${ids.dmId}/messages`, { json: { content: 'Hi from Bob' } })
  const sp = await asUser('alice', 'POST', '/api/spaces', { json: { name: 'Ingress Space', emoji: '🚪' } })
  ids.spaceId = sp.id || sp.space_id
  const spacePost = await asUser('alice', 'POST', `/api/spaces/${ids.spaceId}/posts`, { json: { type: 'text', content: 'Space post via ingress' } })
  ids.spacePostId = spacePost.id
  const album = await asUser('alice', 'POST', '/api/gallery/albums', { json: { name: 'Ingress album' } })
  ids.albumId = album.id || album.album_id
  // A photo in it (its own address: /gallery/albums/<album>/<photo>), and
  // a space album for the space Gallery's mirror of those addresses.
  const galleryItem = await asUser('alice', 'POST', `/api/gallery/albums/${ids.albumId}/items`, { raw: { type: `multipart/form-data; boundary=${boundary}`, data: mp } })
  ids.galleryItemId = galleryItem.id
  // A new space starts with feed, chat and calendar only.
  await asUser('alice', 'PATCH', `/api/spaces/${ids.spaceId}`, { json: { features: { gallery: true } } })
  const spaceAlbum = await asUser('alice', 'POST', `/api/spaces/${ids.spaceId}/gallery/albums`, { json: { name: 'Space ingress album' } })
  ids.spaceAlbumId = spaceAlbum.id || spaceAlbum.album_id
  const missing = Object.entries(ids).filter(([, v]) => !v).map(([k]) => `seed returned no ${k}`)
  return { problems: missing, ids }
}, { browser: false })

// 2. Every route in the SPA's route table, loaded cold under the prefix,
//    on desktop and mobile: base href, location, auth and render intact.
for (const vp of ['desktop', 'mobile']) {
  await check(`walk-routes-${vp}`, async () => {
    const { ctx, page: p } = vp === 'desktop' ? { ctx: null, page } : await newPage('mobile')
    const { walk, skipped } = routeTable(ids)
    const problems = []
    let consecutive = 0
    for (const r of walk) {
      // One broken route must not hide the next: record and move on —
      // but when the app can't render anything, every route would wait
      // out its timeout; stop after a few in a row.
      if (consecutive >= MAX_CONSECUTIVE_ROUTE_FAILURES) {
        problems.push(`walk aborted after ${consecutive} routes in a row failed to render — fix the first failure above`)
        break
      }
      try {
        await p.goto(PROXY + PREFIX + r, { waitUntil: 'load' })
        await step(`${r} renders`, settled(p))
      } catch (e) {
        problems.push(String(e.message || e))
        await p.screenshot({ path: path.join(SHOTS, `FAIL-walk-${vp}-${shotName(r)}.png`) })
        consecutive += 1
        continue
      }
      consecutive = 0
      const s = await screenState(p)
      if (!underPrefix(new URL(s.baseURI).pathname)) problems.push(`${r}: document.baseURI is ${s.baseURI}`)
      if (!underPrefix(pathOf(p))) problems.push(`${r}: location left the prefix → ${pathOf(p)}`)
      if (s.authFailed) problems.push(`${r}: IngressAuthFailed shown (ingress auth lost)`)
      if (s.crashed) problems.push(`${r}: error boundary ("${T('error_boundary.title')}")`)
      if (!s.hasMain) problems.push(`${r}: app shell (#main) missing`)
      await p.screenshot({ path: path.join(SHOTS, `walk-${vp}-${shotName(r)}.png`) })
    }
    if (ctx) await ctx.close()
    activePage = page
    return { problems, walked: walk.length, skipped }
  })
}

// 3. The realtime WebSocket opens under the prefix (through the proxy's
//    WS upgrade) and a post by someone else shows up live.
await check('ws-under-prefix-and-live', async () => {
  const problems = []
  const before = wsConnectedCount()
  await page.goto(APP + 'feed', { waitUntil: 'load' })
  await settled(page)
  // The backend logs ``ws connected`` once the socket is registered —
  // only then can a broadcast reach this page.
  await waitFor('the SPA WebSocket to register with the backend', () => wsConnectedCount() > before)
  const text = `INGRESS-LIVE-${Date.now().toString(36)}`
  await asUser('bob', 'POST', '/api/feed/posts', { json: { type: 'text', content: text } })
  try {
    await page.waitForFunction(t => document.body.innerText.includes(t), {}, text)
  } catch {
    problems.push(`bob's post "${text}" never appeared live on alice's feed`)
  }
  const log = await proxyCtl('/_proxy/log')
  const ws = log.filter(e => e.ws)
  if (!ws.length) problems.push('no WebSocket upgrade reached the ingress proxy')
  for (const e of ws) {
    if (!e.path.startsWith(PREFIX + '/api/ws')) problems.push(`WebSocket opened at ${e.path}, not ${PREFIX}/api/ws`)
    if (e.status !== 101) problems.push(`WebSocket ${e.path} → ${e.status}`)
  }
  return { problems, wsPaths: [...new Set(ws.map(e => e.path.split('?')[0]))] }
})

// 3b. Cold load of a *nested* route (``<prefix>/dms/<id>``): the socket
//     still opens at ``<prefix>/api/ws`` and a DM arrives live. The SPA
//     must hand ``new WebSocket`` an absolute URL — Firefox resolves a
//     relative one against the page URL (``<prefix>/dms/api/ws``),
//     ignoring ``<base href>``. Chrome honours the base, so the raw
//     constructor argument is recorded and asserted directly: a
//     relative URL fails here even though Chrome would have connected.
await check('ws-nested-route-cold-load', async () => {
  const problems = []
  const { ctx, page: p } = await newPage('desktop')
  try {
    await p.evaluateOnNewDocument(() => {
      const Native = window.WebSocket
      window.__shWsArgs = []
      window.WebSocket = class extends Native {
        constructor(url, protocols) {
          window.__shWsArgs.push(String(url))
          super(url, protocols)
        }
      }
    })
    const logBefore = (await proxyCtl('/_proxy/log')).length
    const before = wsConnectedCount()
    await p.goto(APP + `dms/${ids.dmId}`, { waitUntil: 'load' })
    await settled(p)
    await waitFor('the SPA WebSocket to register with the backend', () => wsConnectedCount() > before)
    const args = await p.evaluate(() => window.__shWsArgs)
    if (!args.length) problems.push('the SPA never constructed a WebSocket')
    for (const a of args) {
      if (!/^wss?:\/\//.test(a)) problems.push(`new WebSocket(${JSON.stringify(a.split('?')[0])}) got a relative URL — Firefox resolves it against the page, not <base href>`)
      else if (!new URL(a).pathname.startsWith(PREFIX + '/api/')) problems.push(`new WebSocket(${a.split('?')[0]}) is outside ${PREFIX}/api/`)
    }
    const text = `INGRESS-NESTED-${Date.now().toString(36)}`
    await asUser('bob', 'POST', `/api/conversations/${ids.dmId}/messages`, { json: { content: text } })
    try {
      await p.waitForFunction(t => document.body.innerText.includes(t), {}, text)
    } catch {
      problems.push(`bob's DM "${text}" never appeared live on alice's cold-loaded thread`)
    }
    const ws = (await proxyCtl('/_proxy/log')).slice(logBefore).filter(e => e.ws)
    if (!ws.length) problems.push('no WebSocket upgrade reached the ingress proxy')
    for (const e of ws) {
      if (!e.path.startsWith(PREFIX + '/api/ws')) problems.push(`WebSocket opened at ${e.path}, not ${PREFIX}/api/ws`)
    }
    await p.screenshot({ path: path.join(SHOTS, problems.length ? 'FAIL-ws-nested-route-cold-load.png' : 'ws-nested-route-cold-load.png') })
    return { problems, wsArgs: args.map(a => a.split('?')[0]) }
  } finally {
    await ctx.close()
    activePage = page
  }
})

// 4. In-app navigation, reload, back and forward keep the prefix.
await check('router-keeps-prefix', async () => {
  await page.goto(APP, { waitUntil: 'load' })
  await settled(page)
  const seen = []
  const go = async suffix => {
    const clicked = await page.evaluate(s => {
      const a = [...document.querySelectorAll('a[href]')].find(el => new URL(el.href).pathname.endsWith(s) && el.offsetParent !== null)
      a?.click()
      return !!a
    }, suffix)
    if (!clicked) throw new Error(`no visible nav link ending in ${suffix}`)
    await step(`navigation to ${PREFIX + suffix}`, page.waitForFunction(want => location.pathname === want, {}, PREFIX + suffix))
    await settled(page)
    seen.push(pathOf(page))
  }
  const history = async (fn, want) => {
    await fn()
    await step(`history step to ${PREFIX + want} (at ${pathOf(page)})`, page.waitForFunction(w => location.pathname === w, {}, PREFIX + want))
    await settled(page)
    seen.push(pathOf(page))
  }
  await go('/spaces')
  await go('/calendar')
  await history(() => page.reload({ waitUntil: 'load' }), '/calendar')
  await history(() => page.goBack(), '/spaces')
  await history(() => page.goBack(), '/')
  await history(() => page.goForward(), '/spaces')
  // Momentum's tabs are links too (/momentum, /momentum/yours): following
  // one keeps the prefix, and Back returns to the other tab.
  await go('/momentum')
  await go('/momentum/yours')
  await history(() => page.goBack(), '/momentum')
  // Discover is always a tab (Momentum discovery). It lists the household's
  // friends, or — with nobody to follow yet — points at Connections; that
  // link keeps the prefix too.
  await go('/momentum/discover')
  await step('Discover shows Friends or the way to Connections', page.waitForFunction(() =>
    !!document.querySelector('.sh-momentum-discover #sh-discover-friends-heading')))
  const toConnections = await page.evaluate(() => {
    const a = [...document.querySelectorAll('.sh-momentum-discover a[href]')]
      .find(el => new URL(el.href).pathname.endsWith('/connections'))
    a?.click()
    return !!a
  })
  if (toConnections) {
    await step(`navigation to ${PREFIX}/connections`,
      page.waitForFunction(want => location.pathname === want, {}, PREFIX + '/connections'))
    await settled(page)
    seen.push(pathOf(page))
  }
  // Highlights tabs are links (/highlights, /highlights/archive): the tab
  // URL keeps the prefix through a reload and Back.
  await go('/highlights')
  await go('/highlights/archive')
  await history(() => page.reload({ waitUntil: 'load' }), '/highlights/archive')
  await history(() => page.goBack(), '/highlights')
  // The old public-Momentum pages redirect inside the prefix: Discover is
  // a Momentum tab now, Public sharing a section of Settings › Privacy
  // (the composer, Yours and pairing link to /settings#public-sharing).
  await page.goto(APP + 'momentum/public/discover', { waitUntil: 'load' })
  await step(`redirect to ${PREFIX}/momentum/discover`,
    page.waitForFunction(w => location.pathname === w, {}, PREFIX + '/momentum/discover'))
  await settled(page)
  seen.push(pathOf(page))
  await page.goto(APP + 'momentum/public/sharing', { waitUntil: 'load' })
  await step(`redirect to ${PREFIX}/settings#public-sharing`,
    page.waitForFunction(w => location.pathname === w && location.hash === '#public-sharing', {}, PREFIX + '/settings'))
  await step('the Public sharing section in Settings › Privacy',
    page.waitForFunction(() => !!document.getElementById('public-sharing')))
  await settled(page)
  seen.push(pathOf(page) + '#public-sharing')
  return { problems: [], seen }
})

// 4a. A space's "connect to this GFS" notice links to
//     <prefix>/connections?connect_gfs=<address>: the GFS flow opens aimed
//     at that GFS, the parameter is dropped with a replace that keeps the
//     prefix, and the GFS's own page is the only off-prefix link (a new
//     tab, never a navigation of the ingress iframe).
await check('gfs-connect-link', async () => {
  const problems = []
  const gfs = 'https://gfs.example.org'
  await page.goto(APP + 'connections?connect_gfs=' + encodeURIComponent(gfs + '/'), { waitUntil: 'load' })
  await step(`the parameter dropped at ${PREFIX}/connections`,
    page.waitForFunction(w => location.pathname === w && location.search === '', {}, PREFIX + '/connections'))
  await step('the GFS flow aimed at that GFS',
    page.waitForFunction(() => !!document.querySelector('[data-testid="gfs-target-start"]')))
  await settled(page)
  const open = await page.evaluate(() => {
    const a = document.querySelector('[data-testid="gfs-target-open"]')
    return a && { href: a.getAttribute('href'), target: a.getAttribute('target'), rel: a.getAttribute('rel') }
  })
  if (!open) problems.push('no link to the GFS page in the aimed-at flow')
  else {
    if (open.href !== gfs) problems.push(`GFS page link is ${open.href}, not ${gfs}`)
    if (open.target !== '_blank') problems.push('the GFS page link would navigate the ingress iframe (no target=_blank)')
    if (!String(open.rel).includes('noopener')) problems.push('the GFS page link lacks rel=noopener')
  }
  await page.screenshot({ path: path.join(SHOTS, problems.length ? 'FAIL-gfs-connect-link.png' : 'gfs-connect-link.png') })
  await page.keyboard.press('Escape')
  return { problems }
})

// 4b. The bell is the one way to Notifications: on a phone the top-bar
//     bell is a link to <prefix>/notifications (no bottom-bar tab); on
//     desktop the panel's "See all notifications" link goes there.
await check('notifications-bell', async () => {
  const problems = []
  const want = PREFIX + '/notifications'
  const { ctx, page: m } = await newPage('mobile')
  try {
    await m.goto(APP, { waitUntil: 'load' })
    await settled(m)
    const tab = await m.evaluate(() => !!document.querySelector('.sh-mobile-nav a[href$="/notifications"]'))
    if (tab) problems.push('mobile: the bottom bar still has a Notifications tab')
    const href = await m.evaluate(() => document.querySelector('.sh-topbar a.sh-notif-btn')?.getAttribute('href') ?? null)
    if (href !== want) problems.push(`mobile: top-bar bell href is ${href}, want ${want}`)
    await m.evaluate(() => document.querySelector('.sh-topbar a.sh-notif-btn')?.click())
    await step(`mobile bell → ${want}`, m.waitForFunction(w => location.pathname === w, {}, want))
    await settled(m)
    const current = await m.evaluate(() => document.querySelector('.sh-topbar a.sh-notif-btn')?.getAttribute('aria-current'))
    if (current !== 'page') problems.push(`mobile: bell on the page has aria-current=${current}, want page`)
    await m.screenshot({ path: path.join(SHOTS, 'notifications-bell-mobile.png') })
  } finally {
    await ctx.close()
    activePage = page
  }
  await page.goto(APP, { waitUntil: 'load' })
  await settled(page)
  await page.evaluate(() => document.querySelector('.sh-topbar button.sh-notif-btn')?.click())
  await step('the desktop bell panel', page.waitForSelector('.sh-notif-panel[role="dialog"] a.sh-notif-see-all'))
  const seeAll = await page.evaluate(() => document.querySelector('a.sh-notif-see-all').getAttribute('href'))
  if (seeAll !== want) problems.push(`desktop: "See all" href is ${seeAll}, want ${want}`)
  await page.screenshot({ path: path.join(SHOTS, 'notifications-bell-desktop.png') })
  await page.evaluate(() => document.querySelector('a.sh-notif-see-all').click())
  await step(`"See all" → ${want}`, page.waitForFunction(w => location.pathname === w, {}, want))
  await settled(page)
  return { problems }
})

// 5. Media: feed images load through the prefix; a gallery upload (raw
//    XHR, not the api client) posts under the prefix and renders.
await check('media-load-and-upload', async () => {
  const problems = []
  await page.goto(APP + 'feed', { waitUntil: 'load' })
  await settled(page)
  await step('a feed image to load', page.waitForFunction(() => [...document.querySelectorAll('#main img')].some(i => /media/.test(i.src) && i.complete && i.naturalWidth > 0)))
  const imgs = await page.$$eval('#main img', is => is.filter(i => /media/.test(i.src)).map(i => ({ src: i.src, loaded: i.complete && i.naturalWidth > 0 })))
  for (const i of imgs) {
    if (!underPrefix(new URL(i.src).pathname)) problems.push(`feed image outside the prefix: ${i.src}`)
    if (!i.loaded) problems.push(`feed image did not load: ${i.src}`)
  }
  await page.goto(APP + 'gallery', { waitUntil: 'load' })
  await settled(page)
  await step('the seeded album card', page.waitForFunction(() => [...document.querySelectorAll('a[href], button')].some(e => e.textContent.includes('Ingress album'))))
  await page.evaluate(() => [...document.querySelectorAll('a[href], button')].find(e => e.textContent.includes('Ingress album')).click())
  const fileInput = await step('the album upload input', page.waitForSelector('input[type=file]'))
  const file = path.join(OUT, 'upload.png')
  fs.writeFileSync(file, PNG)
  const [resp] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && /api\/gallery\/albums\/[^/]+\/items$/.test(new URL(r.url()).pathname)),
    fileInput.uploadFile(file),
  ])
  if (!underPrefix(new URL(resp.url()).pathname)) problems.push(`gallery upload POSTed outside the prefix: ${resp.url()}`)
  if (resp.status() >= 300) problems.push(`gallery upload → ${resp.status()}`)
  await settled(page)
  await page.screenshot({ path: path.join(SHOTS, 'media-gallery-after-upload.png') })
  // Upload sheet from the album list, no album chosen: the default album
  // (api client, POST …/default-album) and the upload both stay under the
  // prefix.
  await page.goto(APP + 'gallery', { waitUntil: 'load' })
  await settled(page)
  const listInput = await step('the gallery list upload input', page.waitForSelector('[data-testid=gallery-upload-input]'))
  const [defResp, listResp] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && /api\/gallery\/default-album$/.test(new URL(r.url()).pathname)),
    page.waitForResponse(r => r.request().method() === 'POST' && /api\/gallery\/albums\/[^/]+\/items$/.test(new URL(r.url()).pathname)),
    listInput.uploadFile(file),
  ])
  for (const r of [defResp, listResp]) {
    if (!underPrefix(new URL(r.url()).pathname)) problems.push(`upload sheet request outside the prefix: ${r.url()}`)
    if (r.status() >= 300) problems.push(`upload sheet ${new URL(r.url()).pathname} → ${r.status()}`)
  }
  // "N added" only once the queue settled with nothing failed. The same
  // file again is an exact duplicate (#1273) — "0 added", which is fine:
  // the requests above are what this check is about.
  await step('the upload sheet to say it is done', page.waitForFunction(() => /\b\d+ added\b/.test(document.querySelector('#sh-upload-sheet-title')?.textContent ?? '')))
  await page.screenshot({ path: path.join(SHOTS, 'media-gallery-upload-sheet.png') })
  return {
    problems, feedImages: imgs,
    upload: { url: resp.url(), status: resp.status() },
    sheet: { defaultAlbum: defResp.status(), upload: listResp.status() },
  }
})

// 5a. The HA Android app before 2026.11.1 drops a multi-file pick
//     (home-assistant/android#7548): with ``multiple`` on the input the
//     photos never reach the page — "pick photos → nothing happens"
//     (#467, again after #1275). Posing as that app, the real "+ Upload"
//     tap opens a single-file chooser and the photo goes up; as the fixed
//     app, the chooser takes many. No file input anywhere is multi-pick.
await check('ha-android-app-picker', async () => {
  const problems = []
  const base = 'Mozilla/5.0 (Linux; Android 16; SM-S931B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36'
  const result = {}
  for (const [version, wantMultiple] of [['2026.10.1-full', false], ['2026.11.1-full', true]]) {
    const { ctx, page: m } = await newPage('mobile')
    try {
      await m.setUserAgent(`${base} Home Assistant/${version} (Android 16; SM-S931B)`)
      await m.goto(APP + 'gallery', { waitUntil: 'load' })
      await settled(m)
      await step('the gallery "+ Upload" button', m.waitForFunction(() => [...document.querySelectorAll('button')].some(b => b.textContent.trim() === '+ Upload')))
      const [chooser] = await Promise.all([
        m.waitForFileChooser(),
        m.evaluate(() => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '+ Upload').click()),
      ])
      if (chooser.isMultiple() !== wantMultiple) problems.push(`HA app ${version}: gallery chooser multiple=${chooser.isMultiple()}, want ${wantMultiple}`)
      const file = path.join(OUT, `upload-ha-${version}.png`)
      fs.writeFileSync(file, PNG)
      const [resp] = await Promise.all([
        m.waitForResponse(r => r.request().method() === 'POST' && /api\/gallery\/albums\/[^/]+\/items$/.test(new URL(r.url()).pathname)),
        chooser.accept([file]),
      ])
      if (resp.status() >= 300) problems.push(`HA app ${version}: gallery upload → ${resp.status()}`)
      await step('the upload sheet to open', m.waitForSelector('#sh-upload-sheet-title'))
      if (!wantMultiple) {
        await m.screenshot({ path: path.join(SHOTS, 'ha-android-app-gallery-upload.png') })
        // The Highlights composer's pickers (the drop zone and the "+"
        // tile) are single-pick too. (Bazaar's sits in a closed dialog;
        // the vitest guard in utils/filePicker.test.ts covers the source.)
        await m.goto(APP + 'highlights/new', { waitUntil: 'load' })
        await settled(m)
        await step('a Highlights composer file input', m.waitForSelector('input[type=file]'))
        const multi = await m.$$eval('input[type=file]', is => is.filter(i => i.multiple).length)
        if (multi > 0) problems.push(`HA app ${version}: /highlights/new has ${multi} multi-pick file input(s)`)
      }
      result[version] = { chooserMultiple: chooser.isMultiple(), upload: resp.status() }
    } finally {
      await ctx.close()
      activePage = page
    }
  }
  return { problems, ...result }
})

// 5c. A calendar cover: a phone picker's upload (no type, no name) is a
//     picture and is converted to WebP, and the event's feed card shows
//     the whole portrait picture in its own shape — never cut to a strip.
function portraitPng(w, h) {
  const chunk = (type, data) => {
    const len = Buffer.alloc(4); len.writeUInt32BE(data.length)
    const body = Buffer.concat([Buffer.from(type), data])
    const crc = Buffer.alloc(4); crc.writeUInt32BE(zlib.crc32(body))
    return Buffer.concat([len, body, crc])
  }
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4); ihdr[8] = 8; ihdr[9] = 2
  // A top half and a bottom half in different colours: a crop shows.
  const rows = []
  for (let y = 0; y < h; y++) {
    const row = Buffer.alloc(1 + w * 3)
    for (let x = 0; x < w; x++) row.set(y < h / 2 ? [200, 90, 40] : [40, 90, 200], 1 + x * 3)
    rows.push(row)
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr), chunk('IDAT', zlib.deflateSync(Buffer.concat(rows))), chunk('IEND', Buffer.alloc(0)),
  ])
}

await check('event-cover-whole-picture', async () => {
  const problems = []
  const boundary = '----ingress-cover'
  const mp = Buffer.concat([
    Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="1000012345"\r\nContent-Type: application/octet-stream\r\n\r\n`),
    portraitPng(300, 600), Buffer.from(`\r\n--${boundary}--\r\n`),
  ])
  const up = await asUser('alice', 'POST', '/api/media/upload', { raw: { type: `multipart/form-data; boundary=${boundary}`, data: mp } })
  if (!String(up.filename).endsWith('.webp')) problems.push(`a picture sent without type or name was stored as ${up.filename}, want a converted .webp`)
  const start = new Date(Date.now() + 2 * 86400_000)
  start.setUTCHours(18, 0, 0, 0)
  const ev = await asUser('alice', 'POST', `/api/spaces/${ids.spaceId}/calendar/events`, { json: {
    summary: 'Cover event', start: start.toISOString(), end: new Date(start.getTime() + 3600_000).toISOString(),
    cover_url: up.url, announce_in_feed: true,
  } })
  const result = { upload: up.filename, event: ev.id ?? ev.event?.id ?? null }
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    try {
      await p.goto(APP + `spaces/${ids.spaceId}`, { waitUntil: 'load' })
      await settled(p)
      await step('the event card cover to load', p.waitForFunction(() => {
        const i = document.querySelector('.sh-event-card-cover')
        return i && i.complete && i.naturalWidth > 0
      }))
      const m = await p.$eval('.sh-event-card-cover', i => {
        const r = i.getBoundingClientRect()
        const fit = getComputedStyle(i).objectFit
        // The painted picture's box inside the element (``contain``).
        const scale = fit === 'cover'
          ? Math.max(r.width / i.naturalWidth, r.height / i.naturalHeight)
          : Math.min(r.width / i.naturalWidth, r.height / i.naturalHeight)
        return { w: r.width, h: r.height, nw: i.naturalWidth, nh: i.naturalHeight, fit,
          paintedW: i.naturalWidth * scale, paintedH: i.naturalHeight * scale,
          docW: document.documentElement.scrollWidth, vw: innerWidth }
      })
      // Whole picture: nothing painted outside the element's box.
      if (m.paintedW > m.w + 1 || m.paintedH > m.h + 1) problems.push(`${vp}: the cover is cropped (${JSON.stringify(m)})`)
      if (m.nh <= m.nw) problems.push(`${vp}: the stored cover isn't portrait any more (${m.nw}×${m.nh})`)
      if (m.docW > m.vw + 1) problems.push(`${vp}: the page scrolls sideways (${m.docW} > ${m.vw})`)
      await (await p.$('.sh-event-card')).screenshot({ path: path.join(SHOTS, `event-cover-${vp}.png`) })
      result[vp] = m
      // A new event's form: with no picture the cover picker is one
      // small button, not a big empty tile.
      await p.goto(APP + `spaces/${ids.spaceId}/calendar`, { waitUntil: 'load' })
      await settled(p)
      await step('the "+ New event" button', p.waitForFunction(() => [...document.querySelectorAll('button')].some(b => /^\+\s*New event$/.test(b.textContent.trim()))))
      await p.evaluate(() => [...document.querySelectorAll('button')].find(b => /^\+\s*New event$/.test(b.textContent.trim())).click())
      const pill = await step('the cover picker button', p.waitForSelector('.sh-event-cover-picker-empty'))
      // Measured in layout px (offsetHeight), not the box the dialog's
      // open animation may still be scaling.
      const box = { width: await pill.evaluate(e => e.offsetWidth), height: await pill.evaluate(e => e.offsetHeight) }
      if (box.height > 52 || box.height < 36) problems.push(`${vp}: the empty cover picker is ${box.height} px tall, want 36–52`)
      await pill.evaluate(e => e.scrollIntoView({ block: 'center' }))
      // Let the dialog's open animation finish before the picture.
      await p.waitForFunction(() => document.getAnimations().every(a => a.playState !== 'running'))
      await p.screenshot({ path: path.join(SHOTS, `event-dialog-cover-picker-${vp}.png`) })
      result[`${vp}Picker`] = { w: Math.round(box.width), h: Math.round(box.height) }
    } finally {
      await ctx.close()
      activePage = page
    }
  }
  return { problems, ...result }
})

// 5d. Deleting a calendar event takes its feed card with it — in the
//     open feed at once (no reload), and after a reload too.
await check('event-delete-removes-card', async () => {
  const problems = []
  const start = new Date(Date.now() + 3 * 86400_000)
  start.setUTCHours(17, 0, 0, 0)
  const ev = await asUser('alice', 'POST', `/api/spaces/${ids.spaceId}/calendar/events`, { json: {
    summary: 'Event to cancel', start: start.toISOString(), end: new Date(start.getTime() + 3600_000).toISOString(),
    announce_in_feed: true,
  } })
  const eventId = ev.id ?? ev.event?.id
  const result = { eventId }
  const cardSel = `.sh-event-card[data-event-id="${eventId}"]`
  const pages = []
  try {
    // Both viewports have the feed open with the card on screen…
    for (const vp of ['desktop', 'mobile']) {
      const np = await newPage(vp)
      pages.push([vp, np])
      await np.page.goto(APP + `spaces/${ids.spaceId}`, { waitUntil: 'load' })
      await settled(np.page)
      await step(`${vp}: the event card in the feed`, np.page.waitForSelector(cardSel))
    }
    // …then the event is deleted: the card leaves both, live.
    await asUser('alice', 'DELETE', `/api/spaces/${ids.spaceId}/calendar/events/${eventId}`)
    for (const [vp, { page: p }] of pages) {
      const gone = await p.waitForFunction(sel => !document.querySelector(sel), { timeout: 8000 }, cardSel).then(() => true, () => false)
      if (!gone) problems.push(`${vp}: the deleted event's card stays in the open feed (no reload)`)
      result[`${vp}LiveRemoved`] = gone
      await p.reload({ waitUntil: 'load' })
      await settled(p)
      if (await p.$(cardSel)) problems.push(`${vp}: the deleted event's card is still in the feed after a reload`)
      await p.screenshot({ path: path.join(SHOTS, `event-delete-feed-${vp}.png`) })
    }
  } finally {
    for (const [, { ctx }] of pages) await ctx.close()
    activePage = page
  }
  return { problems, ...result }
})

// 5a'. "Add to my calendar" saves the event's .ics through the api client
//     (ingress headers here, the bearer in standalone / ha) — under the
//     prefix, 200, never a bare link navigation (that got 401 outside
//     haos and would skip the prefix with an absolute path).
await check('event-ics-download', async () => {
  const problems = []
  const start = new Date(Date.now() + 4 * 86400_000)
  start.setUTCHours(18, 0, 0, 0)
  const ev = await asUser('alice', 'POST', `/api/spaces/${ids.spaceId}/calendar/events`, { json: {
    summary: 'Ingress picnic', start: start.toISOString(), end: new Date(start.getTime() + 3600_000).toISOString(),
    announce_in_feed: true,
  } })
  const eventId = ev.id ?? ev.event?.id
  const result = { eventId }
  const np = await newPage('desktop')
  const dlDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ics-dl-'))
  try {
    const p = np.page
    const cdp = await p.createCDPSession()
    await cdp.send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: dlDir, browserContextId: np.ctx.id })
    await p.goto(APP + `spaces/${ids.spaceId}`, { waitUntil: 'load' })
    await settled(p)
    const btn = `.sh-event-card[data-event-id="${eventId}"] button.sh-event-card-ics`
    await step('the event card\'s "Add to my calendar" button', p.waitForSelector(btn))
    const navigations = []
    p.on('framenavigated', f => { if (f === p.mainFrame()) navigations.push(f.url()) })
    const [resp] = await Promise.all([
      p.waitForResponse(r => r.url().includes(`/api/calendars/events/${eventId}/export.ics`), { timeout: STEP_TIMEOUT }),
      p.click(btn),
    ])
    result.url = resp.url()
    result.status = resp.status()
    result.disposition = resp.headers()['content-disposition'] || null
    if (resp.status() !== 200) problems.push(`export.ics answered ${resp.status()}`)
    if (!resp.url().startsWith(APP)) problems.push(`export.ics left the ingress prefix: ${resp.url()}`)
    if (!(result.disposition || '').includes('Ingress picnic.ics')) problems.push(`no attachment name: ${result.disposition}`)
    if (navigations.length) problems.push(`the click navigated the page: ${navigations.join(', ')}`)
    // The browser really saved the file, under the event's name.
    const saved = await waitFor('the .ics file to be saved', () => fs.readdirSync(dlDir).find(f => f.endsWith('.ics')) || false).catch(() => null)
    result.saved = saved
    if (saved !== 'Ingress picnic.ics') problems.push(`saved file: ${saved ?? 'none'} (want "Ingress picnic.ics")`)
    await p.screenshot({ path: path.join(SHOTS, 'event-ics-download-desktop.png') })
  } finally {
    await np.ctx.close()
    fs.rmSync(dlDir, { recursive: true, force: true })
    activePage = page
  }
  return { problems, ...result }
})

// 5b. Every album and photo has its own address: the album card and a
//     tile are links under the prefix, the viewer's address survives a
//     reload, Esc / Back step out again — never outside the prefix.
await check('gallery-addresses', async () => {
  const problems = []
  const albumPath = `${PREFIX}/gallery/albums/${ids.albumId}`
  const at = async (want, desc) => {
    await step(`${desc} → ${want} (at ${pathOf(page)})`, page.waitForFunction(w => location.pathname === w, {}, want))
    await settled(page)
  }
  await page.goto(APP + 'gallery', { waitUntil: 'load' })
  await settled(page)
  const albumHref = await step('the seeded album card is a link', page.waitForFunction(
    () => [...document.querySelectorAll('a.sh-album-card')].find(a => a.textContent.includes('Ingress album'))?.getAttribute('href')))
  if ((await albumHref.jsonValue()) !== albumPath) problems.push(`album link is ${await albumHref.jsonValue()}, want ${albumPath}`)
  await page.evaluate(() => [...document.querySelectorAll('a.sh-album-card')].find(a => a.textContent.includes('Ingress album')).click())
  await at(albumPath, 'the album card')
  const tile = await step('a photo tile link', page.waitForSelector(`a.sh-gallery-item[data-item-id="${ids.galleryItemId}"]`))
  const tileHref = await tile.evaluate(a => a.getAttribute('href'))
  const photoPath = `${albumPath}/${ids.galleryItemId}`
  if (tileHref !== photoPath) problems.push(`photo link is ${tileHref}, want ${photoPath}`)
  await tile.click()
  await at(photoPath, 'the tile')
  await step('the viewer dialog', page.waitForSelector('.sh-gviewer[role="dialog"]'))
  await page.screenshot({ path: path.join(SHOTS, 'gallery-viewer.png') })
  await page.reload({ waitUntil: 'load' })
  await at(photoPath, 'a reload keeps the photo')
  await step('the viewer after a reload', page.waitForSelector('.sh-gviewer[role="dialog"] img.sh-gviewer-photo'))
  const src = await page.$eval('img.sh-gviewer-photo', i => i.src)
  if (!underPrefix(new URL(src).pathname)) problems.push(`viewer photo outside the prefix: ${src}`)
  // ♡ Favourite: the PUT stays under the prefix (D12, private).
  const [fav] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'PUT' && /api\/gallery\/items\/[^/]+\/favourite$/.test(new URL(r.url()).pathname)),
    page.click('.sh-gviewer-fav'),
  ])
  if (!underPrefix(new URL(fav.url()).pathname)) problems.push(`favourite PUT outside the prefix: ${fav.url()}`)
  if (fav.status() !== 204) problems.push(`favourite PUT → ${fav.status()}`)
  await page.keyboard.press('Escape')
  await at(albumPath, 'Esc closes the viewer to its album')
  // Selecting a tile and saving it: the download POST stays under the
  // prefix and the tile (a link) is not followed.
  await page.evaluate(() => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Select').click())
  await step('a selectable tile', page.waitForSelector(`button.sh-gallery-item[data-item-id="${ids.galleryItemId}"]`))
  await page.click(`button.sh-gallery-item[data-item-id="${ids.galleryItemId}"]`)
  const [dl] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && /api\/gallery\/download$/.test(new URL(r.url()).pathname)),
    page.evaluate(() => [...document.querySelectorAll('.sh-selbar button')].find(b => b.textContent.trim() === 'Download').click()),
  ])
  if (!underPrefix(new URL(dl.url()).pathname)) problems.push(`gallery download POSTed outside the prefix: ${dl.url()}`)
  if (dl.status() !== 200) problems.push(`gallery download → ${dl.status()}`)
  if (pathOf(page) !== albumPath) problems.push(`selecting a tile navigated to ${pathOf(page)}`)
  // Share a copy (D8): the sheet reads its targets and POSTs the share
  // under the prefix; nothing navigates.
  const [targets] = await Promise.all([
    page.waitForResponse(r => /api\/gallery\/share\/targets$/.test(new URL(r.url()).pathname)),
    page.evaluate(() => [...document.querySelectorAll('.sh-selbar button')].find(b => b.textContent.trim() === 'Share').click()),
  ])
  if (!underPrefix(new URL(targets.url()).pathname)) problems.push(`share targets fetched outside the prefix: ${targets.url()}`)
  if (targets.status() !== 200) problems.push(`share targets → ${targets.status()}`)
  await step('the household feed target', page.waitForSelector('input[name="sh-share-target"][value="feed"]'))
  await page.click('input[name="sh-share-target"][value="feed"]')
  await page.screenshot({ path: path.join(SHOTS, 'gallery-share.png') })
  const [shared] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && /api\/gallery\/share$/.test(new URL(r.url()).pathname)),
    page.evaluate(() => [...document.querySelectorAll('.sh-share-sheet button')].find(b => b.textContent.trim() === 'Share a copy').click()),
  ])
  if (!underPrefix(new URL(shared.url()).pathname)) problems.push(`share POSTed outside the prefix: ${shared.url()}`)
  if (shared.status() !== 200) problems.push(`share → ${shared.status()}`)
  else if ((await shared.json()).shared !== 1) problems.push(`share copied ${(await shared.json()).shared}, want 1`)
  if (pathOf(page) !== albumPath) problems.push(`sharing navigated to ${pathOf(page)}`)
  await page.keyboard.press('Escape')
  await page.goBack()
  await at(`${PREFIX}/gallery`, 'Back to the albums')
  // The trash: from the albums' ⋯, its own address, Back returns.
  await step('the albums ⋯', page.waitForSelector('button[aria-label="Gallery options"]'))
  // A DOM click: the share's toast may still sit over the ⋯ button.
  await page.evaluate(() => document.querySelector('button[aria-label="Gallery options"]').click())
  await step('the Trash menu item', page.waitForFunction(
    () => [...document.querySelectorAll('[role=menuitem]')].some(b => b.textContent.trim() === 'Trash')))
  await page.evaluate(() => [...document.querySelectorAll('[role=menuitem]')].find(b => b.textContent.trim() === 'Trash').click())
  await at(`${PREFIX}/gallery/trash`, 'the trash from the albums ⋯')
  await step('the trash page', page.waitForSelector('.sh-trash'))
  await page.screenshot({ path: path.join(SHOTS, 'gallery-trash.png') })
  await page.goBack()
  await at(`${PREFIX}/gallery`, 'Back from the trash')
  // Your favourites: the ♥ chip, its own address, a tile opens the viewer
  // at /gallery/favourites/<photo>, Esc and Back step out again.
  const favPath = `${PREFIX}/gallery/favourites`
  const chip = await step('the ♥ Favourites chip', page.waitForSelector('a.sh-gallery-chip'))
  const chipHref = await chip.evaluate(a => a.getAttribute('href'))
  if (chipHref !== favPath) problems.push(`favourites chip is ${chipHref}, want ${favPath}`)
  await chip.click()
  await at(favPath, 'the favourites chip')
  const favTile = await step('a favourite tile link', page.waitForSelector(`a.sh-gallery-item[data-item-id="${ids.galleryItemId}"]`))
  const favPhoto = `${favPath}/${ids.galleryItemId}`
  const favTileHref = await favTile.evaluate(a => a.getAttribute('href'))
  if (favTileHref !== favPhoto) problems.push(`favourite tile link is ${favTileHref}, want ${favPhoto}`)
  await favTile.click()
  await at(favPhoto, 'a favourite tile')
  await step('the viewer on a favourite', page.waitForSelector('.sh-gviewer[role="dialog"] img.sh-gviewer-photo'))
  await page.screenshot({ path: path.join(SHOTS, 'gallery-favourites-viewer.png') })
  await page.keyboard.press('Escape')
  await at(favPath, 'Esc closes the viewer to the favourites')
  await page.goBack()
  await at(`${PREFIX}/gallery`, 'Back from the favourites')
  // Search (D11): typing in the albums' field lands on
  // /gallery/search?q=, the search GET stays under the prefix, a result
  // opens the viewer at /gallery/search/<photo>?q=, Esc and Back step out.
  const searchPath = `${PREFIX}/gallery/search`
  const field = await step('the gallery search field', page.waitForSelector('input.sh-gallery-search__input'))
  const [found] = await Promise.all([
    page.waitForResponse(r => /api\/gallery\/search$/.test(new URL(r.url()).pathname)),
    (async () => { await field.click(); await page.keyboard.type('ingress') })(),
  ])
  if (!underPrefix(new URL(found.url()).pathname)) problems.push(`gallery search GET outside the prefix: ${found.url()}`)
  if (found.status() !== 200) problems.push(`gallery search → ${found.status()}`)
  await at(searchPath, 'typing a search')
  const q = await page.evaluate(() => new URLSearchParams(location.search).get('q'))
  if (q !== 'ingress') problems.push(`search address carries q=${q}, want ingress`)
  const hit = await step('a search result tile link', page.waitForSelector(`a.sh-gallery-item[data-item-id="${ids.galleryItemId}"]`))
  const hitHref = await hit.evaluate(a => a.getAttribute('href'))
  const hitPath = `${searchPath}/${ids.galleryItemId}`
  if (hitHref !== `${hitPath}?q=ingress`) problems.push(`search result link is ${hitHref}, want ${hitPath}?q=ingress`)
  await hit.click()
  await at(hitPath, 'a search result')
  await step('the viewer on a search result', page.waitForSelector('.sh-gviewer[role="dialog"] img.sh-gviewer-photo'))
  await page.screenshot({ path: path.join(SHOTS, 'gallery-search-viewer.png') })
  await page.keyboard.press('Escape')
  await at(searchPath, 'Esc closes the viewer to the results')
  await page.goBack()
  await at(`${PREFIX}/gallery`, 'Back from the search')
  return { problems, albumPath, photoPath, viewerSrc: src }
})

// 6. The way Home Assistant really mounts the panel: inside an iframe.
await check('iframe-embed', async () => {
  const { ctx, page: p } = await newPage('desktop')
  await p.goto(PROXY + '/frame', { waitUntil: 'load' })
  const handle = await p.waitForSelector('iframe#app')
  const frame = await handle.contentFrame()
  await step('the app shell inside the iframe', frame.waitForSelector('#main'))
  await frame.evaluate(() => {
    const a = [...document.querySelectorAll('a[href]')].find(el => new URL(el.href).pathname.endsWith('/dms') && el.offsetParent !== null)
    if (!a) throw new Error('no visible /dms link inside the iframe')
    a.click()
  })
  await frame.waitForFunction(want => location.pathname === want, {}, PREFIX + '/dms')
  const topPath = pathOf(p)
  await p.screenshot({ path: path.join(SHOTS, 'iframe-dms.png') })
  await ctx.close()
  activePage = page
  return { problems: topPath === '/frame' ? [] : [`the top frame navigated to ${topPath}`] }
})

// 6b. A Companion push tap: HA opens /<app slug>/<encoded in-app link>
//     (HaosAdapter.companion_click_url — Python quote(link, safe="/")),
//     the panel still loads the ingress root and posts the route tail
//     (home-assistant/properties). The app must land on the link — query
//     kept — with the top frame untouched; a later route change (a tap
//     while the panel is open) moves it again; a re-sent route (resize)
//     must not pull the user back; a tail that isn't an in-app path is
//     ignored.
await check('iframe-deep-link', async () => {
  const problems = []
  const companionTail = link => encodeURIComponent(link).replace(/%2F/g, '/')
  const link = `/post/${ids.postId}?comment=${ids.commentId}`
  const tapUrl = `${PROXY}/frame${companionTail(link)}`
  const { ctx, page: p } = await newPage('desktop')
  activePage = p
  await p.goto(tapUrl, { waitUntil: 'load' })
  const frame = await (await p.waitForSelector('iframe#app')).contentFrame()
  const src = await p.$eval('iframe#app', el => el.getAttribute('src'))
  if (src !== PREFIX + '/') problems.push(`the fake panel's iframe src is ${src}, HA always loads the ingress root`)
  await step(`the tapped link ${PREFIX}${link} inside the iframe`,
    frame.waitForFunction(w => location.pathname + location.search === w, {}, `${PREFIX}${link}`))
  await step('the post page paints', frame.waitForSelector('#main'))
  await networkIdle(p)
  await p.screenshot({ path: path.join(SHOTS, 'iframe-deep-link-post.png') })
  // For the report: the first route replaces the root entry (not asserted —
  // Chrome counts the parent's entries too).
  const historyLength = await frame.evaluate(() => history.length)

  // The user moves on inside the app; HA re-sends the same route on resize.
  await frame.evaluate(() => {
    const a = [...document.querySelectorAll('a[href]')].find(el => new URL(el.href).pathname.endsWith('/dms') && el.offsetParent !== null)
    if (!a) throw new Error('no visible /dms link inside the iframe')
    a.click()
  })
  await step(`in-app navigation to ${PREFIX}/dms`, frame.waitForFunction(w => location.pathname === w, {}, PREFIX + '/dms'))
  // Count the panel messages the iframe has handled: our listener runs after
  // the app's (registration order), so once it has seen a message the app
  // has acted on it — no fixed sleep needed for "did not move".
  await frame.evaluate(() => {
    window.__haSeen = 0
    addEventListener('message', e => { if (e.data?.type === 'home-assistant/properties') window.__haSeen += 1 })
  })
  const handled = async send => {
    const before = await frame.evaluate(() => window.__haSeen)
    await send()
    await step('the iframe to get the panel route', frame.waitForFunction(n => window.__haSeen > n, {}, before))
  }
  await handled(() => p.evaluate(() => window.haResend()))
  const afterResend = await frame.evaluate(() => location.pathname)
  if (afterResend !== PREFIX + '/dms') problems.push(`a re-sent panel route pulled the app back to ${afterResend}`)

  // A tap while the panel is open: HA navigates its own URL.
  await p.evaluate(u => window.haNavigate(u), `/frame${companionTail('/calendar')}`)
  await step(`warm tap → ${PREFIX}/calendar`, frame.waitForFunction(w => location.pathname === w, {}, PREFIX + '/calendar'))

  // A tail that is not an in-app path never moves the app.
  await handled(() => p.evaluate(u => window.haNavigate(u), '/frame/%2F%2Fevil.example%2Fx'))
  const afterEvil = await frame.evaluate(() => location.href)
  if (!afterEvil.startsWith(PROXY + PREFIX + '/calendar')) problems.push(`a hostile route tail moved the app to ${afterEvil}`)

  const topPath = pathOf(p)
  if (!topPath.startsWith('/frame')) problems.push(`the top frame navigated to ${topPath}`)
  await ctx.close()
  activePage = page
  return { problems, tapUrl, historyLength }
})

// 6c. A Social Home App: installed from the fake catalog, opened from the
//     Apps page. Its sandboxed frame loads under the prefix (the signed
//     entry URL through the proxy), the app's bridge request is
//     answered (the host shows the frame only then), the frame fills the
//     space under the topbar down to the window / the phone's tab bar with
//     no page scroll, and Back returns to the Apps page under the prefix.
await check('app-frame', async () => {
  const problems = []
  const probe = { id: 'ingress-probe', name: 'Ingress probe' }
  await asUser('alice', 'POST', '/api/apps', { json: { app_id: probe.id } })
  const fills = {}
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    await p.goto(APP + 'apps', { waitUntil: 'load' })
    await step('the Apps page', settled(p))
    const open = T('apps.open_named').replace('{name}', probe.name)
    await step(`"${open}"`, p.waitForSelector(`button[aria-label="${open}"]`))
    await p.click(`button[aria-label="${open}"]`)
    await step('the app frame shown (its bridge request answered)',
      p.waitForSelector('iframe.sh-app-frame:not(.sh-app-frame--pending)'))
    const frame = await (await p.$('iframe.sh-app-frame')).contentFrame()
    await step('the app ran and heard back from the host',
      frame.waitForFunction(id => document.getElementById('out')?.textContent === `probe ready ${id}`, {}, probe.id))
    if (!underPrefix(new URL(frame.url()).pathname)) problems.push(`[${vp}] app frame loaded ${frame.url()} — outside the prefix`)
    if (pathOf(p) !== `${PREFIX}/apps/${probe.id}`) problems.push(`[${vp}] app opened at ${pathOf(p)}`)
    const m = await p.evaluate(() => {
      const f = document.querySelector('iframe.sh-app-frame').getBoundingClientRect()
      const nav = document.querySelector('.sh-mobile-nav')?.getBoundingClientRect()
      const bottom = nav && nav.height > 0 ? nav.top : innerHeight
      return { frameTop: f.top, frameBottom: f.bottom, frameHeight: f.height, bottom, pageScroll: document.documentElement.scrollHeight - innerHeight }
    })
    fills[vp] = m
    if (Math.abs(m.frameBottom - m.bottom) > 1) problems.push(`[${vp}] the app frame ends at ${m.frameBottom}px, the visible area at ${m.bottom}px`)
    if (m.pageScroll > 1) problems.push(`[${vp}] the page scrolls ${m.pageScroll}px around the app frame`)
    await p.screenshot({ path: path.join(SHOTS, `app-frame-${vp}.png`) })
    await p.click('.sh-app-host__bar button') // the host's Back
    await step('Back to the Apps page', p.waitForFunction(want => location.pathname === want, {}, `${PREFIX}/apps`))
    await ctx.close()
  }
  activePage = page
  return { problems, fills }
})

// 6c2. An app's detail page (``/apps/<id>/about``, never launches it):
//      the app's name on the Apps page links there under the prefix, the
//      page shows what the app can do, and its back link returns to the
//      Apps page under the prefix — on a desktop and a phone.
await check('app-about', async () => {
  const problems = []
  const probe = { id: 'ingress-probe', name: 'Ingress probe' }
  // Installed by app-frame; again here when run alone (--only).
  await asUser('alice', 'POST', '/api/apps', { json: { app_id: probe.id } }).catch(() => {})
  const want = `${PREFIX}/apps/${probe.id}/about`
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    await p.goto(APP + 'apps', { waitUntil: 'load' })
    await step('the Apps page', settled(p))
    await step(`the "${probe.name}" link`, p.waitForSelector('a.sh-apps-row__link'))
    const href = await p.$eval('a.sh-apps-row__link', a => new URL(a.href).pathname)
    if (href !== want) problems.push(`[${vp}] the app's name links to ${href}, not ${want}`)
    await p.click('a.sh-apps-row__link')
    await step(`the detail page at ${want}`, p.waitForFunction(w => location.pathname === w, {}, want))
    const can = T('apps.detail.can_do').replace('{name}', probe.name)
    await step(`"${can}"`, p.waitForFunction(t => [...document.querySelectorAll('h2')].some(h => h.textContent === t), {}, can))
    if (await p.$('iframe.sh-app-frame')) problems.push(`[${vp}] the detail page launched the app`)
    await p.screenshot({ path: path.join(SHOTS, `app-about-${vp}.png`) })
    await p.click('a.sh-apps-back')
    await step('Back to the Apps page', p.waitForFunction(w => location.pathname === w, {}, `${PREFIX}/apps`))
    // The Your apps | Store switch deep-links the view under the prefix.
    await step('the Store tab', p.waitForSelector('#sh-apps-tab-store'))
    await p.click('#sh-apps-tab-store')
    await step(`the Store at ${PREFIX}/apps?tab=store`, p.waitForFunction(
      w => location.pathname === w && location.search === '?tab=store', {}, `${PREFIX}/apps`))
    await step('the Store panel', p.waitForSelector('#sh-apps-panel-store'))
    await ctx.close()
  }
  activePage = page
  return { problems }
})

// 6c3. The gift draw's result sheet on its own address
//      (``/apps/<id>/draw/<table>``, v_78 — where "Your gift draw is
//      ready" leads): it renders under the prefix, reads its result
//      through the prefix (no table here → "no name yet"), and Done goes
//      back to the Apps page under the prefix — on a desktop and a phone.
await check('app-draw-result', async () => {
  const problems = []
  const want = `${PREFIX}/apps/ingress-probe/draw/no-such-table`
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    const fetched = p.waitForResponse(r => r.url().includes('/engines/draw/result'))
    await p.goto(APP + 'apps/ingress-probe/draw/no-such-table', { waitUntil: 'load' })
    await step('the result sheet', settled(p))
    const res = await step('its result request', fetched)
    if (!underPrefix(new URL(res.url()).pathname)) problems.push(`[${vp}] the result was read outside the prefix: ${res.url()}`)
    if (pathOf(p) !== want) problems.push(`[${vp}] the sheet opened at ${pathOf(p)}, not ${want}`)
    // No table here: "no name yet" (or, for an app without the people
    // permission, "couldn't load") — either way Social Home's own words.
    const said = [T('apps.draw.result.none'), T('apps.draw.result.load_failed')]
    await step(`"${said[0]}"`, p.waitForFunction(ts => ts.some(t => document.body.textContent.includes(t)), {}, said))
    await p.screenshot({ path: path.join(SHOTS, `app-draw-result-${vp}.png`) })
    // Done ignores taps for its first 600 ms (an app-timed tap).
    await new Promise(r => setTimeout(r, 700))
    const done = T('apps.draw.result.done')
    await p.evaluate(t => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === t)?.click(), done)
    await step('Done goes to Apps', p.waitForFunction(w => location.pathname === w, {}, `${PREFIX}/apps`))
    await ctx.close()
  }
  activePage = page
  return { problems }
})

// 6d. "Play" opens the game you were invited to (D12): Bob invites Alice
//     twice in the probe app; her Needs you's Play links to
//     <prefix>/apps/<id>?session=<sid>, the host takes in that one invite
//     (POST under the prefix) and hands it to the app as its launch
//     context — and the second invite still waits in Needs you.
await check('app-play-launch', async () => {
  const problems = []
  const appId = 'ingress-probe'
  // Installed by app-frame; again here when run alone (--only).
  await asUser('alice', 'POST', '/api/apps', { json: { app_id: appId } }).catch(() => {})
  const me = await asUser('alice', 'GET', '/api/me')
  // The invite sheet's list (D3: Social Home's own read — an app's
  // /contacts holds only people it was given), and its Send.
  const { people } = await asUser('bob', 'GET', `/api/apps/${appId}/invitable`)
  const alice = people.find(c => c.is_local && c.user_ref === me.user_id)
  if (!alice) throw new Error(`alice is not in bob's ${appId} invite sheet`)
  const target = { instance_id: alice.instance_id, user_ref: alice.user_ref, is_local: true }
  const invite = async () => (await asUser('bob', 'POST', `/api/apps/${appId}/sessions`, { json: { target } })).session_id
  const waiting = async () => (await asUser('alice', 'GET', '/api/notifications/needs-you')).items
    .map(n => n.object_key).filter(k => k?.startsWith(`app_session:${appId}/`))
  const played = {}
  for (const vp of ['desktop', 'mobile']) {
    const sid = await invite()
    const other = await invite()
    const { ctx, page: p } = await newPage(vp)
    await p.goto(APP + 'notifications', { waitUntil: 'load' })
    await step('the Notifications page', settled(p))
    const want = `${PREFIX}/apps/${appId}?session=${sid}`
    const sel = `a.sh-btn[href$="?session=${sid}"]`
    await step(`"${T('notifications.needs_you.play')}" for ${sid}`, p.waitForSelector(sel))
    const href = await p.$eval(sel, a => a.getAttribute('href'))
    if (href !== want) problems.push(`[${vp}] Play href is ${href}, want ${want}`)
    const [accept] = await Promise.all([
      p.waitForResponse(r => r.url().includes(`/sessions/${sid}/accept`) && r.request().method() === 'POST'),
      p.click(sel),
    ])
    if (!underPrefix(new URL(accept.url()).pathname)) problems.push(`[${vp}] accept POST went to ${accept.url()} (outside the prefix)`)
    if (accept.status() !== 200) problems.push(`[${vp}] accept POST → ${accept.status()}`)
    await step('the app frame shown', p.waitForSelector('iframe.sh-app-frame:not(.sh-app-frame--pending)'))
    const frame = await (await p.$('iframe.sh-app-frame')).contentFrame()
    await step('the app launched into that game',
      frame.waitForFunction(t => document.getElementById('out')?.textContent === t, {}, `probe ready ${appId} launch ${sid} invite`))
    const loc = await p.evaluate(() => location.pathname + location.search)
    if (loc !== want) problems.push(`[${vp}] the app opened at ${loc}, want ${want}`)
    if (!underPrefix(new URL(frame.url()).pathname)) problems.push(`[${vp}] app frame loaded ${frame.url()} — outside the prefix`)
    await p.screenshot({ path: path.join(SHOTS, `app-play-launch-${vp}.png`) })
    const left = await waiting()
    if (left.includes(`app_session:${appId}/${sid}`)) problems.push(`[${vp}] the played invite still waits in Needs you`)
    if (!left.includes(`app_session:${appId}/${other}`)) problems.push(`[${vp}] the other invite left Needs you — Play accepted more than its own`)
    played[vp] = { sid, other, left }
    await ctx.close()
  }
  // Opening the app without Play accepts nothing.
  const before = await waiting()
  const { ctx, page: p } = await newPage('desktop')
  await p.goto(APP + `apps/${appId}`, { waitUntil: 'load' })
  await step('the app frame shown (no Play)', p.waitForSelector('iframe.sh-app-frame:not(.sh-app-frame--pending)'))
  const frame = await (await p.$('iframe.sh-app-frame')).contentFrame()
  await step('the app ran without a launch',
    frame.waitForFunction(t => document.getElementById('out')?.textContent === t, {}, `probe ready ${appId}`))
  await ctx.close()
  activePage = page
  const after = await waiting()
  if (after.length !== before.length) problems.push(`opening the app took ${before.length - after.length} invite(s) out of Needs you`)
  return { problems, played, waitingAfterOpen: after }
})

// 6d½. A space invites someone from the inviter's own household exactly
//      like someone from another household: "Send invite" → a pending
//      invite they accept (never "Add" / seated without asking). Several
//      people are picked and invited at once, and people already in the
//      space are not offered again.
await check('space-invite-household', async () => {
  const problems = []
  const result = {}
  const openPicker = async (p) => {
    await p.goto(APP + `spaces/${ids.spaceId}/members`, { waitUntil: 'load' })
    await settled(p)
    await step('the members "+ Invite" button', p.waitForFunction(() => [...document.querySelectorAll('.sh-member-list-invite-actions button')].some(b => b.textContent.includes('Invite'))))
    await p.evaluate(() => document.querySelector('.sh-member-list-invite-actions button').click())
    await step('the invite picker', p.waitForSelector('.sh-remote-invite-picker'))
    return p.$$eval('.sh-remote-invite-row__name', ns => ns.map(n => n.textContent.trim().toLowerCase()))
  }
  const sendLabel = p => p.$eval('.sh-modal-actions button:last-child', b => b.textContent.trim())
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    try {
      const names = await openPicker(p)
      const want = ['bob', 'carol'].map(w => names.findIndex(n => n.includes(w)))
      if (want.some(i => i < 0)) { problems.push(`${vp}: bob / carol (same household) not offered: ${JSON.stringify(names)}`); continue }
      await p.evaluate(i => document.querySelectorAll('.sh-remote-invite-row')[i].click(), want[0])
      if (await sendLabel(p) !== 'Send invite') problems.push(`${vp}: one pick says "${await sendLabel(p)}", want "Send invite"`)
      await p.evaluate(i => document.querySelectorAll('.sh-remote-invite-row')[i].click(), want[1])
      if (await sendLabel(p) !== 'Send 2 invites') problems.push(`${vp}: two picks say "${await sendLabel(p)}", want "Send 2 invites"`)
      await p.screenshot({ path: path.join(SHOTS, `space-invite-household-${vp}.png`) })
      const posts = []
      const onResp = r => {
        if (r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith(`/api/spaces/${ids.spaceId}/members`)) posts.push(r.status())
      }
      p.on('response', onResp)
      await p.evaluate(() => document.querySelector('.sh-modal-actions button:last-child').click())
      // Re-inviting someone with a pending invite returns that invite.
      await step('the "2 invites sent" toast', p.waitForFunction(() => document.body.textContent.includes('2 invites sent')))
      p.off('response', onResp)
      if (posts.length !== 2 || posts.some(s => s !== 202)) problems.push(`${vp}: invite POSTs ${JSON.stringify(posts)}, want two 202s (pending invites)`)
      result[vp] = posts
    } finally {
      await ctx.close()
      activePage = page
    }
  }
  const invites = {}
  for (const who of ['bob', 'carol']) {
    const inv = ((await asUser(who, 'GET', '/api/local_invites')) || []).find(i => i.space_id === ids.spaceId)
    if (!inv) problems.push(`${who} has no pending invite to the space`)
    invites[who] = inv?.id ?? null
  }
  // Bob accepts; the picker no longer offers him (already in the space).
  if (invites.bob) {
    await asUser('bob', 'POST', `/api/local_invites/${invites.bob}/accept`)
    const { ctx, page: p } = await newPage('desktop')
    try {
      const names = await openPicker(p)
      if (names.some(n => n.includes('bob'))) problems.push(`bob is in the space but still offered: ${JSON.stringify(names)}`)
      result.afterAccept = names
    } finally {
      await ctx.close()
      activePage = page
    }
  }
  return { problems, ...result, invites }
})

// 6e. Invites go through Social Home (D3): the probe app's "Invite" asks
//     for the invite sheet (people.pick); the host draws it outside the
//     frame, reads GET …/invitable and on Send POSTs …/sessions — both
//     under the prefix — and the app gets back the session id.
await check('app-invite-sheet', async () => {
  const problems = []
  const appId = 'ingress-probe'
  await asUser('alice', 'POST', '/api/apps', { json: { app_id: appId } }).catch(() => {})
  const sent = {}
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    await p.goto(APP + `apps/${appId}`, { waitUntil: 'load' })
    await step('the app frame shown', p.waitForSelector('iframe.sh-app-frame:not(.sh-app-frame--pending)'))
    const frame = await (await p.$('iframe.sh-app-frame')).contentFrame()
    const [list] = await Promise.all([
      p.waitForResponse(r => r.url().includes(`/apps/${appId}/invitable`)),
      frame.click('#pick'),
    ])
    if (!underPrefix(new URL(list.url()).pathname)) problems.push(`[${vp}] invitable GET went to ${list.url()} (outside the prefix)`)
    if (list.status() !== 200) problems.push(`[${vp}] invitable GET → ${list.status()}`)
    await step('the invite sheet, outside the frame', p.waitForSelector('.sh-invite-sheet .sh-invite-sheet__person'))
    if (await frame.$('.sh-invite-sheet')) problems.push(`[${vp}] the sheet rendered inside the app frame`)
    await p.click('.sh-invite-sheet .sh-invite-sheet__person')
    // Send ignores taps for its first 600 ms (tap-jacking guard).
    await new Promise(r => setTimeout(r, 700))
    await p.screenshot({ path: path.join(SHOTS, `app-invite-sheet-${vp}.png`) })
    const [open] = await Promise.all([
      p.waitForResponse(r => r.url().includes(`/apps/${appId}/sessions`) && r.request().method() === 'POST'),
      p.click('[data-testid=invite-send]'),
    ])
    if (!underPrefix(new URL(open.url()).pathname)) problems.push(`[${vp}] sessions POST went to ${open.url()} (outside the prefix)`)
    if (open.status() !== 201) problems.push(`[${vp}] sessions POST → ${open.status()}`)
    await step('the app got the picked person', frame.waitForFunction(() => /^picked 1 /.test(document.getElementById('picked')?.textContent || '')))
    sent[vp] = await frame.$eval('#picked', e => e.textContent)
    await ctx.close()
  }
  activePage = page
  return { problems, sent }
})

// 6f. Games in a space (group play, v_77): Alice allows the group game
//     ``table-probe`` in her space and opens a game. At 1280×720 /
//     390×844 the space's feed shows "Open games" whose links stay under
//     the prefix (her game → <prefix>/apps/table-probe/tables/<sid>, "All
//     games" → <prefix>/spaces/<id>/games), the Games section and its
//     Start-a-game sheet open, and Settings › Games allowed here saves
//     its switch with a PUT under the prefix.
await check('space-games', async () => {
  const problems = []
  const appId = 'table-probe'
  await asUser('alice', 'POST', '/api/apps', { json: { app_id: appId } }).catch(() => {})
  await asUser('alice', 'PUT', `/api/spaces/${ids.spaceId}/games/allowed`, { json: { allowed_apps: [appId] } })
  const gamesPath = `${PREFIX}/spaces/${ids.spaceId}/games`
  const saved = {}
  const sids = {}
  for (const vp of ['desktop', 'mobile']) {
    // A fresh game per viewport: turning the app off below closes its
    // waiting games (D10).
    const opened = await asUser('alice', 'POST', `/api/spaces/${ids.spaceId}/games`, { json: { app_id: appId, max_players: 4 } })
    const sid = opened.table.session_id
    sids[vp] = sid
    const gamePath = `${PREFIX}/apps/${appId}/tables/${sid}`
    const { ctx, page: p } = await newPage(vp)
    await p.goto(APP + `spaces/${ids.spaceId}`, { waitUntil: 'load' })
    await step('the space feed', settled(p))
    const strip = T('space.games.strip_title')
    await step(`"${strip}" on the feed`, p.waitForFunction(t => [...document.querySelectorAll('.sh-games-strip h2')].some(h => h.textContent === t), {}, strip))
    const hrefs = await p.$$eval('.sh-games-strip a', as => as.map(a => new URL(a.href).pathname))
    if (!hrefs.includes(gamePath)) problems.push(`[${vp}] the strip doesn't link the game to ${gamePath}: ${hrefs.join(', ')}`)
    if (!hrefs.includes(gamesPath)) problems.push(`[${vp}] "All games" doesn't link to ${gamesPath}: ${hrefs.join(', ')}`)
    for (const h of hrefs) if (!underPrefix(h)) problems.push(`[${vp}] strip link ${h} is outside the prefix`)
    await p.screenshot({ path: path.join(SHOTS, `space-games-strip-${vp}.png`) })
    await p.click('.sh-games-strip__all')
    await step(`the Games section at ${gamesPath}`, p.waitForFunction(w => location.pathname === w, {}, gamesPath))
    const start = T('space.games.start')
    await step(`"${start}"`, p.waitForFunction(t => [...document.querySelectorAll('.sh-games-section__bar button')].some(b => b.textContent === t), {}, start))
    await p.screenshot({ path: path.join(SHOTS, `space-games-section-${vp}.png`) })
    await p.click('.sh-games-section__bar button')
    await step('the Start-a-game sheet', p.waitForSelector('.sh-start-game [role=radio], .sh-start-game input[type=radio]'))
    await p.screenshot({ path: path.join(SHOTS, `space-games-start-${vp}.png`) })
    await p.keyboard.press('Escape')
    await p.goto(APP + `spaces/${ids.spaceId}/settings/games`, { waitUntil: 'load' })
    await step('Settings › Games allowed here', settled(p))
    const sw = `#sh-game-allowed-${appId}`
    await step(`the ${appId} switch`, p.waitForSelector(sw))
    if (!(await p.$eval(sw, e => e.checked))) problems.push(`[${vp}] ${appId} isn't shown as allowed`)
    await p.screenshot({ path: path.join(SHOTS, `space-games-settings-${vp}.png`) })
    // Off and on again: each flip is one PUT under the prefix.
    for (const want of [false, true]) {
      const [put] = await Promise.all([
        p.waitForResponse(r => r.url().includes(`/spaces/${ids.spaceId}/games/allowed`) && r.request().method() === 'PUT'),
        p.click(sw),
      ])
      if (!underPrefix(new URL(put.url()).pathname)) problems.push(`[${vp}] games PUT went to ${put.url()} (outside the prefix)`)
      if (put.status() !== 200) problems.push(`[${vp}] games PUT → ${put.status()}`)
      await step(`the switch ${want ? 'on' : 'off'} and saved`, p.waitForFunction((s, w) => {
        const e = document.querySelector(s)
        return e && e.checked === w && !e.disabled
      }, {}, sw, want))
    }
    saved[vp] = true
    await ctx.close()
  }
  activePage = page
  return { problems, sids, saved }
})

// 6g. A group game (v_76): Bob opens one in the probe app for Alice. Her
//     Needs you's Join links to <prefix>/apps/<id>/tables/<sid>; the click
//     POSTs …/groups/<sid>/join under the prefix, then lands on the game's
//     Who's-in page there, whose "Open <app>" link stays under the prefix
//     too. A cold load of that page (a deep link) renders it as well.
await check('app-group-lobby', async () => {
  const problems = []
  const appId = 'ingress-probe'
  await asUser('alice', 'POST', '/api/apps', { json: { app_id: appId } }).catch(() => {})
  const me = await asUser('alice', 'GET', '/api/me')
  const { people } = await asUser('bob', 'GET', `/api/apps/${appId}/invitable`)
  const alice = people.find(c => c.is_local && c.user_ref === me.user_id)
  if (!alice) throw new Error(`alice is not in bob's ${appId} invite sheet`)
  const target = { instance_id: alice.instance_id, user_ref: alice.user_ref, is_local: true }
  const joined = {}
  for (const vp of ['desktop', 'mobile']) {
    const { group } = await asUser('bob', 'POST', `/api/apps/${appId}/groups`, { json: { targets: [target] } })
    const sid = group.session_id
    const lobby = `${PREFIX}/apps/${appId}/tables/${sid}`
    const { ctx, page: p } = await newPage(vp)
    await p.goto(APP + 'notifications', { waitUntil: 'load' })
    await step('the Notifications page', settled(p))
    const sel = `a.sh-btn[href$="/tables/${sid}"]`
    await step(`"${T('notifications.needs_you.join')}" for ${sid}`, p.waitForSelector(sel))
    const href = await p.$eval(sel, a => a.getAttribute('href'))
    if (href !== lobby) problems.push(`[${vp}] Join href is ${href}, want ${lobby}`)
    const [join] = await Promise.all([
      p.waitForResponse(r => r.url().includes(`/groups/${sid}/join`) && r.request().method() === 'POST'),
      p.click(sel),
    ])
    if (!underPrefix(new URL(join.url()).pathname)) problems.push(`[${vp}] join POST went to ${join.url()} (outside the prefix)`)
    if (join.status() !== 200) problems.push(`[${vp}] join POST → ${join.status()}`)
    await step(`the Who's-in page at ${lobby}`, p.waitForFunction(w => location.pathname === w, {}, lobby))
    await step('the players listed', p.waitForSelector('.sh-game-lobby .sh-seat-list'))
    const open = await p.$eval('.sh-game-lobby a.sh-btn', a => a.getAttribute('href')).catch(() => null)
    const wantOpen = `${PREFIX}/apps/${appId}?session=${sid}`
    if (open !== wantOpen) problems.push(`[${vp}] "Open" links to ${open}, want ${wantOpen}`)
    await p.screenshot({ path: path.join(SHOTS, `app-group-lobby-${vp}.png`) })
    await ctx.close()
    // A cold load of the page itself (a shared link, a reload).
    const cold = await newPage(vp)
    await cold.page.goto(PROXY + lobby, { waitUntil: 'load' })
    await step('the Who\'s-in page from a cold load', cold.page.waitForSelector('.sh-game-lobby .sh-seat-list'))
    if (pathOf(cold.page) !== lobby) problems.push(`[${vp}] cold load moved to ${pathOf(cold.page)}`)
    await cold.ctx.close()
    joined[vp] = sid
  }
  activePage = page
  return { problems, joined }
})

// 6b. A rate-limited cold start: the first two /api/me probes answer 429
//     (Retry-After: 3). The SPA must say "Too many requests" with a
//     countdown — never a blank page, IngressAuthFailed, a password form
//     or a toast — and boot into the app on its own once answered.
await check('ingress-429-rate-limited', async () => {
  const problems = []
  const states = {}
  for (const vp of ['desktop', 'mobile']) {
    const { ctx, page: p } = await newPage(vp)
    let limited = 0
    await p.setRequestInterception(true)
    p.on('request', r => {
      if (r.isInterceptResolutionHandled()) return
      const u = new URL(r.url())
      if (r.method() === 'GET' && u.pathname === `${PREFIX}/api/me` && limited < 2) {
        limited += 1
        return r.respond({
          status: 429,
          headers: { 'Retry-After': '3' },
          contentType: 'application/json',
          body: JSON.stringify({ error: { code: 'RATE_LIMITED', detail: 'Too many requests — wait a moment.', retry_after: 3 } }),
        })
      }
      return r.continue()
    })
    await p.goto(APP, { waitUntil: 'load' })
    await step(`${vp}: the "Too many requests" screen`, p.waitForFunction(t => document.body.innerText.includes(t), {}, T('boot_rate_limited.title')))
    const state = await p.evaluate(() => ({
      text: document.body.innerText,
      passwordField: !!document.querySelector('input[type=password]'),
      toasts: [...document.querySelectorAll('.sh-toast-message')].map(e => e.textContent),
      scrollsSideways: document.documentElement.scrollWidth > document.documentElement.clientWidth,
    }))
    await p.screenshot({ path: path.join(SHOTS, `ingress-429-rate-limited-${vp}.png`) })
    if (!/\d+\s?s…/.test(state.text)) problems.push(`${vp}: no countdown on the rate-limited screen`)
    if (state.text.includes(T('ingress_failed.title'))) problems.push(`${vp}: IngressAuthFailed shown for a 429`)
    if (state.passwordField) problems.push(`${vp}: a password field is shown for a 429`)
    if (state.toasts.length) problems.push(`${vp}: toast(s) shown for a 429: ${state.toasts.join(' | ')}`)
    if (state.scrollsSideways) problems.push(`${vp}: the rate-limited screen scrolls sideways`)
    // It retries on its own (Retry-After 3 s, twice) and lands in the app.
    await step(`${vp}: the app after the automatic retry`, p.waitForSelector('#main', { timeout: 20_000 }))
    if (limited !== 2) problems.push(`${vp}: expected 2 rate-limited probes, saw ${limited}`)
    const after = await p.evaluate(() => [...document.querySelectorAll('.sh-toast-message')].map(e => e.textContent))
    if (after.length) problems.push(`${vp}: toast(s) after the retry: ${after.join(' | ')}`)
    states[vp] = { limited, toasts: state.toasts }
    await ctx.close()
  }
  activePage = page
  return { problems, states }
})

// 7. No ingress user (Supervisor sent no X-Remote-User-*): the cold-start
//    /api/me 401s → IngressAuthFailed, never a password form or a
//    "Session expired" toast (there was no token to expire).
await check('ingress-401-auth-failed', async () => {
  await proxyCtl('/_proxy/user?name=none')
  try {
    const { ctx, page: p } = await newPage('desktop')
    await p.goto(APP, { waitUntil: 'load' })
    await step('IngressAuthFailed screen', p.waitForFunction(t => document.body.innerText.includes(t), {}, T('ingress_failed.title')))
    await networkIdle(p)
    const state = await p.evaluate(() => ({
      passwordField: !!document.querySelector('input[type=password]'),
      toasts: [...document.querySelectorAll('.sh-toast-message')].map(e => e.textContent),
    }))
    await p.screenshot({ path: path.join(SHOTS, 'ingress-auth-failed.png') })
    await ctx.close()
    activePage = page
    const problems = []
    if (state.passwordField) problems.push('a password field is shown — haos must never ask for one')
    if (state.toasts.length) problems.push(`toast(s) shown on an ingress 401: ${state.toasts.join(' | ')}`)
    return { problems, ...state }
  } finally {
    await proxyCtl('/_proxy/user?name=alice')
  }
})

await mainCtx.close()
await browser.close()

// 8. Request audit over everything the browser sent in every check.
await check('request-audit', async () => {
  const proxyLog = await proxyCtl('/_proxy/log')
  const http = browserRequests.filter(r => /^(https?|wss?):/.test(r.url))
  const outside = http.filter(r => new URL(r.url).origin === PROXY && !underPrefix(new URL(r.url).pathname) && !/^\/frame(\/|$)/.test(new URL(r.url).pathname))
  const foreign = http.filter(r => new URL(r.url).origin !== PROXY)
  const withAuth = http.filter(r => r.authorization)
  const violations = proxyLog.filter(e => e.violation)
  const serverErrors = proxyLog.filter(e => e.status >= 500)
  const problems = tally([
    ...violations.map(e => `proxy saw ${e.method} ${e.path} OUTSIDE ${PREFIX} (a URL that ignores <base href>)`),
    ...outside.filter(r => !violations.some(v => PROXY + v.path === r.url)).map(r => `browser requested ${r.method} ${r.url} outside the prefix`),
    ...foreign.map(r => `browser requested a foreign origin: ${r.method} ${r.url}`),
    ...withAuth.map(r => `browser sent an Authorization header (haos has no token): ${r.method} ${r.url}`),
    ...serverErrors.map(e => `${e.method} ${e.path} → ${e.status}`),
  ])
  return {
    problems,
    browserRequests: http.length,
    proxyRequests: proxyLog.length,
    proxyStatus: proxyLog.reduce((a, e) => ((a[e.status] = (a[e.status] || 0) + 1), a), {}),
    wsPaths: [...new Set(proxyLog.filter(e => e.ws).map(e => e.path.split('?')[0]))],
  }
}, { browser: false })

// 9. The backend really talked to "Home Assistant": Supervisor info, the
//    HA user list over the Core WebSocket, all with a valid token.
await check('supervisor-contract', async () => {
  const calls = await (await fetch(`${SUPERVISOR}/_log`)).json()
  const has = (kind, what) => calls.some(c => c.kind === kind && c.what === what && (c.status === 200 || c.status === 'ok'))
  const problems = []
  if (!has('supervisor', 'GET /addons/self/info')) problems.push('backend never read GET /addons/self/info')
  if (!has('ws', 'config/auth/list')) problems.push('backend never listed HA users over the Core WebSocket (config/auth/list)')
  for (const c of calls) {
    if ([401, 403, 'auth_invalid'].includes(c.status)) problems.push(`${c.kind} ${c.what} rejected the Supervisor token (${c.status})`)
  }
  return { problems, unmocked: calls.filter(c => c.unmocked), calls: calls.length }
}, { browser: false })

fs.writeFileSync(path.join(OUT, 'results.json'), JSON.stringify({ results, console: consoleLog, pageErrors }, null, 2))
fs.writeFileSync(path.join(OUT, 'requests.json'), JSON.stringify({ browser: browserRequests, proxy: await proxyCtl('/_proxy/log') }, null, 2))
process.exit(results.every(r => r.ok) ? 0 : 1)

---
name: haos-ingress-ui
description: Drives the built Social Home SPA end-to-end in headless Chrome behind a simulated Home Assistant ingress (SH_MODE=haos) — a fake HA Supervisor + Core, an ingress look-alike reverse proxy under /api/hassio_ingress/<token>/ that stamps X-Ingress-Path / X-Hass-Source / X-Remote-User-*, and the real backend — and fails if any request, WebSocket or navigation escapes the ingress prefix, the haos setup hands out a token, the live WebSocket / router / media upload / iframe embed break, or a missing ingress user shows anything but IngressAuthFailed. One `verify` command boots everything, runs every check, writes a report + screenshots and exits non-zero on failure; CI runs it on every PR (job `haos-ingress-ui`). Use for any change to SPA URLs, routing, fetch / XHR / WebSocket paths, auth or the cold-start probe, the setup wizard, iframe / embed behaviour, `<base href>` / SpaIndexView, HaIngressStrategy or the haos platform adapter.
---

# haos-ingress-ui

Under the Home Assistant App the SPA is served at
`/api/hassio_ingress/<token>/`, inside an iframe, with no bearer token —
the Supervisor's proxy adds the auth headers. Anything that resolves a URL
against the origin instead of `document.baseURI` works in standalone and
silently breaks here (#303, the `window.location.href = '/'` bounce, …).
`tsc` and Vitest can't see that; this skill can.

## When to run it

Before opening a PR that touches any of:

- a URL the SPA builds: `api.*` calls, raw `fetch` / `XMLHttpRequest`,
  `new WebSocket`, `<img src>`, `<a href>`, icon / manifest refs
  (`client/src/baseUrl.ts`, `api.ts`, `ws.ts`);
- routing and navigation: `router.ts`, `IngressLocationProvider`,
  `window.location.*`, redirects after setup / logout;
- auth: the cold-start `/api/me` probe, `isAuthed`, token handling,
  `IngressAuthFailed`, the "Session expired" toast;
- the setup wizard (`features/setup/`), the onboarding tour;
- iframe / embed behaviour;
- backend: `socialhome/routes/spa.py` (`SpaIndexView` `<base href>`),
  `socialhome/auth.py` (`HaIngressStrategy`), `socialhome/platform/`.

CI runs it on every PR anyway; running it locally first saves a round
trip and gives you the screenshots.

## Run it

From the repo root, with the project's Python (it needs the backend's
dependencies — wirehawk etc.):

```bash
python .claude/skills/haos-ingress-ui/harness.py verify --out /tmp/haos-ingress-ui
```

What `verify` does:

1. **Chrome** — `--chrome PATH`, else `$CHROME_PATH`, else
   `$PUPPETEER_EXECUTABLE_PATH`, else the first of `chromium`,
   `chromium-browser`, `google-chrome`, `google-chrome-stable`
   (`/usr/bin/chromium` in the devcontainer, the preinstalled Google
   Chrome on GitHub runners).
2. **SPA bundle** — `--build=auto` (default) reuses `socialhome/static`
   when it is newer than everything under `client/src` (+ `index.html`,
   `package.json`, lockfile, vite config) and runs `pnpm exec vite build`
   otherwise. `--build=always` / `--build=never` force it.
3. **Check deps** — `npm ci` in `checks/` when `node_modules` is missing
   or older than `package-lock.json` (puppeteer-core only; no browser
   download).
4. **Stack** — three processes on free ports (`--supervisor-port`,
   `--backend-port`, `--proxy-port` pin them; `0` = free):
   - `fake_supervisor.py` — Supervisor (`/addons/self/info`,
     `/discovery`) + Core through `/core` (REST + the WebSocket auth
     handshake, `config/auth/list` with alice = owner, bob, carol).
   - `run_backend.py` — `python -m socialhome` in `SH_MODE=haos` with a
     fresh temp data dir. Patches two things from *outside* the
     package: `HaClient`'s hard-coded `http://supervisor/core` →
     the fake, and the per-user rate limiter → off (the walk reloads
     the SPA far faster than a person would).
   - `ingress_proxy.py` — the HA Core + Supervisor ingress hop:
     `/api/hassio_ingress/<token>/<path>` → backend `/<path>`, with
     `X-Hass-Source: core.ingress`, `X-Ingress-Path`,
     `X-Remote-User-Id/-Name/-Display-Name` (client copies stripped),
     `X-Forwarded-*`, WebSockets proxied. Anything outside the prefix is
     logged as a **violation** and answered 404.
5. **Checks** — `checks/ingress.mjs` (puppeteer-core), in order (see
   the next section).
6. **Report** — `<out>/report.md` (table + every failure's detail),
   `results.json`, `requests.json` (every browser request + the proxy
   log), `screenshots/*.png` (`FAIL-*.png` for failures), `logs/`
   (backend, proxy, supervisor). Exit 0 all green, 1 a check failed,
   2 setup failed (Chrome / build / a process didn't come up).
7. **Teardown** — every process group is killed, also on Ctrl-C /
   SIGTERM; the backend data dir is deleted (`--keep-data` keeps it).

`--only a,b` runs just those checks (the `setup-*` steps and the
`request-audit` always run). Takes ~45 s locally, a couple of minutes on
a CI runner.

To poke at the stack by hand:

```bash
python .claude/skills/haos-ingress-ui/harness.py up --out /tmp/haos-ingress-ui
# open http://127.0.0.1:<proxy>/frame  — the HA-like iframe page
# switch the signed-in HA user: http://127.0.0.1:<proxy>/_proxy/user?name=bob|carol|none
```

## The checks

| Check | Fails when |
|---|---|
| `setup-haos-flow` | the haos wizard (welcome → household name → submit) doesn't land in the app under the prefix, `POST /api/setup/haos/complete` returns a `token`, or `localStorage.sh_token` is set |
| `setup-seed-content` | seeding (posts, an image, a DM, a space, an album with a photo, a space album; bob + carol provisioned from HA) fails — setup, not a UI finding |
| `walk-routes-desktop` / `-mobile` | any route in `client/src/router.ts` (params filled from the seed; unfillable ones listed in the report) loaded cold at 1280×720 / 390×844: `document.baseURI` or `location` leaves the prefix, IngressAuthFailed or the error boundary shows, `#main` is missing, or the page throws |
| `ws-under-prefix-and-live` | the WebSocket doesn't open at `<prefix>/api/ws` through the proxy, or bob's new post doesn't appear live on alice's feed |
| `ws-nested-route-cold-load` | a cold load of `<prefix>/dms/<id>` hands `new WebSocket` a relative URL (Firefox resolves it against the page, `<prefix>/dms/api/ws`, ignoring `<base href>` — Chrome doesn't, so the raw constructor argument is asserted), the socket opens outside `<prefix>/api/ws`, or bob's DM doesn't appear live |
| `router-keeps-prefix` | in-app link clicks, reload, back, back, forward don't land on `<prefix>/spaces`, `/calendar`, `/calendar`, `/spaces`, `/`, `/spaces`; then the Momentum tab links `/momentum` → `/momentum/yours` and Back to `/momentum` |
| `notifications-bell` | on a phone the bottom bar still has a Notifications tab, or the top-bar bell isn't a link to `<prefix>/notifications` (or isn't `aria-current="page"` there); on desktop the bell's panel has no "See all notifications" link to `<prefix>/notifications` |
| `media-load-and-upload` | feed images aren't loaded from under the prefix, or the gallery's raw-XHR upload posts elsewhere / fails — from an album and from the album list's upload sheet (its `default-album` call included) |
| `event-cover-whole-picture` | a calendar cover sent without a type or name (a phone picker) is stored unconverted instead of as `.webp`; the event card crops a portrait cover instead of showing the whole picture; the page scrolls sideways; or the new-event form's empty cover picker is not one small button (36–52 px) |
| `event-delete-removes-card` | deleting an announced space event leaves its feed card in an open feed (desktop + mobile, no reload) or after a reload |
| `event-ics-download` | "Add to my calendar" on a feed event card does not save the `.ics` through the api client: the request leaves the prefix, answers anything but 200, carries no attachment name, the click navigates the page (a bare link got 401 in standalone / ha), or Chrome does not save the file as `<event title>.ics` |
| `ha-android-app-picker` | posing as the HA Android app before 2026.11.1, the real "+ Upload" tap opens a multi-pick chooser (that app drops multi-picks — "pick photos → nothing happens", home-assistant/android#7548), the picked photo doesn't go up, or a Highlights composer picker is multi-pick; as 2026.11.1 the chooser isn't multi-pick |
| `gallery-addresses` | the album card or a photo tile isn't a link to `<prefix>/gallery/albums/<album>[/<photo>]`, a click doesn't land there, a reload of the photo's address doesn't reopen the viewer (photo loaded under the prefix), or Esc / Back don't step to the album and `<prefix>/gallery`; selecting a tile follows its link or the selection's Download (`POST api/gallery/download`) leaves the prefix / fails, or the selection's Share (`GET api/gallery/share/targets`, `POST api/gallery/share` to the feed) leaves the prefix, fails or navigates; the albums' ⋯ → Trash doesn't land on `<prefix>/gallery/trash` or Back doesn't return; the viewer's ♡ `PUT api/gallery/items/<id>/favourite` leaves the prefix or fails; the ♥ Favourites chip doesn't land on `<prefix>/gallery/favourites`, its tile isn't a link to `<prefix>/gallery/favourites/<photo>`, or Esc / Back don't step out; typing in the gallery search field doesn't land on `<prefix>/gallery/search?q=`, its `GET api/gallery/search` leaves the prefix or fails, a result isn't a link to `<prefix>/gallery/search/<photo>?q=`, or Esc / Back don't step out (the walk also loads an album, a photo, a space album and the trash cold) |
| `iframe-embed` | the app doesn't boot inside the HA-like iframe, or in-iframe navigation moves the top frame |
| `iframe-deep-link` | a Companion push tap (`/frame/<encoded link>`, the fake panel standing in for HA's `/<app slug>` — iframe always at the ingress root, route tail posted as `home-assistant/properties` like `ha-panel-app.ts`) doesn't land on `<prefix>/post/<id>?comment=<id>`; a re-sent route (resize) pulls the app back; a warm tap (HA route change) doesn't move it to `/calendar`; a hostile tail (`//evil.example`) moves it; or the top frame navigates |
| `app-frame` | a Social Home App (`ingress-probe`, installed from the fake supervisor's `/_apps/catalog.json` — no network) opened from the Apps page at 1280×720 / 390×844: its sandboxed frame loads outside the prefix, its bridge request isn't answered (the host never shows the frame), the frame doesn't reach the window bottom / the phone's tab bar or the page scrolls around it, or the host's Back doesn't return to `<prefix>/apps` |
| `app-about` | an app's detail page (`<prefix>/apps/<id>/about`, from the app's name on the Apps page) at 1280×720 / 390×844: the name links outside the prefix, the page doesn't show what the app can do, it launches the app, or its back link doesn't return to `<prefix>/apps` |
| `app-play-launch` | "Play opens the game you were invited to" (D12): Bob invites Alice twice in `ingress-probe`; on Notifications at 1280×720 / 390×844 her Needs you **Play** isn't `<prefix>/apps/ingress-probe?session=<sid>`, the `…/sessions/<sid>/accept` POST leaves the prefix or fails, the app doesn't print that launch context (`launch <sid> invite`), the played invite still waits or the other one left Needs you — or opening the app without Play takes any invite out of Needs you |
| `app-invite-sheet` | "Invites go through Social Home" (D3): Alice's `ingress-probe` asks for the invite sheet (`people.pick`) at 1280×720 / 390×844; the sheet's `…/invitable` GET or Send's `…/sessions` POST leaves the prefix or fails, the sheet renders inside the app frame, or the app doesn't get the picked person's session back |
| `space-games` | "Games in a space" (group play, v_77): Alice allows `table-probe` (a group game from the fake catalog) in her space and opens a game; at 1280×720 / 390×844 the feed's "Open games" strip doesn't show, its game link isn't `<prefix>/apps/table-probe/tables/<sid>` or "All games" isn't `<prefix>/spaces/<id>/games`, the Games section / Start-a-game sheet don't open, or Settings › Games allowed here doesn't save its switch with a `PUT …/games/allowed` under the prefix |
| `app-group-lobby` | A group game (v_76): Bob opens one in `ingress-probe` for Alice at 1280×720 / 390×844; her Needs you's Join isn't `<prefix>/apps/<id>/tables/<sid>`, its `…/groups/<sid>/join` POST leaves the prefix or fails, the click doesn't land on the Who's-in page under the prefix, its "Open" link leaves the prefix, or a cold load of that page doesn't render it |
| `ingress-429-rate-limited` | at 1280×720 / 390×844, with the first two cold-start `/api/me` probes answered 429 (`Retry-After: 3`, by request interception): the SPA shows anything but "Too many requests" with a countdown — a blank page, IngressAuthFailed, a password field, a toast, a sideways scroll — or doesn't land in the app (`#main`) on its own after the retries |
| `ingress-401-auth-failed` | with no `X-Remote-User-*` the SPA shows anything but IngressAuthFailed: a password field, or any toast (there was no session to expire) |
| `request-audit` | over the whole run: any request outside the prefix, any foreign origin, any `Authorization` header, any 5xx through the proxy |
| `supervisor-contract` | the backend never read `/addons/self/info` or listed HA users over the Core WebSocket, or the fake rejected its Supervisor token |

Every wait is a wait-for-condition with a timeout — no fixed sleeps, no
retries. "Network idle" is computed from raw CDP events for the current
document only (see the comment in `newPage`): puppeteer's own
`waitForNetworkIdle` hangs forever on a fetch Chrome cancelled with the
old document during the post-setup reload.

## Reading a failure

Start with the first `FAIL` in the console or `report.md`.

- **"N request(s) escaped the ingress prefix during this check: GET
  /api/…"** — the root cause in almost every case. Some code built an
  origin-relative URL. Find it (`grep -rn "'/api/<path>" client/src`) and
  route it through the `api` client / `addBase()` / `basePath`
  (CLAUDE.md, "Frontend (SPA) & ingress"). Follow-on timeouts in the same
  run ("the SPA to paint a screen …") are usually the same bug: the app
  can't boot when `/api/instance/config` 404s.
- **"location left the prefix → /"** — a `window.location.href = '/…'`
  or `.assign` / `.replace` with an absolute path. Use `basePath` /
  `addBase`.
- **"… returned a token"** / **"localStorage sh_token"** — a haos
  endpoint or the SPA started carrying a bearer token; haos returns
  `{username}` only.
- **"IngressAuthFailed shown"** on a route — ingress auth got lost: the
  backend didn't accept the headers (`HaIngressStrategy`, middleware
  order) or the user isn't provisioned.
- **"the network to go idle … still in flight: <url>"** — that request
  never finished; check `logs/proxy.log` / `logs/backend.log` for it.
- **`supervisor-contract`** — the backend changed which HA endpoints it
  calls. If it's a new, *real* HA endpoint, teach `fake_supervisor.py`
  (cite the HA source you verified the shape against — never guess);
  `unmocked` calls are listed in the report.
- **Setup failed (exit 2)** — read `logs/<process>.log`; a backend that
  doesn't come up in 90 s usually means a startup exception.

The screenshots (`walk-<viewport>-<route>.png`, `FAIL-<check>.png`) show
what the page looked like; on CI they're in the `haos-ingress-ui-report`
artifact of the run.

## Adding a check

1. Add a `await check('<name>', async () => { … return { problems } })`
   block to `checks/ingress.mjs`. Push human-readable strings onto
   `problems` (empty = pass) or throw; wrap waits in
   `step('<what you wait for>', …)` so a timeout names the condition.
2. Use `newPage('desktop' | 'mobile')` for a fresh context (it records
   every request for the audit), `settled(page)` after a navigation,
   `asUser(user, method, path, { json })` to seed through the backend,
   `proxyCtl('/_proxy/user?name=…')` to switch the HA user — and restore
   `alice` in a `finally`.
3. UI copy comes from `T('<i18n key>')` (the English catalogue), never a
   hard-coded string.
4. Wait on conditions (`page.waitForFunction`, `waitFor(desc, fn)`),
   never on time.
5. Add a row to the table above and run `verify` a few times in a row
   to be sure it's deterministic.

## Fidelity — what the fakes are verified against

The fakes copy HA's real contracts; the citations are in each file's
docstring:

- `homeassistant/components/hassio/ingress.py` (core `dev` @ 5dacceaa) —
  `_init_header`: `X-Hass-Source`, `X-Ingress-Path`, `X-Forwarded-*`,
  dropped request headers; WebSocket forwarding.
- `supervisor/api/ingress.py` (supervisor `main` @ 143aa6e6) —
  `_init_header`: `X-Remote-User-Id/-Name/-Display-Name`, client copies
  stripped; upstream URL `http://<ip>:<ingress_port>/<path>`.
- `supervisor/api/proxy.py` — the Core WebSocket auth handshake the
  Supervisor answers itself; `supervisor/api/middleware/security.py` —
  401 / 403 on a missing / unknown token; `supervisor/api/apps.py` +
  `discovery.py` — response shapes.
- `homeassistant/components/config/auth.py` `_user_info` — the
  `config/auth/list` row; `websocket_api/messages.py` — result / error
  frames (an unknown command gets `unknown_command`, like real Core).

Not emulated: the Supervisor's `ingress_session` cookie (the user is
whoever `/_proxy/user` selects) and Core's response compression.

// Import token from its own module (NOT '@/store/auth') so api.ts has no
// static dependency on auth.ts — breaks the api↔auth import cycle.
import { signal } from '@preact/signals'
import { token } from '@/store/token'
import { showToast } from '@/components/Toast'
import { apiErrorMessage, type ApiErrorBody } from '@/apiErrors'
import { t } from '@/i18n/i18n'

// Logout handler, registered by store/auth at module load. Lets the 401 path
// clear the session without importing '@/store/auth' (which would re-form the
// api↔auth cycle, since auth imports api).
let _onUnauthorized: (() => void) | null = null
export function setUnauthorizedHandler(fn: () => void): void {
  _onUnauthorized = fn
}

// Strip the leading ``/`` from a caller-supplied path so ``fetch``
// resolves it against ``document.baseURI`` (which the backend sets to
// the HA Supervisor ingress prefix when behind ingress, ``/``
// otherwise). An absolute ``/api/me`` would resolve against the
// document origin, bypassing ``<base href>`` and 404ing under ingress.
//
// Raw ``fetch`` / ``XMLHttpRequest`` sites outside this client (the
// gallery upload XHR, the shared ``UploadProgress`` helper) do the
// same thing inline — they just pass a relative URL with no leading
// slash. Either form works; the difference is whose code is doing the
// trim. See #303.
const _rel = (p: string): string => p.replace(/^\/+/, '')

/**
 * Read a fetch ``Response`` body as JSON when there is one, ``null``
 * otherwise. Specifically: 204 (No Content) and empty-body 200s.
 *
 * Why the gymnastics: ``res.json()`` on an empty body throws. Chrome
 * says ``"Unexpected end of JSON input"`` and we'd swallow that in
 * a generic ``catch`` upstream. Safari (mobile + desktop, both
 * WebKit) throws ``"The string did not match the expected pattern."``
 * — a stringly-typed error from ``JSON.parse('')`` that has no
 * obvious referent. That's the error a real user saw when clicking
 * Accept on a pending cross-household invite, because the
 * ``/api/remote_invites/{token}/accept`` endpoint returns 204 by
 * design (no payload to return; the accept just records state and
 * fans a federation event).
 *
 * Branch on ``status === 204`` first, then on ``content-length: 0``,
 * because Safari throws even before sniffing the body shape — we
 * have to *avoid* calling ``json()``, not catch its rejection.
 */
async function _parseJsonOrNull<T>(res: Response): Promise<T> {
  if (res.status === 204) return null as T
  const len = res.headers.get('content-length')
  if (len === '0') return null as T
  return res.json() as Promise<T>
}

/** Default and ceiling for the wait before a rate-limited GET's retry. */
const RETRY_DEFAULT_MS = 2_000
const RETRY_MAX_MS = 30_000

/** How long a 429 asks us to wait: ``Retry-After`` in seconds (an HTTP
 *  date too), capped at 30 s; ~2 s when the header is missing or odd. */
function retryAfterMs(res: Response): number {
  const raw = res.headers?.get?.('retry-after')?.trim()
  if (!raw) return RETRY_DEFAULT_MS
  let ms = /^\d+$/.test(raw) ? Number(raw) * 1000 : Date.parse(raw) - Date.now()
  if (!Number.isFinite(ms) || ms < 0) ms = RETRY_DEFAULT_MS
  return Math.min(ms, RETRY_MAX_MS)
}

/** When a read the app cannot start without (:meth:`ApiClient.getPatiently`)
 *  next tries again after a 429 (epoch ms), or ``null`` when none is
 *  waiting. The App shell shows "Too many requests, trying again in N s"
 *  from it instead of a blank page or the login form. */
export const rateLimitedUntil = signal<number | null>(null)

/** The ``error`` object of a canonical ``{"error": {"code", "detail"}}``
 *  body, or ``null`` when the body is missing / not JSON / another shape
 *  (proxy errors, upstream 502s). Never throws. */
async function _parseErrorBody(
  res: Response,
): Promise<ApiErrorBody | null> {
  try {
    const body = await res.json() as { error?: unknown }
    if (body && typeof body === 'object'
        && body.error && typeof body.error === 'object') {
      return body.error as ApiErrorBody
    }
  } catch {
    // Non-JSON body.
  }
  return null
}

/**
 * Error thrown by ``ApiClient`` for non-2xx responses.
 *
 * Carries the HTTP status code (``e.status === 501`` to detect a
 * not-implemented endpoint, ``=== 404`` for missing data, etc.) and
 * — when the response body matches the canonical
 * ``{"error": {"code", "detail"}}`` shape from
 * :func:`socialhome.security.error_response` — the parsed ``code`` +
 * ``detail`` fields so call sites can branch on the machine-readable
 * code while showing the human-readable detail to the user.
 *
 * ``message`` is the user-facing text in the user's language
 * (``apiErrorMessage``): the translated ``error.<code>`` line for a known
 * code, a per-status line for a generic answer, else the server's
 * ``detail`` — so the common ``showToast(err.message)`` needs no mapping
 * of its own. ``detail`` stays the server's (English) string.
 */
export class ApiError extends Error {
  /** Machine-readable code from ``{"error": {"code": ...}}`` (e.g.
   *  ``"UNPROCESSABLE"``, ``"NOT_IMPLEMENTED"``). ``null`` if the
   *  response body wasn't in the canonical shape. */
  public readonly code: string | null
  /** The server's (English) ``detail``. ``null`` if the body had none.
   *  Show ``message`` to users, not this. */
  public readonly detail: string | null
  /** Every other field of the ``error`` object — the machine-readable
   *  hints ``error_response(extra=…)`` merges in (``count``,
   *  ``current_version``, ``section``…). ``{}`` when there are none. */
  public readonly extra: Readonly<Record<string, unknown>>

  constructor(
    public readonly status: number,
    public readonly path: string,
    parsed?: ApiErrorBody | null,
    /** The user-facing line, when the client knows better than the body
     *  (a read still rate-limited after its retry). */
    message?: string,
  ) {
    const code = typeof parsed?.code === 'string' ? parsed.code : null
    const detail = typeof parsed?.detail === 'string' ? parsed.detail : null
    // Call sites show ``err.message`` (toasts, status banners) — make it
    // the translated, user-facing line.
    super(message ?? apiErrorMessage(status, path, parsed ?? null))
    this.name = 'ApiError'
    this.code = code
    this.detail = detail
    this.extra = Object.fromEntries(
      Object.entries(parsed ?? {}).filter(([k]) => k !== 'code' && k !== 'detail'),
    )
  }
}

/** The file name in a ``Content-Disposition`` header: the RFC 5987
 *  ``filename*=UTF-8''…`` form first ("Sommer 2026 – 2026-07-12.webp"),
 *  else the plain ``filename="…"``; ``null`` when there is none. */
export function dispositionName(header: string | null): string | null {
  if (!header) return null
  // Parameter by parameter (RFC 6266): a quoted value is one token, so a
  // ``filename*=`` written INSIDE a quoted name (a remote member's event
  // title) is never read as a parameter.
  const params = new Map<string, string>()
  const re = /;\s*([^\s=;]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]*))/g
  for (let m = re.exec(header); m; m = re.exec(header)) {
    // An unterminated quote: everything after it is that one value — stop
    // rather than read a ``filename*=`` out of it.
    if (m[2] === undefined && m[3].trimStart().startsWith('"')) break
    const key = m[1].toLowerCase()
    if (!params.has(key)) {
      params.set(key, m[2] !== undefined ? m[2].replace(/\\(.)/g, '$1') : m[3].trim())
    }
  }
  const star = /^UTF-8''(.+)$/i.exec(params.get('filename*') ?? '')
  if (star) {
    try { return decodeURIComponent(star[1]) } catch { /* fall through */ }
  }
  const plain = params.get('filename')
  return plain ? plain : null
}

/** Per-request options shared by the JSON verbs. */
export interface RequestOptions {
  /** ``fetch``'s ``keepalive``: the request outlives the page — for the
   *  best-effort flush on ``pagehide`` / tab hidden (``sendBeacon``
   *  can't carry the ``Authorization`` header). */
  keepalive?: boolean
}

function extra(opts?: RequestOptions): RequestInit {
  return opts?.keepalive ? { keepalive: true } : {}
}

class ApiClient {
  private headers(): HeadersInit {
    return {
      'Content-Type': 'application/json',
      ...(token.value ? { Authorization: `Bearer ${token.value}` } : {}),
    }
  }

  /** Centralised handler for ``fetch`` responses. Surface a "Session
   *  expired" toast before logging the user out so the page doesn't
   *  silently wipe to the login form. Same path applies to every
   *  verb (GET/POST/PUT/PATCH/DELETE/upload) so an expired token is
   *  handled identically no matter which method tripped the 401.
   *
   *  A 401 with **no token attached** is a different beast: it
   *  usually means an ingress-mode cold-start probe (haos) couldn't
   *  authenticate via the Supervisor headers. The App shell renders
   *  a dedicated "Ingress auth failed" page for that — we stay quiet
   *  here so the user doesn't see a misleading "Session expired"
   *  toast for a session that never existed. */
  private async _handle(res: Response, path: string): Promise<Response> {
    if (res.status === 401) {
      if (token.value !== null && !ApiClient._loggingOut) {
        ApiClient._loggingOut = true
        showToast(t('api.session_expired'), 'info')
        // Call the registered logout (auth registers it at module load) rather
        // than importing '@/store/auth' here — that import would re-form the
        // api↔auth cycle (auth already imports api). DI keeps the graph acyclic.
        _onUnauthorized?.()
      }
      // A real ``ApiError`` carrying the status + parsed code, so callers
      // can branch on ``err.status === 401`` (the login form shows its
      // translated "invalid credentials" copy) — a bare ``Error`` here
      // lost the status and leaked the English "Unauthorized" text.
      throw new ApiError(401, path, await _parseErrorBody(res))
    }
    if (!res.ok) {
      // ``ApiError`` turns the canonical ``{"error": {"code", "detail"}}``
      // body into the translated message (``apiErrors.ts``); a body-less
      // / non-JSON answer (proxy errors, upstream 502s) still gets a
      // per-status line.
      throw new ApiError(res.status, path, await _parseErrorBody(res))
    }
    return res
  }

  /** Latched flag so a burst of failed calls during logout doesn't
   *  fan out into a stack of "Session expired" toasts. Reset on the
   *  next successful auth (handled by the auth store on token set). */
  private static _loggingOut = false
  static resetLoggedOut(): void { ApiClient._loggingOut = false }

  /** A read that answered 429 waits ``Retry-After`` (else ~2 s, at most
   *  30 s) and tries once more — a busy page (a feed of listings, a home
   *  page on a lively chat) gets its data a moment late instead of an
   *  error. Only a GET, and only once: a write is never repeated behind
   *  the user's back, and a second 429 says so plainly. */
  /**
   *  Identical GETs in flight at the same time share one request: a page
   *  whose parts each ask for the same list (a space's members, the
   *  viewer's preferences at boot) costs one read. Keyed by URL + the
   *  bearer token; the entry goes when the request settles — nothing is
   *  cached. When a request was shared, every caller gets its own deep
   *  copy, so one caller mutating its result never reaches another. A
   *  caller joining during the 429 wait shares the one retry. */
  get<T = any>(path: string, params?: Record<string, string>): Promise<T> {
    const url = params ? `${path}?${new URLSearchParams(params)}` : path
    const key = `${token.value ?? ''}\n${url}`
    const pending = ApiClient._inflight.get(key)
    if (pending) {
      pending.shared = true
      return pending.req.then(body => structuredClone(body) as T)
    }
    const entry = { req: this._get<T>(path, url) as Promise<unknown>, shared: false }
    ApiClient._inflight.set(key, entry)
    // Registered first, so it runs before any caller's continuation: once
    // a caller sees the result nobody can join any more, and ``shared``
    // is final.
    const clear = () => {
      if (ApiClient._inflight.get(key) === entry) ApiClient._inflight.delete(key)
    }
    entry.req.then(clear, clear)
    return entry.req.then(body => (entry.shared ? structuredClone(body) : body) as T)
  }

  private static _inflight = new Map<string, { req: Promise<unknown>; shared: boolean }>()

  private async _get<T>(path: string, url: string): Promise<T> {
    let raw = await fetch(_rel(url), { headers: this.headers() })
    if (raw.status === 429) {
      await new Promise(resolve => setTimeout(resolve, retryAfterMs(raw)))
      raw = await fetch(_rel(url), { headers: this.headers() })
      if (raw.status === 429) {
        throw new ApiError(429, path, await _parseErrorBody(raw), t('error.rate_limited_read'))
      }
    }
    const res = await this._handle(raw, path)
    return res.json()
  }

  /** A GET the app cannot start without (the cold-start ``/api/me`` probe,
   *  the instance config): every 429 is waited out — ``Retry-After``, else
   *  ~2 s, at most 30 s — and asked again until it gets another answer,
   *  which it returns or throws like :meth:`get`. Unlike :meth:`get` the
   *  wait is never silent: :data:`rateLimitedUntil` holds the next try
   *  from the first 429, so the shell can say so. A 429 is not "signed
   *  out": giving up on it painted the login form, and the silent retry
   *  before that a blank page. */
  async getPatiently<T = any>(path: string): Promise<T> {
    try {
      for (;;) {
        const raw = await fetch(_rel(path), { headers: this.headers() })
        if (raw.status !== 429) return (await this._handle(raw, path)).json()
        const ms = retryAfterMs(raw)
        rateLimitedUntil.value = Date.now() + ms
        await new Promise(resolve => setTimeout(resolve, ms))
      }
    } finally {
      rateLimitedUntil.value = null
    }
  }

  async post<T = any>(path: string, body?: unknown, opts?: RequestOptions): Promise<T> {
    const res = await this._handle(
      await fetch(_rel(path), {
        ...extra(opts),
        method: 'POST', headers: this.headers(),
        body: body !== undefined ? JSON.stringify(body) : undefined,
      }),
      path,
    )
    return _parseJsonOrNull<T>(res)
  }

  async put<T = any>(path: string, body?: unknown, opts?: RequestOptions): Promise<T> {
    const res = await this._handle(
      await fetch(_rel(path), {
        ...extra(opts),
        method: 'PUT', headers: this.headers(),
        body: body !== undefined ? JSON.stringify(body) : undefined,
      }),
      path,
    )
    return _parseJsonOrNull<T>(res)
  }

  async patch<T = any>(path: string, body?: unknown, opts?: RequestOptions): Promise<T> {
    const res = await this._handle(
      await fetch(_rel(path), {
        ...extra(opts),
        method: 'PATCH', headers: this.headers(),
        body: body !== undefined ? JSON.stringify(body) : undefined,
      }),
      path,
    )
    return _parseJsonOrNull<T>(res)
  }

  /** Resolves to the parsed JSON body when the response is JSON (the
   *  timetable routes answer a DELETE with the updated resource),
   *  ``null`` otherwise — callers that don't care simply ignore it. */
  async delete<T = void>(path: string, opts?: RequestOptions): Promise<T> {
    const res = await this._handle(
      await fetch(_rel(path), { ...extra(opts), method: 'DELETE', headers: this.headers() }),
      path,
    )
    // Only a JSON response is parsed (older DELETE routes answer with
    // an empty / plain body); a malformed JSON body still rejects.
    if (!(res.headers.get('content-type') ?? '').includes('json')) return null as T
    return _parseJsonOrNull<T>(res)
  }

  /** POST a raw (non-JSON) body with an explicit ``Content-Type`` — an
   *  ``.ics`` file as ``text/calendar``, an image as ``image/jpeg``.
   *  Same base-relative URL + 401 handling as every other verb, so a
   *  file upload never needs a hand-rolled ``fetch``. */
  async postRaw<T = any>(path: string, body: BodyInit, contentType: string): Promise<T> {
    const res = await this._handle(
      await fetch(_rel(path), {
        method: 'POST',
        headers: {
          'Content-Type': contentType,
          ...(token.value ? { Authorization: `Bearer ${token.value}` } : {}),
        },
        body,
      }),
      path,
    )
    return _parseJsonOrNull<T>(res)
  }

  /** Fetch a file the server hands out as an attachment — GET, or POST
   *  with a JSON ``body`` — as a ``Blob`` plus the file name from its
   *  ``Content-Disposition`` (the UTF-8 ``filename*`` when there is one).
   *  Same auth and errors as every other verb: ingress headers or the
   *  bearer token, never a token in the URL. */
  async download(path: string, body?: unknown): Promise<{ blob: Blob; filename: string | null }> {
    const res = await this._handle(
      await fetch(_rel(path), body === undefined
        ? { headers: this.headers() }
        : { method: 'POST', headers: this.headers(), body: JSON.stringify(body) }),
      path,
    )
    return { blob: await res.blob(), filename: dispositionName(res.headers.get('content-disposition')) }
  }

  async upload<T = any>(path: string, body: FormData): Promise<T> {
    const headers: HeadersInit = token.value
      ? { Authorization: `Bearer ${token.value}` }
      : {}
    const res = await this._handle(
      await fetch(_rel(path), {
        method: 'POST',
        headers,
        body,
      }),
      path,
    )
    return res.json()
  }
}

export const api = new ApiClient()
export const _resetApiLoggedOut = ApiClient.resetLoggedOut

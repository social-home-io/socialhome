/**
 * Save a file the server hands out to someone signed in.
 *
 * A plain ``<a href="api/…" download>`` is a navigation: the browser sends
 * no ``Authorization`` header with it, so standalone and ha answer 401
 * (only haos worked, because the Supervisor adds the ingress headers to
 * every request). Fetch it through the ``api`` client instead — bearer
 * token or ingress, the same base-relative URL as every other call — and
 * hand the Blob to the browser.
 */
import { api } from '@/api'

/** The longest name a saved file gets (the server caps titles at 80). */
const MAX_NAME_CHARS = 120

/** *name* made safe to save: no path separator, control character or
 *  bidi override (a remote title could flip ``exe.ics`` into ``sci.exe``)
 *  — joiners stay, so "👨‍👩‍👧" and Persian words keep their shape. Windows'
 *  reserved names (``CON.ics``) are renamed by the browser itself. */
export function safeFileName(name: string): string {
  const cleaned = name.replace(
    // eslint-disable-next-line no-control-regex
    /[\u0000-\u001f\u007f/\\:*?"<>|\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]+/g,
    ' ',
  )
  const trim = (s: string) => s.replace(/\s+/g, ' ').replace(/^[\s.]+|[\s.]+$/g, '')
  const whole = trim(cleaned)
  if (whole.length <= MAX_NAME_CHARS) return whole
  const ext = /\.[A-Za-z0-9]{1,8}$/.exec(whole)?.[0] ?? ''
  return trim(whole.slice(0, MAX_NAME_CHARS - ext.length)) + ext
}

/** Hand a blob to the browser as a saved file. */
export function saveBlob(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = safeFileName(name) || 'download'
  a.rel = 'noopener'
  document.body.appendChild(a)
  a.click()
  a.remove()
  // Give the browser a moment to start the download before freeing it.
  setTimeout(() => URL.revokeObjectURL(url), 30_000)
}

/** Fetch ``path`` with the caller's auth and save it under the name the
 *  server gives (``Content-Disposition``), else ``fallbackName`` — always
 *  with ``fallbackName``'s extension, so a server-side name chosen by
 *  someone else can't change the file type. Rejects like any api call
 *  (the caller shows the error). */
export async function downloadFile(path: string, fallbackName: string): Promise<void> {
  const { blob, filename } = await api.download(path)
  const ext = /\.[A-Za-z0-9]+$/.exec(fallbackName)?.[0] ?? ''
  const name = filename ? safeFileName(filename) : ''
  saveBlob(blob, name && name.toLowerCase().endsWith(ext.toLowerCase()) ? name : fallbackName)
}

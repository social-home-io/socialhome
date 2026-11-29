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

/** Hand a blob to the browser as a saved file. */
export function saveBlob(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.rel = 'noopener'
  document.body.appendChild(a)
  a.click()
  a.remove()
  // Give the browser a moment to start the download before freeing it.
  setTimeout(() => URL.revokeObjectURL(url), 30_000)
}

/** Fetch ``path`` with the caller's auth and save it under the name the
 *  server gives (``Content-Disposition``), else ``fallbackName``. Rejects
 *  like any api call (the caller shows the error). */
export async function downloadFile(path: string, fallbackName: string): Promise<void> {
  const { blob, filename } = await api.download(path)
  saveBlob(blob, filename ?? fallbackName)
}

import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const { apiMock } = vi.hoisted(() => ({ apiMock: { download: vi.fn() } }))
vi.mock('@/api', () => ({ api: apiMock }))

import { downloadFile, safeFileName, saveBlob } from './download'

let clicked: HTMLAnchorElement[] = []

beforeEach(() => {
  apiMock.download.mockReset()
  clicked = []
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    clicked.push(this)
  })
  URL.createObjectURL = vi.fn(() => 'blob:fake')
  URL.revokeObjectURL = vi.fn()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('saveBlob', () => {
  it('hands the blob to the browser as a saved file and leaves no link behind', () => {
    saveBlob(new Blob(['x']), 'a.ics')
    expect(clicked).toHaveLength(1)
    expect(clicked[0].download).toBe('a.ics')
    expect(clicked[0].href).toBe('blob:fake')
    expect(document.querySelector('a[download]')).toBeNull()
  })
})

describe('safeFileName', () => {
  it('drops path, control and bidi characters', () => {
    expect(safeFileName('../../etc/passwd')).toBe('etc passwd')
    expect(safeFileName('a\u202Esci.exe')).toBe('a sci.exe')
    expect(safeFileName('x\r\ny\t.ics')).toBe('x y .ics')
    expect(safeFileName('Café à Zürich.ics')).toBe('Café à Zürich.ics')
    // Joiners are not bidi controls: family emoji and Persian stay whole.
    expect(safeFileName('👨\u200d👩\u200d👧 Familie.zip')).toBe('👨\u200d👩\u200d👧 Familie.zip')
    expect(safeFileName('می\u200cخواهم.ics')).toBe('می\u200cخواهم.ics')
    // A very long name is cut, keeping its type.
    const long = safeFileName('x'.repeat(5000) + '.ics')
    expect(long.length).toBe(120)
    expect(long.endsWith('.ics')).toBe(true)
  })
})

describe('downloadFile', () => {
  it('fetches through the api client (bearer or ingress) and saves under the server name', async () => {
    const blob = new Blob(['BEGIN:VCALENDAR'])
    apiMock.download.mockResolvedValueOnce({ blob, filename: 'Picnic.ics' })
    await downloadFile('/api/calendars/events/ev-1/export.ics', 'event.ics')
    expect(apiMock.download).toHaveBeenCalledWith('/api/calendars/events/ev-1/export.ics')
    expect(clicked[0].download).toBe('Picnic.ics')
  })

  it('falls back to the given name when the server sends none', async () => {
    apiMock.download.mockResolvedValueOnce({ blob: new Blob(['x']), filename: null })
    await downloadFile('/api/x', 'event.ics')
    expect(clicked[0].download).toBe('event.ics')
  })

  it('keeps the expected type whatever name the server sends', async () => {
    for (const filename of ['pwn.html', 'run.bat', 'a\u202Esci.exe', 'x.ics.exe']) {
      apiMock.download.mockResolvedValueOnce({ blob: new Blob(['x']), filename })
      await downloadFile('/api/x', 'event.ics')
    }
    expect(clicked.map(a => a.download)).toEqual(Array(4).fill('event.ics'))
  })

  it('keeps a server name of the right type, cleaned', async () => {
    apiMock.download.mockResolvedValueOnce({ blob: new Blob(['x']), filename: '../Pic\u202Enic.ICS' })
    await downloadFile('/api/x', 'event.ics')
    expect(clicked[0].download).toBe('Pic nic.ICS')
  })

  it('saves nothing when the fetch fails (the caller shows the error)', async () => {
    apiMock.download.mockRejectedValueOnce(new Error('401'))
    await expect(downloadFile('/api/x', 'event.ics')).rejects.toThrow('401')
    expect(clicked).toHaveLength(0)
  })
})

// Guard: a plain ``<a href=…/api/…>`` download is an unauthenticated
// navigation — no bearer token goes with it, so standalone / ha answer
// 401 (only haos' ingress headers made it work). Authenticated files go
// through ``downloadFile`` (the api client + a Blob). The same goes for a
// hand-rolled ``fetch`` with its own ``Authorization`` header: the admin
// page's read a token key that never existed (``sh-token``).
const ICS_HREF = /href=.*api\/calendars?\/.*export\.ics/
const OWN_BEARER = /Authorization:\s*`Bearer/
const TOKEN_READ = /localStorage\.getItem\(\s*['"]sh[-_]token/

describe('no SPA code downloads an API file without the api client', () => {
  const root = join(__dirname, '..')
  const files: string[] = []
  const walk = (dir: string) => {
    for (const name of readdirSync(dir)) {
      const p = join(dir, name)
      if (statSync(p).isDirectory()) walk(p)
      else if (/\.tsx?$/.test(p) && !/\.test\.tsx?$/.test(p)) files.push(p)
    }
  }
  walk(root)
  // The api client and the token store are the only places that may.
  const allowed = new Set(['api.ts', 'store/token.ts', 'store/auth.ts'])

  const scan = (re: RegExp) => {
    const offenders: string[] = []
    for (const f of files) {
      const rel = relative(root, f)
      if (allowed.has(rel)) continue
      readFileSync(f, 'utf8').split('\n').forEach((line, i) => {
        if (re.test(line)) offenders.push(`${rel}:${i + 1}`)
      })
    }
    return offenders
  }

  it('catches the shapes the .ics bug had', () => {
    expect(ICS_HREF.test('href={`api/calendars/events/${eventId}/export.ics`}')).toBe(true)
    expect(ICS_HREF.test('href={addBase(`/api/calendars/events/${event.id}/export.ics`)}')).toBe(true)
    expect(ICS_HREF.test("href={'/api/calendar/' + id + '/export.ics'}")).toBe(true)
    expect(OWN_BEARER.test("Authorization: `Bearer ${localStorage.getItem('sh-token') || ''}`,")).toBe(true)
    expect(TOKEN_READ.test("localStorage.getItem('sh-token')")).toBe(true)
  })

  it('has no href to an export.ics API route', () => {
    expect(scan(ICS_HREF)).toEqual([])
  })

  it('sets no Authorization header and reads no token outside the api client', () => {
    expect(scan(OWN_BEARER)).toEqual([])
    expect(scan(TOKEN_READ)).toEqual([])
  })
})

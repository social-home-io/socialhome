import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const { apiMock } = vi.hoisted(() => ({ apiMock: { download: vi.fn() } }))
vi.mock('@/api', () => ({ api: apiMock }))

import { downloadFile, saveBlob } from './download'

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

  it('saves nothing when the fetch fails (the caller shows the error)', async () => {
    apiMock.download.mockRejectedValueOnce(new Error('401'))
    await expect(downloadFile('/api/x', 'event.ics')).rejects.toThrow('401')
    expect(clicked).toHaveLength(0)
  })
})

// Guard: a plain ``<a href=…/api/…>`` download is an unauthenticated
// navigation — no bearer token goes with it, so standalone / ha answer
// 401 (only haos' ingress headers made it work). Authenticated files go
// through ``downloadFile`` (the api client + a Blob).
describe('no SPA link points at an authenticated API download', () => {
  const root = join(__dirname, '..')
  const files: string[] = []
  const walk = (dir: string) => {
    for (const name of readdirSync(dir)) {
      const p = join(dir, name)
      if (statSync(p).isDirectory()) walk(p)
      else if (/\.tsx$/.test(p) && !/\.test\.tsx$/.test(p)) files.push(p)
    }
  }
  walk(root)

  it('has no href to an export.ics API route', () => {
    const offenders: string[] = []
    for (const f of files) {
      readFileSync(f, 'utf8').split('\n').forEach((line, i) => {
        if (/href=\{?[^}]*api\/calendars?\/[^}]*export\.ics/.test(line)) {
          offenders.push(`${relative(root, f)}:${i + 1}`)
        }
      })
    }
    expect(offenders).toEqual([])
  })
})

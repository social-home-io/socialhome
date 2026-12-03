import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/preact'

const apiGet = vi.fn()
const apiDelete = vi.fn()

vi.mock('@/api', () => ({
  api: {
    get: (...a: unknown[]) => apiGet(...a),
    post: vi.fn().mockResolvedValue({}),
    delete: (...a: unknown[]) => apiDelete(...a),
  },
}))
vi.mock('@/ws', () => ({ ws: { on: () => () => {} } }))
vi.mock('@/components/Spinner', () => ({ Spinner: () => null }))

const tick = () => new Promise((r) => setTimeout(r, 0))

describe('CpAdminPanel', () => {
  beforeEach(() => {
    // The panel keeps module-level state (which row is open): start clean.
    vi.resetModules()
    apiGet.mockReset()
    apiDelete.mockReset().mockResolvedValue({})
  })

  it('module exports exist', async () => {
    const mod = await import('./CpAdminPanel')
    expect(mod).toBeTruthy()
  })

  it('ageFromDob computes whole years and ignores bad input', async () => {
    const { ageFromDob } = await import('./CpAdminPanel')
    const today = new Date()
    // Born exactly 8 years ago today → 8.
    const eight = new Date(today.getFullYear() - 8, today.getMonth(), today.getDate())
    expect(ageFromDob(eight.toISOString().slice(0, 10))).toBe(8)
    // Born 10 years ago but the birthday is one day in the future → 9
    // (not yet had this year's birthday). Shift by 2 days to stay clear of
    // any same-day boundary regardless of when the test runs.
    const notYet = new Date(today)
    notYet.setDate(notYet.getDate() + 2)
    notYet.setFullYear(notYet.getFullYear() - 10)
    expect(ageFromDob(notYet.toISOString().slice(0, 10))).toBe(9)
    expect(ageFromDob('')).toBeNull()
    expect(ageFromDob('not-a-date')).toBeNull()
  })

  // Regression: the "Protected" column must reflect /api/cp/protection,
  // NOT user.is_minor — that field is stripped from /api/users as a
  // SENSITIVE_FIELD, so the column was permanently blank before the fix.
  it('shows protection status from /api/cp/protection, not /api/users', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/users') {
        return Promise.resolve([
          { user_id: 'u-admin', username: 'admin', display_name: 'Admin' },
          { user_id: 'u-mia', username: 'mia', display_name: 'Mia' },
        ])
      }
      if (path === '/api/cp/protection') {
        return Promise.resolve({
          users: [
            { user_id: 'u-admin', username: 'admin', is_minor: false, declared_age: 0 },
            { user_id: 'u-mia', username: 'mia', is_minor: true, declared_age: 8 },
          ],
        })
      }
      return Promise.resolve([])
    })

    const { default: CpAdminPanel } = await import('./CpAdminPanel')
    const { container } = render(<CpAdminPanel />)
    await tick()
    await tick()

    const text = container.textContent || ''
    // The protected minor is reflected with their declared age.
    expect(text).toContain('🔒 Yes · age 8')
    // The endpoint that actually carries protection state was queried.
    expect(apiGet).toHaveBeenCalledWith('/api/cp/protection')
  })

  it('stays a table for screen readers when a phone stacks it into cards', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/users') {
        return Promise.resolve([{ user_id: 'u-mia', username: 'mia', display_name: 'Mia' }])
      }
      if (path === '/api/cp/protection') {
        return Promise.resolve({
          users: [{ user_id: 'u-mia', username: 'mia', is_minor: true, declared_age: 8 }],
        })
      }
      return Promise.resolve([])
    })
    const { default: CpAdminPanel } = await import('./CpAdminPanel')
    const view = render(<CpAdminPanel />)
    await tick()
    await tick()
    // The phone CSS sets ``display: block`` on the rows; the explicit
    // roles keep the table, its headers and cells announced.
    const table = view.getByRole('table')
    expect(table.classList.contains('sh-cp-table')).toBe(true)
    expect(view.getAllByRole('columnheader')).toHaveLength(4)
    const cells = view.getAllByRole('cell')
    expect(cells.map(c => c.className)).toEqual([
      'sh-cp-table__name', 'sh-cp-table__user', 'sh-cp-table__status', 'sh-cp-table__actions',
    ])
  })

  // Migration 0165: a protected account is nobody's guardian, so the picker
  // never offers one (the server would refuse it with a 422).
  it('offers no protected account as a guardian', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/users') {
        return Promise.resolve([
          { user_id: 'u-mom', username: 'mom', display_name: 'Mom' },
          { user_id: 'u-mia', username: 'mia', display_name: 'Mia' },
          { user_id: 'u-leo', username: 'leo', display_name: 'Leo' },
        ])
      }
      if (path === '/api/cp/protection') {
        return Promise.resolve({
          users: [
            { user_id: 'u-mom', username: 'mom', is_minor: false, declared_age: 0 },
            { user_id: 'u-mia', username: 'mia', is_minor: true, declared_age: 8 },
            { user_id: 'u-leo', username: 'leo', is_minor: true, declared_age: 15 },
          ],
        })
      }
      return Promise.resolve({ guardians: [] })
    })
    const { default: CpAdminPanel } = await import('./CpAdminPanel')
    const { container, getAllByText } = render(<CpAdminPanel />)
    await tick()
    await tick()
    // Open Mia's guardians.
    ;(getAllByText('Guardians and blocks')[0] as HTMLButtonElement).click()
    await tick()
    const options = Array.from(container.querySelectorAll('select option'))
      .map(o => (o as HTMLOptionElement).value)
      .filter(Boolean)
    expect(options).toEqual(['u-mom'])
  })

  it('turning protection off says it also ends her guardians', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/users') return Promise.resolve([{ user_id: 'u-mia', username: 'mia', display_name: 'Mia' }])
      if (path === '/api/cp/protection') {
        return Promise.resolve({ users: [{ user_id: 'u-mia', username: 'mia', is_minor: true, declared_age: 8 }] })
      }
      return Promise.resolve([])
    })
    const { default: CpAdminPanel } = await import('./CpAdminPanel')
    const view = render(<CpAdminPanel />)
    await tick(); await tick()
    fireEvent.click(view.getByText('Remove protection'))
    const dialog = await view.findByRole('dialog')
    expect(dialog.textContent).toContain('also removes their guardians')
    expect(dialog.textContent).toContain('choose them again')
  })

  it('an admin is not offered protection, and the row says why', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/users') {
        return Promise.resolve([{ user_id: 'u-dad', username: 'dad', display_name: 'Dad', is_admin: true }])
      }
      if (path === '/api/cp/protection') {
        return Promise.resolve({ users: [{ user_id: 'u-dad', username: 'dad', is_minor: false, declared_age: 0 }] })
      }
      return Promise.resolve([])
    })
    const { default: CpAdminPanel } = await import('./CpAdminPanel')
    const view = render(<CpAdminPanel />)
    await tick(); await tick()
    expect(view.queryByText('Mark as minor')).toBeNull()
    expect(view.container.textContent).toContain("Admins can't be protected")
  })

  describe('guardian blocks, for an admin who is not a guardian', () => {
    function wire(blocks: unknown = { blocks: [
      { blocked_user_id: 'ru-ada', blocked_by: 'u-mom', blocked_at: '2026-11-30 10:00:00' },
    ] }) {
      apiGet.mockImplementation((path: string) => {
        if (path === '/api/users') {
          return Promise.resolve([
            { user_id: 'u-mom', username: 'mom', display_name: 'Mom' },
            { user_id: 'u-mia', username: 'mia', display_name: 'Mia' },
          ])
        }
        if (path === '/api/cp/protection') {
          return Promise.resolve({ users: [
            { user_id: 'u-mom', username: 'mom', is_minor: false, declared_age: 0 },
            { user_id: 'u-mia', username: 'mia', is_minor: true, declared_age: 8 },
          ] })
        }
        if (path === '/api/cp/minors/u-mia/blocks') {
          return blocks instanceof Error ? Promise.reject(blocks) : Promise.resolve(blocks)
        }
        if (path === '/api/friends') {
          return Promise.resolve({
            instance: { instance_id: null, display_name: 'Home', members: [] },
            households: [{
              instance_id: 'inst-o', display_name: 'The Okafors',
              members: [{ user_id: 'ru-ada', remote_username: 'ada', display_name: 'Ada' }],
            }],
          })
        }
        return Promise.resolve({ guardians: [] })
      })
    }

    async function openMia() {
      const { default: CpAdminPanel } = await import('./CpAdminPanel')
      const view = render(<CpAdminPanel />)
      await tick(); await tick()
      fireEvent.click(view.getAllByText('Guardians and blocks')[0])
      return view
    }

    it('lists her blocks by name and household', async () => {
      wire()
      const view = await openMia()
      expect(await view.findByText('Blocked by guardians')).toBeTruthy()
      const row = (await view.findByText('Ada')).closest('li')!
      expect(row.textContent).toContain('The Okafors')
      expect(apiGet).toHaveBeenCalledWith('/api/cp/minors/u-mia/blocks')
      // The server's naive SQLite time is UTC.
      const time = row.querySelector('time')!
      expect(time.getAttribute('datetime')).toBe('2026-11-30T10:00:00Z')
    })

    it('removes a block only after confirming', async () => {
      wire()
      const view = await openMia()
      const row = (await view.findByText('Ada')).closest('li')!
      fireEvent.click(row.querySelector('button')!)
      const dialog = await view.findByRole('dialog')
      expect(dialog.textContent).toContain('Unblock Ada?')
      expect(apiDelete).not.toHaveBeenCalled()
      fireEvent.click(view.getByRole('button', { name: 'Unblock' }))
      await waitFor(() => expect(apiDelete).toHaveBeenCalledWith('/api/cp/minors/u-mia/blocks/ru-ada'))
    })

    it("a late answer for another child never shows under the one open now", async () => {
      let releaseMia: (v: unknown) => void = () => {}
      apiGet.mockImplementation((path: string) => {
        if (path === '/api/users') {
          return Promise.resolve([
            { user_id: 'u-mia', username: 'mia', display_name: 'Mia' },
            { user_id: 'u-leo', username: 'leo', display_name: 'Leo' },
          ])
        }
        if (path === '/api/cp/protection') {
          return Promise.resolve({ users: [
            { user_id: 'u-mia', username: 'mia', is_minor: true, declared_age: 8 },
            { user_id: 'u-leo', username: 'leo', is_minor: true, declared_age: 12 },
          ] })
        }
        if (path === '/api/cp/minors/u-mia/blocks') {
          return new Promise((r) => { releaseMia = r })
        }
        if (path === '/api/cp/minors/u-leo/blocks') return Promise.resolve({ blocks: [] })
        if (path === '/api/friends') return Promise.resolve({ households: [] })
        return Promise.resolve({ guardians: [] })
      })
      const { default: CpAdminPanel } = await import('./CpAdminPanel')
      const view = render(<CpAdminPanel />)
      await tick(); await tick()
      const [mia, leo] = view.getAllByText('Guardians and blocks')
      fireEvent.click(mia)
      fireEvent.click(leo)
      expect(await view.findByText('No one is blocked.')).toBeTruthy()
      releaseMia({ blocks: [
        { blocked_user_id: 'u-zed', blocked_by: 'u-mom', blocked_at: '2026-11-30 10:00:00' },
      ] })
      await tick(); await tick()
      expect(view.queryByText('No one is blocked.')).toBeTruthy()
      expect(view.container.querySelector('.sh-cp-block-row')).toBeNull()
    })

    it('says so when nobody is blocked', async () => {
      wire({ blocks: [] })
      const view = await openMia()
      expect(await view.findByText('No one is blocked.')).toBeTruthy()
    })

    it('a failed load says so and offers a retry', async () => {
      wire(new Error('offline'))
      const view = await openMia()
      const alert = await view.findByRole('alert')
      expect(alert.textContent).toContain("Couldn't load the blocks")
      wire()
      fireEvent.click(view.getByRole('button', { name: 'Try again' }))
      expect(await view.findByText('Ada')).toBeTruthy()
    })
  })
})

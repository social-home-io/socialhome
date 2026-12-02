import { describe, it, expect, vi } from 'vitest'
import { render, waitFor } from '@testing-library/preact'

const apiGet = vi.hoisted(() => vi.fn().mockResolvedValue([]))
vi.mock('@/api', () => ({ api: { get: apiGet, post: vi.fn().mockResolvedValue({}), patch: vi.fn().mockResolvedValue({}), delete: vi.fn().mockResolvedValue({}) } }))
vi.mock('@/ws', () => ({ ws: { on: () => () => {} } }))
vi.mock('@/store/auth', () => ({ currentUser: { value: { user_id: 'u1', username: 'admin', display_name: 'A', is_admin: true, is_minor: false, child_protection_enabled: false } } }))

describe('ParentDashboard', () => {
  it('module exports exist', async () => {
    const mod = await import('./ParentDashboard')
    expect(mod).toBeTruthy()
  })

  it("reads a block's naive SQLite time as UTC", async () => {
    apiGet.mockImplementation(async (path: string) => {
      if (path === '/api/cp/minors') return { minors: ['u-mia'] }
      if (path === '/api/users') return [{ user_id: 'u-mia', username: 'mia', display_name: 'Mia' }]
      if (path === '/api/cp/minors/u-mia/blocks') {
        return { blocks: [{ blocked_user_id: 'u-zed', blocked_by: 'u1', blocked_at: '2026-11-30 10:00:00' }] }
      }
      return []
    })
    const { default: ParentDashboard } = await import('./ParentDashboard')
    const view = render(<ParentDashboard />)
    const time = await waitFor(() => {
      const el = view.container.querySelector('.sh-cp-blocks time')
      expect(el).not.toBeNull()
      return el!
    })
    expect(time.getAttribute('datetime')).toBe('2026-11-30T10:00:00Z')
    expect(time.getAttribute('title')).toBe(new Date('2026-11-30T10:00:00Z').toLocaleString('en'))
  })
})

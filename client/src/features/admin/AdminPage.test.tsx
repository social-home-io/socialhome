import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/preact'

// Mock the API module before importing the page
vi.mock('@/api', () => ({
  api: {
    get: vi.fn().mockResolvedValue([]),
    post: vi.fn().mockResolvedValue({}),
    patch: vi.fn().mockResolvedValue({}),
    delete: vi.fn().mockResolvedValue(undefined),
    download: vi.fn(),
    postRaw: vi.fn(),
  },
}))

// Mock auth store
vi.mock('@/store/auth', () => ({
  currentUser: { value: { user_id: 'u1', username: 'admin', display_name: 'Admin', is_admin: true, picture_url: null, bio: null, is_new_member: false } },
  token: { value: 'test-tok' },
  isAuthed: { value: true },
  setToken: vi.fn(),
  logout: vi.fn(),
}))

// Toast is a side-effect surface; silence it so assertions focus on the
// FormError / fetch contract.
vi.mock('@/components/Toast', () => ({ showToast: vi.fn() }))

describe('AdminPage', () => {
  it('module exports a default component', async () => {
    const mod = await import('./AdminPage')
    expect(mod.default).toBeTruthy()
    expect(typeof mod.default).toBe('function')
  })
})

describe('RecoveryKitPanel', () => {
  let createObjectURL: ReturnType<typeof vi.fn>
  let revokeObjectURL: ReturnType<typeof vi.fn>
  let anchorClick: ReturnType<typeof vi.fn<() => void>>

  beforeEach(async () => {
    const { api } = await import('@/api')
    ;(api.download as ReturnType<typeof vi.fn>).mockReset()
    createObjectURL = vi.fn(() => 'blob:fake')
    revokeObjectURL = vi.fn()
    // jsdom has no createObjectURL — stub the pair the download flow needs.
    URL.createObjectURL = createObjectURL as unknown as typeof URL.createObjectURL
    URL.revokeObjectURL = revokeObjectURL as unknown as typeof URL.revokeObjectURL
    anchorClick = vi.fn<() => void>()
    // Intercept the temporary <a download> click so jsdom doesn't try to
    // navigate; everything else (href/download) stays a real element.
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(anchorClick)
    vi.stubGlobal('fetch', vi.fn())
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    localStorage.clear()
  })

  async function renderRecoveryKit() {
    const mod = await import('./AdminPage')
    const { RecoveryKitPanel } = mod
    return render(<RecoveryKitPanel />)
  }

  it('shows an error and does NOT call the API when the passphrase is too short', async () => {
    const { getByLabelText, getByText, findByRole } = await renderRecoveryKit()
    fireEvent.input(getByLabelText(/^Passphrase$/i), { target: { value: 'short' } })
    fireEvent.input(getByLabelText(/Confirm passphrase/i), { target: { value: 'short' } })
    fireEvent.click(getByText(/Generate & download/i))

    const alert = await findByRole('alert')
    expect(alert).toBeTruthy()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('shows an error and does NOT call the API when the passphrases differ', async () => {
    const { getByLabelText, getByText, findByRole } = await renderRecoveryKit()
    fireEvent.input(getByLabelText(/^Passphrase$/i), { target: { value: 'longenough1' } })
    fireEvent.input(getByLabelText(/Confirm passphrase/i), { target: { value: 'longenough2' } })
    fireEvent.click(getByText(/Generate & download/i))

    const alert = await findByRole('alert')
    expect(alert).toBeTruthy()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('POSTs the passphrase through the api client and saves the .shrk blob', async () => {
    // Through the api client (bearer or ingress) — the old raw fetch read
    // a token key that never exists, so standalone / ha got 401.
    const { api } = await import('@/api')
    const download = api.download as ReturnType<typeof vi.fn>
    const blob = new Blob(['sealed'], { type: 'application/octet-stream' })
    download.mockResolvedValue({ blob, filename: null })

    const { getByLabelText, getByText } = await renderRecoveryKit()
    const pass = getByLabelText(/^Passphrase$/i) as HTMLInputElement
    fireEvent.input(pass, { target: { value: 'correct-horse' } })
    fireEvent.input(getByLabelText(/Confirm passphrase/i), { target: { value: 'correct-horse' } })
    fireEvent.click(getByText(/Generate & download/i))

    await waitFor(() => expect(download).toHaveBeenCalledTimes(1))
    expect(download).toHaveBeenCalledWith('/api/recovery-kit', { passphrase: 'correct-horse' })
    expect(fetch).not.toHaveBeenCalled()

    await waitFor(() => expect(anchorClick).toHaveBeenCalled())
    expect(createObjectURL).toHaveBeenCalledWith(blob)
    // Fields are cleared after a successful download.
    await waitFor(() => expect(pass.value).toBe(''))
  })

  it('shows an error when the server rejects the request', async () => {
    const { api } = await import('@/api')
    const download = api.download as ReturnType<typeof vi.fn>
    download.mockRejectedValue(new Error('422'))

    const { getByLabelText, getByText, findByRole } = await renderRecoveryKit()
    fireEvent.input(getByLabelText(/^Passphrase$/i), { target: { value: 'correct-horse' } })
    fireEvent.input(getByLabelText(/Confirm passphrase/i), { target: { value: 'correct-horse' } })
    fireEvent.click(getByText(/Generate & download/i))

    await waitFor(() => expect(download).toHaveBeenCalledTimes(1))
    const alert = await findByRole('alert')
    expect(alert).toBeTruthy()
    expect(anchorClick).not.toHaveBeenCalled()
  })
})

describe('ModerationTab', () => {
  // Shape returned by ``GET /api/admin/reports`` (routes/reports.py
  // ``_report_dict``) — a plain list, not ``{items: [...]}``.
  const REPORTS = [
    {
      id: 'r1', target_type: 'post', target_id: 'p-9',
      reporter_user_id: 'u2', reporter_instance_id: null,
      category: 'spam', notes: 'Selling knock-off watches',
      status: 'pending', created_at: '2026-09-01T10:00:00+00:00',
      resolved_by: null, resolved_at: null,
    },
    {
      id: 'r2', target_type: 'highlight', target_id: 'h-1',
      reporter_user_id: 'remote-u', reporter_instance_id: 'inst-b',
      category: 'harassment', notes: null,
      status: 'pending', created_at: '2026-09-02T10:00:00+00:00',
      resolved_by: null, resolved_at: null,
    },
  ]

  async function mockApi(reports: unknown) {
    const { api } = await import('@/api')
    const get = api.get as ReturnType<typeof vi.fn>
    get.mockReset()
    get.mockImplementation((path: string) => {
      if (path === '/api/users') {
        return Promise.resolve([
          { user_id: 'u2', username: 'bob', display_name: 'Bob' },
        ])
      }
      if (path === '/api/admin/reports') {
        return reports instanceof Error
          ? Promise.reject(reports)
          : Promise.resolve(reports)
      }
      if (path === '/api/admin/tokens') return Promise.resolve({ tokens: [] })
      return Promise.resolve([])
    })
    return api
  }

  async function openTab() {
    const mod = await import('./AdminPage')
    const view = render(<mod.default />)
    fireEvent.click(await view.findByRole('tab', { name: 'Moderation' }))
    return view
  }

  afterEach(async () => {
    const { api } = await import('@/api')
    ;(api.get as ReturnType<typeof vi.fn>).mockReset()
    ;(api.get as ReturnType<typeof vi.fn>).mockResolvedValue([])
    ;(api.post as ReturnType<typeof vi.fn>).mockClear()
  })

  it('loads the queue from GET /api/admin/reports and renders the real shape', async () => {
    const api = await mockApi(REPORTS)
    const view = await openTab()
    expect(api.get).toHaveBeenCalledWith('/api/admin/reports')
    expect(api.get).not.toHaveBeenCalledWith('/api/admin/moderation')
    expect(await view.findByText('Post')).toBeTruthy()
    expect(view.getByText(/reported as spam by Bob/)).toBeTruthy()
    expect(view.getByText('Selling knock-off watches')).toBeTruthy()
    // Remote reporter is anonymised; a highlight target links in-app.
    expect(view.getByText(/reported as harassment by someone from another household/)).toBeTruthy()
    expect(view.getByText('Highlight').closest('a')?.getAttribute('href')).toBe('/highlights/h-1')
  })

  it('resolves via POST /api/admin/reports/{id}/resolve and drops the row', async () => {
    const api = await mockApi(REPORTS)
    const view = await openTab()
    await view.findByText('Post')
    fireEvent.click(view.getAllByRole('button', { name: 'Resolve' })[0])
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      '/api/admin/reports/r1/resolve', { dismissed: false },
    ))
    await waitFor(() => expect(view.queryByText('Selling knock-off watches')).toBeNull())
  })

  it('dismisses with {dismissed: true}', async () => {
    const api = await mockApi(REPORTS)
    const view = await openTab()
    await view.findByText('Post')
    fireEvent.click(view.getAllByRole('button', { name: 'Dismiss' })[1])
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      '/api/admin/reports/r2/resolve', { dismissed: true },
    ))
  })

  it('shows the empty state for an empty list', async () => {
    await mockApi([])
    const view = await openTab()
    expect(await view.findByText(/No pending reports/)).toBeTruthy()
  })

  it('surfaces a load failure with Retry instead of an empty queue', async () => {
    const api = await mockApi(new Error('API 500: /api/admin/reports'))
    const view = await openTab()
    const alert = await view.findByRole('alert')
    expect(alert.textContent).toMatch(/Couldn't load the moderation queue/)
    expect(view.queryByText(/No pending reports/)).toBeNull()
    await mockApi(REPORTS)
    fireEvent.click(view.getByRole('button', { name: 'Retry' }))
    expect(await view.findByText('Post')).toBeTruthy()
    expect(api.get).toHaveBeenCalledWith('/api/admin/reports')
  })
})

describe('Zones tab', () => {
  afterEach(async () => {
    const { api } = await import('@/api')
    ;(api.get as ReturnType<typeof vi.fn>).mockReset()
    ;(api.get as ReturnType<typeof vi.fn>).mockResolvedValue([])
  })

  it('shows admins a Zones tab that loads the household zones', async () => {
    const { api } = await import('@/api')
    const get = api.get as ReturnType<typeof vi.fn>
    get.mockImplementation((path: string) => {
      if (path === '/api/household/zones') {
        // Presence off: the tab explains and links to Settings instead of
        // mounting the map.
        return Promise.reject(Object.assign(new Error('Forbidden'), { code: 'FEATURE_DISABLED' }))
      }
      if (path === '/api/admin/tokens') return Promise.resolve({ tokens: [] })
      return Promise.resolve([])
    })
    const mod = await import('./AdminPage')
    const view = render(<mod.default />)
    fireEvent.click(await view.findByRole('tab', { name: 'Zones' }))
    await waitFor(() => expect(get).toHaveBeenCalledWith('/api/household/zones'))
    fireEvent.click(await view.findByText('Open Settings'))
    expect(view.getByRole('tab', { name: 'Settings' }).getAttribute('aria-selected')).toBe('true')
  })

  it('Spaces offers "Choose a new owner" only for a hosted space whose owner left', async () => {
    const { api } = await import('@/api')
    const get = api.get as ReturnType<typeof vi.fn>
    const row = (over: Record<string, unknown>) => ({
      emoji: null, description: null, space_type: 'private', join_mode: 'invite_only',
      owner_instance_id: 'me', member_count: 2, dissolved: false, hosted_here: true, ...over,
    })
    get.mockImplementation((path: string) => {
      if (path === '/api/admin/spaces') {
        return Promise.resolve([
          row({ id: 's-gone', name: 'Old club', owner_username: 'tobi', owner_active: false }),
          row({ id: 's-here', name: 'Family', owner_username: 'pascal', owner_active: true }),
          row({ id: 's-stub', name: 'Remote', owner_username: 'zoe', owner_active: false, hosted_here: false }),
        ])
      }
      if (path === '/api/admin/tokens') return Promise.resolve({ tokens: [] })
      if (path === '/api/gfs/publications') return Promise.resolve({ publications: [] })
      return Promise.resolve([])
    })
    const mod = await import('./AdminPage')
    const view = render(<mod.default />)
    fireEvent.click(await view.findByRole('tab', { name: 'Spaces' }))
    await view.findByText(/Old club/)
    expect(view.getAllByRole('button', { name: 'Choose a new owner' })).toHaveLength(1)
    expect(view.getByText(/left the household/)).toBeTruthy()
    // The old prompt() path is gone: no raw "Transfer" on every row.
    expect(view.queryByRole('button', { name: 'Transfer' })).toBeNull()
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, waitFor, fireEvent } from '@testing-library/preact'

vi.mock('@/api', () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
}))
const toast = vi.hoisted(() => vi.fn())
vi.mock('@/components/Toast', () => ({ showToast: toast }))
vi.mock('@/store/auth', () => ({ currentUser: { value: { user_id: 'u1' } } }))

import { api } from '@/api'
import { InviteAnswers } from './InviteAnswers'
import type { CalendarEvent } from '@/types'

const event: CalendarEvent = {
  id: 'ri-1', calendar_id: 'cal-1', summary: 'Garden party', description: null,
  start: '2099-06-10T18:00:00+00:00', end: '2099-06-10T20:00:00+00:00',
  all_day: false, created_by: 'u-bob', attendees: ['u1'], origin: 'remote_invite',
  rsvp_enabled: true,
}

describe('InviteAnswers', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
    vi.mocked(api.post).mockReset()
    vi.mocked(api.delete).mockReset()
    toast.mockReset()
  })

  it('keeps the earlier answer and says so when sending fails', async () => {
    vi.mocked(api.get).mockResolvedValue({ rsvps: [{ user_id: 'u1', status: 'maybe' }] })
    vi.mocked(api.post).mockRejectedValue(new Error('Offline'))
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    await waitFor(() => {
      expect(u.getByRole('button', { name: /Maybe/ }).getAttribute('aria-pressed')).toBe('true')
    })
    fireEvent.click(u.getByRole('button', { name: /Going/ }))
    await waitFor(() => expect(toast).toHaveBeenCalledWith('Offline', 'error'))
    expect(u.getByRole('button', { name: /Maybe/ }).getAttribute('aria-pressed')).toBe('true')
    expect(u.getByRole('button', { name: /Going/ }).getAttribute('aria-pressed')).toBe('false')
  })

  it('an ended invite shows the answer but takes no change', async () => {
    vi.mocked(api.get).mockResolvedValue({ rsvps: [{ user_id: 'u1', status: 'going' }] })
    const u = render(<InviteAnswers event={event} mode="answer" ended />)
    await waitFor(() => {
      expect(u.getByRole('button', { name: /Going/ }).getAttribute('aria-pressed')).toBe('true')
    })
    for (const name of [/Going/, /Maybe/, /Can't make it/]) {
      expect((u.getByRole('button', { name }) as HTMLButtonElement).disabled).toBe(true)
    }
    expect(u.queryByRole('button', { name: 'Withdraw answer' })).toBeNull()
  })

  it('buttons wait for the earlier answer to load', async () => {
    let resolve: (v: unknown) => void = () => {}
    vi.mocked(api.get).mockReturnValue(new Promise((r) => { resolve = r }))
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    expect((u.getByRole('button', { name: /Going/ }) as HTMLButtonElement).disabled).toBe(true)
    resolve({ rsvps: [] })
    await waitFor(() => {
      expect((u.getByRole('button', { name: /Going/ }) as HTMLButtonElement).disabled).toBe(false)
    })
  })
})

describe('InviteAnswers — whose answer', () => {
  it("never shows another person's row as the viewer's answer", async () => {
    vi.mocked(api.get).mockResolvedValue({ rsvps: [{ user_id: 'u-other', status: 'going' }] })
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    await waitFor(() => {
      expect((u.getByRole('button', { name: /Going/ }) as HTMLButtonElement).disabled).toBe(false)
    })
    expect(u.getByRole('button', { name: /Going/ }).getAttribute('aria-pressed')).toBe('false')
    expect(u.queryByRole('button', { name: 'Withdraw answer' })).toBeNull()
  })
})

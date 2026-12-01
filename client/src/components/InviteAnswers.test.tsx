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
// The live socket: handlers by frame type, so a test can deliver a frame.
const wsHandlers = vi.hoisted(() => new Map<string, Set<(e: { data: unknown }) => void>>())
vi.mock('@/ws', () => ({
  ws: {
    on: (type: string, fn: (e: { data: unknown }) => void) => {
      if (!wsHandlers.has(type)) wsHandlers.set(type, new Set())
      wsHandlers.get(type)!.add(fn)
      return () => { wsHandlers.get(type)?.delete(fn) }
    },
  },
}))
const deliver = (type: string, data: unknown) => {
  for (const fn of [...(wsHandlers.get(type) ?? [])]) fn({ data })
}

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

describe('InviteAnswers — a failed load', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
  })

  it('says the answers could not load, keeps the buttons shut, and retries', async () => {
    vi.mocked(api.get)
      .mockRejectedValueOnce(new Error('Offline'))
      .mockResolvedValueOnce({ rsvps: [{ user_id: 'u1', status: 'maybe' }] })
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    await waitFor(() => expect(u.getByText("Couldn't load the answers.")).toBeTruthy())
    expect((u.getByRole('button', { name: /Going/ }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(u.getByRole('button', { name: 'Try again' }))
    await waitFor(() => {
      expect(u.getByRole('button', { name: /Maybe/ }).getAttribute('aria-pressed')).toBe('true')
    })
    expect(u.queryByText("Couldn't load the answers.")).toBeNull()
  })

  it("the organiser's list is never read as 'no answer yet' when it failed to load", async () => {
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url.endsWith('/rsvps')) throw new Error('Offline')
      return { instances: [] }
    })
    const own = { ...event, id: 'ev-own', origin: 'local' as const, attendees: ['u-bob'] }
    const u = render(<InviteAnswers event={own} mode="review" ended={false} />)
    await waitFor(() => expect(u.getByText("Couldn't load the answers.")).toBeTruthy())
    expect(u.queryByText('No answer yet')).toBeNull()
    expect(u.getByRole('region', { name: 'Answers' })).toBeTruthy()
  })

  it("never shows the previous event's answer while the next one loads", async () => {
    vi.mocked(api.get).mockResolvedValueOnce({ rsvps: [{ user_id: 'u1', status: 'going' }] })
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    await waitFor(() => {
      expect(u.getByRole('button', { name: /Going/ }).getAttribute('aria-pressed')).toBe('true')
    })
    vi.mocked(api.get).mockReturnValueOnce(new Promise(() => {}))
    u.rerender(<InviteAnswers event={{ ...event, id: 'ri-2' }} mode="answer" ended={false} />)
    await waitFor(() => {
      expect(u.getByRole('button', { name: /Going/ }).getAttribute('aria-pressed')).toBe('false')
    })
  })
})

describe("InviteAnswers — the organiser's open view stays live", () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
    wsHandlers.clear()
  })

  const own = { ...event, id: 'ev/own 1', origin: 'local' as const, attendees: ['u-bob'] }
  const rsvpsCalls = () =>
    vi.mocked(api.get).mock.calls.filter(([url]) => String(url).endsWith('/rsvps'))

  it('re-reads the answers when a calendar.rsvp_updated frame names its event', async () => {
    let rows: Array<{ user_id: string; status: string }> = []
    vi.mocked(api.get).mockImplementation(async (url: string) =>
      url.endsWith('/rsvps') ? { rsvps: rows } : { instances: [] })
    const u = render(<InviteAnswers event={own} mode="review" ended={false} />)
    await waitFor(() => expect(u.getByText('No answer yet')).toBeTruthy())
    expect(rsvpsCalls()).toHaveLength(1)

    // Another event's frame is not ours.
    deliver('calendar.rsvp_updated', { event_id: 'ev-other', calendar_id: 'cal-1' })
    expect(rsvpsCalls()).toHaveLength(1)

    rows = [{ user_id: 'u-bob', status: 'going' }]
    deliver('calendar.rsvp_updated', { event_id: 'ev/own 1', calendar_id: 'cal-1' })
    // The list stays on screen while it re-reads (no "Loading..." flash).
    expect(u.queryByText('Loading...')).toBeNull()
    await waitFor(() => expect(u.getByText('Going')).toBeTruthy())
    expect(rsvpsCalls()).toHaveLength(2)
    expect(rsvpsCalls()[1][0]).toBe('/api/calendars/events/ev%2Fown%201/rsvps')
  })

  it('a failed re-read keeps the list it showed', async () => {
    vi.mocked(api.get).mockImplementation(async (url: string) =>
      url.endsWith('/rsvps') ? { rsvps: [{ user_id: 'u-bob', status: 'maybe' }] } : { instances: [] })
    const u = render(<InviteAnswers event={own} mode="review" ended={false} />)
    await waitFor(() => expect(u.getByText('Maybe')).toBeTruthy())
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url.endsWith('/rsvps')) throw new Error('Offline')
      return { instances: [] }
    })
    deliver('calendar.rsvp_updated', { event_id: 'ev/own 1', calendar_id: 'cal-1' })
    await waitFor(() => expect(rsvpsCalls()).toHaveLength(2))
    await new Promise(r => setTimeout(r, 0))
    expect(u.getByText('Maybe')).toBeTruthy()
    expect(u.queryByText("Couldn't load the answers.")).toBeNull()
  })

  it('a frame after a failed first load shows the list, not the error', async () => {
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url.endsWith('/rsvps')) throw new Error('Offline')
      return { instances: [] }
    })
    const u = render(<InviteAnswers event={own} mode="review" ended={false} />)
    await waitFor(() => expect(u.getByText("Couldn't load the answers.")).toBeTruthy())
    vi.mocked(api.get).mockImplementation(async (url: string) =>
      url.endsWith('/rsvps') ? { rsvps: [{ user_id: 'u-bob', status: 'going' }] } : { instances: [] })
    deliver('calendar.rsvp_updated', { event_id: 'ev/own 1', calendar_id: 'cal-1' })
    await waitFor(() => expect(u.getByText('Going')).toBeTruthy())
    expect(u.queryByText("Couldn't load the answers.")).toBeNull()
  })

  it('stops listening once closed', async () => {
    vi.mocked(api.get).mockImplementation(async (url: string) =>
      url.endsWith('/rsvps') ? { rsvps: [] } : { instances: [] })
    const u = render(<InviteAnswers event={own} mode="review" ended={false} />)
    await waitFor(() => expect(u.getByText('No answer yet')).toBeTruthy())
    expect(wsHandlers.get('calendar.rsvp_updated')?.size).toBe(1)
    u.unmount()
    await waitFor(() => expect(wsHandlers.get('calendar.rsvp_updated')?.size ?? 0).toBe(0))
  })
})

describe('InviteAnswers — a protected account (the DM rule)', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
    vi.mocked(api.post).mockReset()
    vi.mocked(api.delete).mockReset()
  })

  it('keeps the buttons visible but off, with the reason the server gave', async () => {
    vi.mocked(api.get).mockResolvedValue({
      rsvps: [{ user_id: 'u1', status: 'going' }],
      can_answer: false,
      answer_refused: 'INVITE_ANSWER_NEEDS_GUARDIAN',
    })
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    const reason = await u.findByText(
      'Ask a grown-up to pair your household with this one directly.',
    )
    for (const name of [/Going/, /Maybe/, /Can't make it/]) {
      const button = u.getByRole('button', { name }) as HTMLButtonElement
      expect(button.disabled).toBe(true)
      expect(button.title).toBe(reason.textContent)
    }
    // Her earlier answer still shows; withdrawing it is a send too.
    expect(u.getByRole('button', { name: /Going/ }).getAttribute('aria-pressed')).toBe('true')
    expect((u.getByRole('button', { name: 'Withdraw answer' }) as HTMLButtonElement).disabled)
      .toBe(true)
    expect(u.getByRole('group').getAttribute('aria-describedby')).toBe(reason.id)
  })

  it('answers as usual where the server says she may', async () => {
    vi.mocked(api.get).mockResolvedValue({ rsvps: [], can_answer: true, answer_refused: null })
    const u = render(<InviteAnswers event={event} mode="answer" ended={false} />)
    await waitFor(() => {
      expect((u.getByRole('button', { name: /Going/ }) as HTMLButtonElement).disabled).toBe(false)
    })
    expect(u.queryByText(/grown-up/)).toBeNull()
    expect(u.getByRole('group').getAttribute('aria-describedby')).toBeNull()
  })
})

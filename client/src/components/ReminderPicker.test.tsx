import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/preact'

const { apiMock } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))

vi.mock('@/api', () => ({ api: apiMock }))
vi.mock('@/components/Toast', () => ({ showToast: vi.fn() }))

import { ReminderPicker, resetReminders } from './ReminderPicker'

beforeEach(() => {
  apiMock.get.mockReset()
  apiMock.post.mockReset()
  apiMock.delete.mockReset()
})

describe('ReminderPicker', () => {
  it('fetches reminders on mount', async () => {
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    render(<ReminderPicker eventId="ev-mount" />)
    await Promise.resolve()
    expect(apiMock.get).toHaveBeenCalledWith(
      '/api/calendars/events/ev-mount/reminders',
      {},
    )
  })

  it('shows a set preset as a pressed chip, and another offset as a pressed chip of its own', async () => {
    apiMock.get.mockResolvedValueOnce({
      reminders: [
        { event_id: 'ev-1', user_id: 'me', occurrence_at: '', minutes_before: 60, fire_at: '', sent_at: null },
        { event_id: 'ev-1', user_id: 'me', occurrence_at: '', minutes_before: 120, fire_at: '', sent_at: null },
      ],
    })
    const { findByRole, getByRole } = render(<ReminderPicker eventId="ev-rows" />)
    const custom = await findByRole('button', { name: '2 h before' })
    expect(custom.getAttribute('aria-pressed')).toBe('true')
    expect(getByRole('button', { name: '1 hour before' }).getAttribute('aria-pressed')).toBe('true')
    expect(getByRole('button', { name: '15 min before' }).getAttribute('aria-pressed')).toBe('false')
  })

  it('offers only presets still ahead of the occurrence start', async () => {
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    const startsAt = new Date(Date.now() + 2 * 3_600_000).toISOString()
    const { findByRole, queryByRole } = render(
      <ReminderPicker eventId="ev-soon" startsAt={startsAt} />,
    )
    await findByRole('button', { name: '1 hour before' })
    expect(queryByRole('button', { name: 'At start' })).not.toBeNull()
    expect(queryByRole('button', { name: '1 day before' })).toBeNull()
    expect(queryByRole('button', { name: '1 week before' })).toBeNull()
  })

  it('passes occurrence_at on read and write for a series occurrence', async () => {
    apiMock.get.mockResolvedValue({ reminders: [] })
    apiMock.post.mockResolvedValueOnce({})
    const occ = '2030-01-08T10:00:00+00:00'
    const { findByRole } = render(<ReminderPicker eventId="ev-series" occurrenceAt={occ} />)
    fireEvent.click(await findByRole('button', { name: '15 min before' }))
    await Promise.resolve()
    expect(apiMock.get).toHaveBeenCalledWith(
      '/api/calendars/events/ev-series/reminders', { occurrence_at: occ },
    )
    expect(apiMock.post).toHaveBeenCalledWith(
      '/api/calendars/events/ev-series/reminders',
      { minutes_before: 15, occurrence_at: occ },
    )
  })

  // Every test uses its own event id: the reminder cache is a
  // module-level signal that outlives a test, so a shared id would start
  // from the previous test's rows.
  it('POSTs when a preset chip is clicked', async () => {
    apiMock.get.mockResolvedValue({ reminders: [] })
    apiMock.post.mockResolvedValueOnce({})
    const { findByRole } = render(<ReminderPicker eventId="ev-post" />)
    fireEvent.click(await findByRole('button', { name: '1 hour before' }))
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith(
      '/api/calendars/events/ev-post/reminders',
      { minutes_before: 60, occurrence_at: undefined },
    ))
  })

  it('removes an active reminder by clicking its chip again', async () => {
    apiMock.get.mockResolvedValueOnce({
      reminders: [
        { event_id: 'ev-del', user_id: 'me', occurrence_at: '', minutes_before: 60, fire_at: '', sent_at: null },
      ],
    })
    apiMock.delete.mockResolvedValueOnce(undefined)
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    const { findByRole } = render(<ReminderPicker eventId="ev-del" />)
    const chip = await findByRole('button', { name: '1 hour before' })
    // Click once the server's rows are in, not on the first paint.
    await waitFor(() => expect(chip.getAttribute('aria-pressed')).toBe('true'))
    fireEvent.click(chip)
    await waitFor(() => expect(apiMock.delete).toHaveBeenCalledWith(
      '/api/calendars/events/ev-del/reminders?minutes_before=60',
    ))
    expect(apiMock.post).not.toHaveBeenCalled()
    await waitFor(() => expect(chip.getAttribute('aria-pressed')).toBe('false'))
  })

  it('a second tap while the first is in flight sends nothing more', async () => {
    apiMock.get.mockResolvedValue({ reminders: [] })
    let release!: (v: unknown) => void
    apiMock.post.mockReturnValueOnce(new Promise((r) => { release = r }))
    const { findByRole } = render(<ReminderPicker eventId="ev-double" />)
    const chip = await findByRole('button', { name: '15 min before' })
    fireEvent.click(chip)
    fireEvent.click(chip)
    expect(apiMock.post).toHaveBeenCalledTimes(1)
    expect(apiMock.delete).not.toHaveBeenCalled()
    release({})
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledTimes(2))
  })

  it('a failed re-read keeps the reminders it already showed', async () => {
    apiMock.get.mockResolvedValueOnce({
      reminders: [
        { event_id: 'ev-keep', user_id: 'me', occurrence_at: '', minutes_before: 60, fire_at: '', sent_at: null },
      ],
    })
    apiMock.post.mockResolvedValueOnce({})
    apiMock.get.mockRejectedValueOnce(new Error('offline'))
    const { findByRole } = render(<ReminderPicker eventId="ev-keep" />)
    const hour = await findByRole('button', { name: '1 hour before' })
    await waitFor(() => expect(hour.getAttribute('aria-pressed')).toBe('true'))
    fireEvent.click(await findByRole('button', { name: '1 day before' }))
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledTimes(2))
    await Promise.resolve()
    expect(hour.getAttribute('aria-pressed')).toBe('true')
  })

  it('encodes a free-string event id so it cannot leave the reminders path', async () => {
    // A peer's legacy space event id is a free string: unencoded, a
    // ``../`` id would steer the request to another API path.
    const evil = '../../spaces/X/leave?x='
    const enc = encodeURIComponent(evil)
    apiMock.get.mockResolvedValue({
      reminders: [
        { event_id: evil, user_id: 'me', occurrence_at: '', minutes_before: 60, fire_at: '', sent_at: null },
      ],
    })
    apiMock.post.mockResolvedValueOnce({})
    apiMock.delete.mockResolvedValueOnce(undefined)
    const { findByRole } = render(<ReminderPicker eventId={evil} />)
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith(
      `/api/calendars/events/${enc}/reminders`, {},
    ))
    const hour = await findByRole('button', { name: '1 hour before' })
    await waitFor(() => expect(hour.getAttribute('aria-pressed')).toBe('true'))
    fireEvent.click(await findByRole('button', { name: '15 min before' }))
    await waitFor(() => expect(apiMock.post).toHaveBeenCalledWith(
      `/api/calendars/events/${enc}/reminders`,
      { minutes_before: 15, occurrence_at: undefined },
    ))
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledTimes(2))
    fireEvent.click(hour)
    await waitFor(() => expect(apiMock.delete).toHaveBeenCalledWith(
      `/api/calendars/events/${enc}/reminders?minutes_before=60`,
    ))
    for (const call of [...apiMock.get.mock.calls, ...apiMock.post.mock.calls, ...apiMock.delete.mock.calls]) {
      expect(call[0]).not.toContain('../')
    }
  })

  it('forgets the signed-out person\'s reminders on logout', async () => {
    apiMock.get.mockResolvedValueOnce({
      reminders: [
        { event_id: 'ev-logout', user_id: 'me', occurrence_at: '', minutes_before: 60, fire_at: '', sent_at: null },
      ],
    })
    const first = render(<ReminderPicker eventId="ev-logout" />)
    const hour = await first.findByRole('button', { name: '1 hour before' })
    await waitFor(() => expect(hour.getAttribute('aria-pressed')).toBe('true'))
    first.unmount()
    resetReminders()
    // The next account's read never answers: nothing of the last
    // person's may show meanwhile.
    apiMock.get.mockReturnValueOnce(new Promise(() => {}))
    const next = render(<ReminderPicker eventId="ev-logout" />)
    const chip = await next.findByRole('button', { name: '1 hour before' })
    expect(chip.getAttribute('aria-pressed')).toBe('false')
  })

  it('a read still in flight at logout does not restore the old rows', async () => {
    let answer!: (v: unknown) => void
    apiMock.get.mockReturnValueOnce(new Promise((r) => { answer = r }))
    const first = render(<ReminderPicker eventId="ev-inflight" />)
    await first.findByRole('button', { name: '1 hour before' })
    first.unmount()
    resetReminders()
    answer({
      reminders: [
        { event_id: 'ev-inflight', user_id: 'me', occurrence_at: '', minutes_before: 60, fire_at: '', sent_at: null },
      ],
    })
    await Promise.resolve()
    await Promise.resolve()
    apiMock.get.mockReturnValueOnce(new Promise(() => {}))
    const next = render(<ReminderPicker eventId="ev-inflight" />)
    const chip = await next.findByRole('button', { name: '1 hour before' })
    expect(chip.getAttribute('aria-pressed')).toBe('false')
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, fireEvent } from '@testing-library/preact'

const { apiMock } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))

vi.mock('@/api', () => ({ api: apiMock }))
vi.mock('@/components/Toast', () => ({ showToast: vi.fn() }))

import { ReminderPicker } from './ReminderPicker'

beforeEach(() => {
  apiMock.get.mockReset()
  apiMock.post.mockReset()
  apiMock.delete.mockReset()
})

describe('ReminderPicker', () => {
  it('fetches reminders on mount', async () => {
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    render(<ReminderPicker eventId="ev-1" />)
    await Promise.resolve()
    expect(apiMock.get).toHaveBeenCalledWith(
      '/api/calendars/events/ev-1/reminders',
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

  it('POSTs when a preset chip is clicked', async () => {
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    apiMock.post.mockResolvedValueOnce({})
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    const { findByText } = render(<ReminderPicker eventId="ev-1" />)
    const chip = await findByText('1 hour before')
    fireEvent.click(chip)
    await Promise.resolve()
    expect(apiMock.post).toHaveBeenCalledWith(
      '/api/calendars/events/ev-1/reminders',
      expect.objectContaining({ minutes_before: 60 }),
    )
  })

  it('removes an active reminder by clicking its chip again', async () => {
    apiMock.get.mockResolvedValueOnce({
      reminders: [
        {
          event_id: 'ev-1',
          user_id: 'me',
          occurrence_at: '',
          minutes_before: 60,
          fire_at: '',
          sent_at: null,
        },
      ],
    })
    apiMock.delete.mockResolvedValueOnce(undefined)
    apiMock.get.mockResolvedValueOnce({ reminders: [] })
    const { findByText } = render(<ReminderPicker eventId="ev-1" />)
    const chip = await findByText('1 hour before')
    fireEvent.click(chip)
    await Promise.resolve()
    expect(apiMock.delete).toHaveBeenCalled()
  })
})

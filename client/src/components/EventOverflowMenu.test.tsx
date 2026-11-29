import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/preact'

vi.mock('@/i18n/i18n', () => ({
  t: (k: string) => k,
}))

const { downloadFile, showToast } = vi.hoisted(() => ({
  downloadFile: vi.fn(),
  showToast: vi.fn(),
}))
vi.mock('@/utils/download', () => ({ downloadFile }))
vi.mock('@/components/Toast', () => ({ showToast }))

import { EventOverflowMenu } from './EventOverflowMenu'

beforeEach(() => {
  downloadFile.mockReset()
  showToast.mockReset()
})

describe('EventOverflowMenu', () => {
  it('hides the export item until the kebab is clicked', () => {
    const { container } = render(<EventOverflowMenu eventId="ev-1" />)
    expect(container.querySelector('.sh-post-menu')).toBeNull()
  })

  it('downloads the .ics with the caller\'s auth, never by a bare link (401 in standalone / ha)', async () => {
    downloadFile.mockResolvedValueOnce(undefined)
    const { container, getByRole } = render(<EventOverflowMenu eventId="ev-1" />)
    fireEvent.click(getByRole('button', { name: 'event.actions' }))
    expect(container.querySelector('a[href*="export.ics"]')).toBeNull()
    const item = getByRole('menuitem', { name: 'event.add_to_calendar' })
    expect(item.tagName).toBe('BUTTON')
    fireEvent.click(item)
    expect(downloadFile).toHaveBeenCalledWith(
      '/api/calendars/events/ev-1/export.ics',
      'event.ics',
    )
    await waitFor(() => expect(container.querySelector('.sh-post-menu')).toBeNull())
    expect(showToast).not.toHaveBeenCalled()
  })

  it('says so when the download fails', async () => {
    downloadFile.mockRejectedValueOnce(new Error('offline'))
    const { getByRole } = render(<EventOverflowMenu eventId="ev-1" />)
    fireEvent.click(getByRole('button', { name: 'event.actions' }))
    fireEvent.click(getByRole('menuitem', { name: 'event.add_to_calendar' }))
    await waitFor(() =>
      expect(showToast).toHaveBeenCalledWith('event.add_to_calendar_failed', 'error'),
    )
  })

  it('escapes the event id in the download path', () => {
    downloadFile.mockResolvedValueOnce(undefined)
    const { getByRole } = render(<EventOverflowMenu eventId="a/b?c" />)
    fireEvent.click(getByRole('button', { name: 'event.actions' }))
    fireEvent.click(getByRole('menuitem', { name: 'event.add_to_calendar' }))
    expect(downloadFile).toHaveBeenCalledWith(
      '/api/calendars/events/a%2Fb%3Fc/export.ics',
      'event.ics',
    )
  })

  it('renders parent-supplied menu items above the export item', () => {
    const { container, getByRole } = render(
      <EventOverflowMenu eventId="ev-1">
        <button role="menuitem" data-testid="extra">Custom</button>
      </EventOverflowMenu>,
    )
    fireEvent.click(getByRole('button', { name: 'event.actions' }))
    const items = container.querySelectorAll('[role=menuitem]')
    // First item is the parent-supplied button, last is the export item.
    expect(items.length).toBe(2)
    expect((items[0] as HTMLElement).getAttribute('data-testid')).toBe('extra')
    expect((items[1] as HTMLElement).textContent).toBe('event.add_to_calendar')
  })
})

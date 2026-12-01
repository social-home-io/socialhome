/**
 * ReminderPicker — the viewer's own reminders for one space event.
 *
 * Mounted on an opened space event (``SpaceCalendarSection``) for every
 * member who can see it, subscribers included: the route only asks for
 * read access, since a reminder is the viewer's own and never federated.
 * Never on household events — they have no reminder route.
 *
 * One row of toggle chips (At start / 15 min / 1 hour / 1 day / 1 week
 * before): a press sets that reminder, a second press removes it. A
 * preset whose time has already passed for this occurrence isn't
 * offered (it would only fire at once). A reminder set some other way
 * (another offset) shows as a pressed chip of its own, so it can still
 * be removed. Recurring events pass ``occurrenceAt`` — the server keys
 * reminders per occurrence and refuses a series without it.
 */
import { useEffect, useRef } from 'preact/hooks'
import { signal } from '@preact/signals'
import { api } from '@/api'
import { showToast } from '@/components/Toast'
import { t } from '@/i18n/i18n'
import type { EventReminder } from '@/types'

export interface ReminderPickerProps {
  eventId: string
  /** Optional occurrence_at; recurring events MUST pass it (server
   *  rejects without it). Non-recurring may omit. */
  occurrenceAt?: string | null
  /** When the occurrence starts (ISO): presets already past are hidden. */
  startsAt?: string
}

interface Preset {
  minutes: number
  i18nKey: string
}

const PRESETS: Preset[] = [
  { minutes: 0,    i18nKey: 'event.reminder.preset.at_start' },
  { minutes: 15,   i18nKey: 'event.reminder.preset.fifteen_min' },
  { minutes: 60,   i18nKey: 'event.reminder.preset.one_hour' },
  { minutes: 1440, i18nKey: 'event.reminder.preset.one_day' },
  { minutes: 10080,i18nKey: 'event.reminder.preset.one_week' },
]
const PRESET_MINUTES = new Set(PRESETS.map((p) => p.minutes))

function key(eventId: string, occurrenceAt: string | null | undefined) {
  return occurrenceAt ? `${eventId}@${occurrenceAt}` : eventId
}

const remindersByEvent = signal<Record<string, EventReminder[]>>({})
/** Bumped on logout so a read still in flight can't refill the cache. */
let generation = 0

/** Forget the signed-out person's reminders (wired via ``onLogout`` in
 *  ``main.tsx``): the cache is keyed by event only, so the next account
 *  in this tab would otherwise see them as pressed chips. */
export function resetReminders(): void {
  generation += 1
  remindersByEvent.value = {}
}

async function refresh(eventId: string, occurrenceAt?: string | null) {
  const k = key(eventId, occurrenceAt)
  const gen = generation
  try {
    const params: Record<string, string> = {}
    if (occurrenceAt) params.occurrence_at = occurrenceAt
    const res = await api.get<{ reminders: EventReminder[] }>(
      `/api/calendars/events/${encodeURIComponent(eventId)}/reminders`,
      params,
    )
    if (gen !== generation) return
    remindersByEvent.value = {
      ...remindersByEvent.value,
      [k]: res.reminders ?? [],
    }
  } catch {
    // Keep what we last knew: blanking it would show a set reminder as
    // unset, so its next tap would re-add instead of remove.
    if (gen === generation && !(k in remindersByEvent.value)) {
      remindersByEvent.value = { ...remindersByEvent.value, [k]: [] }
    }
  }
}

export function ReminderPicker({ eventId, occurrenceAt, startsAt }: ReminderPickerProps) {
  const k = key(eventId, occurrenceAt)
  const busy = useRef(false)

  useEffect(() => {
    void refresh(eventId, occurrenceAt)
  }, [eventId, occurrenceAt])

  const rows = remindersByEvent.value[k] ?? []
  const setMinutes = new Set(rows.map((r) => r.minutes_before))
  const startMs = startsAt ? Date.parse(startsAt) : NaN
  const now = Date.now()
  const chips = [
    ...PRESETS
      .filter((p) =>
        setMinutes.has(p.minutes)
        || Number.isNaN(startMs)
        || startMs - p.minutes * 60_000 > now)
      .map((p) => ({ minutes: p.minutes, label: t(p.i18nKey) })),
    ...[...setMinutes]
      .filter((m) => !PRESET_MINUTES.has(m))
      .map((m) => ({ minutes: m, label: humanizeMinutes(m) })),
  ].sort((a, b) => a.minutes - b.minutes)

  // One toggle at a time: a second tap before the first one's refresh
  // lands would act on the stale pressed state (a repeat POST / DELETE
  // and a second toast). Not ``disabled`` — that would drop keyboard focus.
  const toggle = async (minutes: number, on: boolean) => {
    if (busy.current) return
    busy.current = true
    try {
      if (on) {
        const params = new URLSearchParams({ minutes_before: String(minutes) })
        if (occurrenceAt) params.set('occurrence_at', occurrenceAt)
        await api.delete(
          `/api/calendars/events/${encodeURIComponent(eventId)}/reminders?${params.toString()}`,
        )
      } else {
        await api.post(`/api/calendars/events/${encodeURIComponent(eventId)}/reminders`, {
          minutes_before: minutes,
          occurrence_at: occurrenceAt ?? undefined,
        })
      }
      showToast(t(on ? 'event.reminder.removed' : 'event.reminder.added'), 'success')
      await refresh(eventId, occurrenceAt)
    } catch (e) {
      const msg = (e as Error)?.message || t('event.reminder.failed')
      showToast(msg, 'error')
    } finally {
      busy.current = false
    }
  }

  return (
    <section class="sh-reminder-picker" aria-label={t('event.reminder.aria')}>
      <h4 class="sh-reminder-picker-heading">
        <span aria-hidden="true">🔔</span> {t('event.reminder.heading')}
      </h4>
      <p class="sh-reminder-picker-help">{t('event.reminder.help')}</p>
      <div class="sh-reminder-presets" role="group" aria-label={t('event.reminder.presets_aria')}>
        {chips.map((c) => {
          const on = setMinutes.has(c.minutes)
          return (
            <button
              key={c.minutes}
              type="button"
              class={`sh-reminder-chip${on ? ' sh-reminder-chip--active' : ''}`}
              aria-pressed={on}
              onClick={() => { void toggle(c.minutes, on) }}
            >
              {c.label}
            </button>
          )
        })}
      </div>
    </section>
  )
}

function humanizeMinutes(n: number): string {
  if (n === 0) return t('event.reminder.preset.at_start')
  if (n < 60) return t('event.reminder.minutes_label', { n: String(n) })
  if (n < 1440) {
    const hours = Math.round(n / 60)
    return t('event.reminder.hours_label', { n: String(hours) })
  }
  if (n < 10080) {
    const days = Math.round(n / 1440)
    return t('event.reminder.days_label', { n: String(days) })
  }
  const weeks = Math.round(n / 10080)
  return t('event.reminder.weeks_label', { n: String(weeks) })
}

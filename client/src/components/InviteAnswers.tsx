/**
 * Answers to a personal-calendar invite (§23.60), in an opened event on
 * the household calendar.
 *
 * Two sides of one invite, one route (``/api/calendars/events/{id}/rsvp``
 * and ``…/rsvps``, the same as a space event's):
 *
 * * **The invitee** — on their own copy of another household's invite
 *   (``origin: 'remote_invite'``) — answers Going / Maybe / Can't make it
 *   and can withdraw the answer. The answer goes to the organiser's
 *   household only.
 * * **The organiser's household** — on its own event that asked for
 *   answers — sees who answered what, and who hasn't yet, live: an answer
 *   stored or withdrawn re-reads the list (``calendar.rsvp_updated``).
 *
 * Names of invitees come from the paired-household people list
 * (``/api/calendars/invitees``), the same one the invite was picked from.
 *
 * Whether the invitee may answer comes from the server (``can_answer`` /
 * ``answer_refused`` on ``…/rsvps``), never re-derived here: a protected
 * account answers only a household it may message (the DM rule), so on
 * any other invite the buttons stay visible but off, with the reason.
 */
import { useEffect, useState } from 'preact/hooks'
import { api } from '@/api'
import { apiErrorMessage } from '@/apiErrors'
import { Button } from '@/components/Button'
import { showToast } from '@/components/Toast'
import { t } from '@/i18n/i18n'
import { currentUser } from '@/store/auth'
import { findInvitee, loadCalendarInvitees } from '@/store/calendarInvitees'
import type { CalendarEvent } from '@/types'
import { storedEventId } from '@/utils/calendar'
import { ws } from '@/ws'

type Answer = 'going' | 'maybe' | 'declined'

const ANSWERS: Array<{ status: Answer; emoji: string }> = [
  { status: 'going', emoji: '✅' },
  { status: 'maybe', emoji: '🤔' },
  { status: 'declined', emoji: '❌' },
]

interface Props {
  event: CalendarEvent
  /** ``answer``: the viewer is the invitee on their own copy.
   *  ``review``: the viewer's household organised it. */
  mode: 'answer' | 'review'
  /** The event has ended: answers can no longer change. */
  ended: boolean
}

export function InviteAnswers({ event, mode, ended }: Props) {
  const id = storedEventId(event)
  // user_id → answer; ``undefined`` while loading or after a failed load.
  const [answers, setAnswers] = useState<Record<string, Answer> | undefined>(undefined)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [busy, setBusy] = useState<Answer | 'withdraw' | null>(null)
  // Why the viewer can't answer (the server's refusal code), or ``null``.
  const [refused, setRefused] = useState<string | null>(null)
  const headingId = `sh-invite-answers-${id}`
  const reasonId = `sh-invite-answers-reason-${id}`

  useEffect(() => {
    let live = true
    // A new event (or a retry) starts from nothing: never show the
    // previous event's answers while this one loads.
    setAnswers(undefined)
    setFailed(false)
    setRefused(null)
    if (mode === 'review') void loadCalendarInvitees()
    // Only the newest read lands (a re-read can overtake an earlier one).
    let latest = 0
    let loaded = false
    const read = () => {
      const n = ++latest
      api.get(`/api/calendars/events/${encodeURIComponent(id)}/rsvps`)
        .then((body) => {
          if (!live || n !== latest) return
          const reply = body as {
            rsvps?: Array<{ user_id: string; status: Answer }>
            can_answer?: boolean
            answer_refused?: string | null
          } | null
          const rows = reply?.rsvps ?? []
          loaded = true
          // A frame's re-read can land after a failed first load.
          setFailed(false)
          setAnswers(Object.fromEntries(rows.map(r => [r.user_id, r.status])))
          setRefused(reply?.can_answer === false ? (reply.answer_refused ?? 'INVITE_ANSWER_REFUSED') : null)
        })
        // A failed re-read keeps the list it showed; the next frame or a
        // reopen reads again.
        .catch(() => { if (live && n === latest && !loaded) setFailed(true) })
    }
    read()
    // The organiser's open view stays live: an answer stored or withdrawn
    // on this household sends ``calendar.rsvp_updated`` naming the event
    // (ids only), and the list re-reads without a loading flash.
    const off = mode === 'review'
      ? ws.on('calendar.rsvp_updated', (e) => {
          if ((e.data as { event_id?: string } | null)?.event_id === id) read()
        })
      : undefined
    return () => {
      live = false
      off?.()
    }
  }, [id, mode, attempt])

  // A failed load is not "nobody answered": say so, and offer a retry.
  const loadFailed = failed && (
    <p class="sh-invite-answers__error" role="status">
      {t('event.answers.load_failed')}{' '}
      <Button variant="ghost" onClick={() => setAttempt(n => n + 1)}>
        {t('common.try_again')}
      </Button>
    </p>
  )

  if (mode === 'review') {
    const people = event.attendees ?? []
    return (
      <section class="sh-invite-answers" aria-labelledby={headingId}>
        <h4 id={headingId} class="sh-invite-answers__heading">{t('event.answers.heading')}</h4>
        {loadFailed}
        {answers === undefined && !failed && (
          <p class="sh-invite-answers__loading" aria-busy="true">{t('common.loading')}</p>
        )}
        {answers !== undefined && (
          <ul class="sh-invite-answers__list">
            {people.map((uid) => {
              const status = answers[uid]
              return (
                <li key={uid} class="sh-invite-answers__row">
                  <span class="sh-invite-answers__name">
                    {findInvitee(uid)?.display_name || t('event.answers.guest')}
                  </span>
                  <span
                    class={`sh-event-status-pill${status ? ` sh-event-status-pill--${status}` : ''}`}
                  >
                    {status ? t(`event.answers.${status}`) : t('event.answers.no_answer')}
                  </span>
                </li>
              )
            })}
          </ul>
        )}
      </section>
    )
  }

  // The viewer's own answer — keyed by their id, never "the row there".
  const me = currentUser.value?.user_id ?? ''
  const mine = answers?.[me] ?? null
  const answer = async (status: Answer) => {
    setBusy(status)
    try {
      await api.post(`/api/calendars/events/${encodeURIComponent(id)}/rsvp`, { status })
      setAnswers({ ...answers, [me]: status })
      showToast(t(`event.rsvp.${status}_toast`), 'success')
    } catch (err) {
      showToast((err as Error)?.message ?? t('event.rsvp.failed'), 'error')
    } finally {
      setBusy(null)
    }
  }
  const withdraw = async () => {
    setBusy('withdraw')
    try {
      await api.delete(`/api/calendars/events/${encodeURIComponent(id)}/rsvp`)
      const rest = { ...answers }
      delete rest[me]
      setAnswers(rest)
      showToast(t('event.rsvp.withdrawn_toast'), 'success')
    } catch (err) {
      showToast((err as Error)?.message ?? t('event.rsvp.failed'), 'error')
    } finally {
      setBusy(null)
    }
  }
  // The same words the refused answer would show (one code → text map).
  const reason = refused !== null
    ? apiErrorMessage(403, `/api/calendars/events/${id}/rsvp`, { code: refused })
    : null
  return (
    <>
      {loadFailed}
      <div
        class="sh-event-rsvp"
        role="group"
        aria-label={t('event.rsvp.aria')}
        aria-describedby={reason && !ended ? reasonId : undefined}
      >
        {ANSWERS.map(({ status, emoji }) => (
          <Button
            key={status}
            variant={mine === status ? 'primary' : 'secondary'}
            aria-pressed={mine === status}
            loading={busy === status}
            disabled={ended || reason !== null || answers === undefined || busy !== null}
            title={ended ? t('event.has_ended_tooltip') : (reason ?? undefined)}
            onClick={() => void answer(status)}
          >
            <span aria-hidden="true">{emoji}</span> {t(`event.rsvp.${status}`)}
          </Button>
        ))}
        {mine && !ended && (
          <Button
            variant="ghost"
            loading={busy === 'withdraw'}
            disabled={busy !== null || reason !== null}
            onClick={() => void withdraw()}
          >
            {t('event.rsvp.withdraw')}
          </Button>
        )}
      </div>
      {reason && !ended && (
        <p id={reasonId} class="sh-invite-answers__reason">{reason}</p>
      )}
    </>
  )
}

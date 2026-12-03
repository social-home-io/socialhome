-- 0162 — a one-off personal event's invite answers follow its start.
--
-- ``calendar_event_rsvps`` (answers to a cross-household personal-calendar
-- invite) is keyed per occurrence (``occurrence_at``) like
-- ``space_calendar_rsvps``; for a one-off event the key is its start.
-- Moving a one-off event rewrote ``calendar_events.start_dt`` and nothing
-- else, on the organiser's household (its edit) and on the invitee's (the
-- ``remote_invite`` mirror taking ``PERSONAL_CALENDAR_EVENT_UPDATED``).
-- Every answer stayed under the old start, so an answer given after the
-- move became a SECOND row for the same person, and clearing it after the
-- move left the old answer standing on both sides.
--
-- The same rules as 0161 (space events), on the personal tables:
--
-- 1. Trigger ``calendar_events_rsvps_follow_start`` — when a one-off event
--    (no ``rrule`` before or after the write) moves its start, the answers
--    under the OLD start move to the new one; per person the one under
--    the old start wins over a stray under the new date. ``save_event``
--    is an upsert and its ``DO UPDATE`` arm fires the trigger, so every
--    writer reaches it: ``CalendarService.update_event`` / a create taken
--    as an update, and the inbound invite handler refreshing a mirror.
--    Each household derives the same rows from the update it already gets:
--    nothing new on the wire. Rows under any other date are never touched.
-- 2. Repair: for each one-off event, a person with no answer under its
--    start gets their newest answer from under another start re-keyed to
--    it. Nothing is deleted.
--
-- A recurring series is not re-keyed (its answers name dates of their
-- own). Personal events have no reminders table and no tombstones (a
-- delete removes the row; its answers cascade).
--
-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every code path that touches these rows. All SQL lives in
--       ``SqliteCalendarRepo`` (``save_event`` — used by
--       ``CalendarService.create_event`` / ``update_event`` /
--       ``_apply_create_as_update``, the inbound
--       ``PERSONAL_CALENDAR_EVENT_*`` handler and the space-RSVP mirror
--       bridge (``mirrored_from`` rows carry no answers);
--       ``upsert_rsvp`` / ``remove_rsvp`` / ``list_rsvps``, which now
--       resolve a one-off event's key in the same statement so an answer
--       sent before a move and delivered after it lands on the moved
--       start). The backup and the data export name a ``calendar_rsvps``
--       table that does not exist, so neither copies these rows today
--       (pre-existing; a separate fix). Writers of answers:
--       ``CalendarService.set_rsvp`` / ``clear_rsvp`` (invitee), the
--       inbound default ``tentative`` and ``PERSONAL_CALENDAR_RSVP_*``
--       (organiser). Existing triggers on ``calendar_events`` (0100 bound
--       shape) keep working: this trigger never writes a bound.
--   (2) Non-migration alternatives considered and rejected: re-keying in
--       ``CalendarService.update_event`` (the organiser only — the
--       invitee's mirror moves through the inbound handler, two writers
--       to keep in step, and the rows already orphaned stay); a new
--       federation event carrying the re-key (traffic for something each
--       household derives from the update it already gets); matching by
--       event id alone at read time (every reader must remember it, the
--       duplicate rows stay on disk).
--   (3) Smallest change: one trigger and a re-key of only the rows an
--       earlier move stranded (no delete). No column, no index (the rows
--       are found by the existing ``idx_calendar_event_rsvps_event``).

CREATE TRIGGER calendar_events_rsvps_follow_start
AFTER UPDATE OF start_dt ON calendar_events
WHEN NEW.start_dt <> OLD.start_dt
 AND COALESCE(OLD.rrule, '') = ''
 AND COALESCE(NEW.rrule, '') = ''
BEGIN
    DELETE FROM calendar_event_rsvps
     WHERE event_id = NEW.id
       AND occurrence_at = NEW.start_dt
       AND EXISTS (
           SELECT 1 FROM calendar_event_rsvps k
            WHERE k.event_id = NEW.id
              AND k.user_id = calendar_event_rsvps.user_id
              AND k.occurrence_at = OLD.start_dt
       );
    UPDATE calendar_event_rsvps
       SET occurrence_at = NEW.start_dt
     WHERE event_id = NEW.id AND occurrence_at = OLD.start_dt;
END;

-- Repair: the newest stranded answer of a person with none under the start.
UPDATE calendar_event_rsvps
   SET occurrence_at = (
       SELECT e.start_dt FROM calendar_events e
        WHERE e.id = calendar_event_rsvps.event_id
   )
 WHERE EXISTS (
         SELECT 1 FROM calendar_events e
          WHERE e.id = calendar_event_rsvps.event_id
            AND COALESCE(e.rrule, '') = ''
            AND e.start_dt <> calendar_event_rsvps.occurrence_at
       )
   AND NOT EXISTS (
         SELECT 1 FROM calendar_event_rsvps k
          JOIN calendar_events e ON e.id = k.event_id
          WHERE k.event_id = calendar_event_rsvps.event_id
            AND k.user_id = calendar_event_rsvps.user_id
            AND k.occurrence_at <> calendar_event_rsvps.occurrence_at
            AND (
                k.occurrence_at = e.start_dt
                OR k.updated_at > calendar_event_rsvps.updated_at
                OR (
                    k.updated_at = calendar_event_rsvps.updated_at
                    AND k.occurrence_at > calendar_event_rsvps.occurrence_at
                )
            )
       );

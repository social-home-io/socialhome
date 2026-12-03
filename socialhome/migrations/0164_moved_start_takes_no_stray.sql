-- 0164 — a one-off event's start moving onto a date takes no stray there.
--
-- The 0161 (space) and 0162 (personal invite) triggers move a one-off
-- event's answers (and space reminders) from its old start to its new
-- one. A row already under the NEW date can only be a stray — an older
-- move's, or a dropped series rule's answer for that date: while the event
-- is one-off, every writer stores its answers under the current start.
-- The triggers dropped such a row only for a person who also had an answer
-- under the old start to carry over; a person with none kept it, and the
-- move made it their answer (and their reminder) — an answer they may
-- never have given for this event (review M1 of #1459).
--
-- Here both triggers clear every row under the new date before the old
-- start's rows move there, with one rule for both tables so they can't
-- drift (SQLite has no shared trigger body). Everything else is as in
-- 0161 / 0162. No repair: a stray already promoted by an earlier move
-- can't be told from a real answer.
--
-- Accepted: rows a series rule left under a date are cleared once a
-- one-off move lands on that date, so an editor who adds a rule, moves,
-- drops the rule and moves back can clear the event's answers. Anyone who
-- may edit an event may delete it (answers and all) anyway, so this
-- grants nothing new; under 0161 / 0162 those rows would instead have
-- turned into answers people never gave.
--
-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every path to these rows. All SQL is in
--       ``SqliteSpaceCalendarRepo`` / ``SqliteCalendarRepo``: writers
--       (``upsert_rsvp``, ``flush_pending_rsvps``, the sync receiver's
--       ``_persist_rsvps``, reminders) key a one-off event's rows by its
--       stored start (``_OCCURRENCE_KEY``), so nothing live sits under any
--       other date; readers already ignore such rows (``_ANSWERS_EVENT``).
--       The triggers are the only code that moves rows between dates.
--   (2) Non-migration alternatives considered and rejected: filtering the
--       stray at read time (every reader, sync export and the reminder
--       scheduler would have to tell a moved-onto stray from the answer
--       under the start — they share one key); deleting strays in
--       ``save_event`` (Python on one writer; the inbound mirror update,
--       sync and moderation release would each need it).
--   (3) Smallest change: the same two triggers, one DELETE simpler each.
--       No table, column or index; the strays it removes were invisible
--       until the move would have shown them.

DROP TRIGGER IF EXISTS space_calendar_events_rsvps_follow_start;
DROP TRIGGER IF EXISTS calendar_events_rsvps_follow_start;

CREATE TRIGGER space_calendar_events_rsvps_follow_start
AFTER UPDATE OF start_dt ON space_calendar_events
WHEN NEW.start_dt <> OLD.start_dt
 AND OLD.start_dt <> ''
 AND NEW.start_dt <> ''
 AND NEW.deleted_at IS NULL
 AND COALESCE(OLD.rrule, '') = ''
 AND COALESCE(NEW.rrule, '') = ''
BEGIN
    DELETE FROM space_calendar_rsvps
     WHERE event_id = NEW.id AND occurrence_at = NEW.start_dt;
    UPDATE space_calendar_rsvps
       SET occurrence_at = NEW.start_dt
     WHERE event_id = NEW.id AND occurrence_at = OLD.start_dt;
    DELETE FROM space_calendar_rsvp_reminders
     WHERE event_id = NEW.id AND occurrence_at = NEW.start_dt;
    UPDATE space_calendar_rsvp_reminders
       SET occurrence_at = NEW.start_dt,
           fire_at = COALESCE(
               strftime(
                   '%Y-%m-%dT%H:%M:%S+00:00',
                   NEW.start_dt,
                   printf('-%d minutes', minutes_before)
               ),
               fire_at
           ),
           sent_at = CASE
               WHEN julianday(NEW.start_dt, printf('-%d minutes', minutes_before))
                    IS NULL
                    THEN COALESCE(sent_at, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
               WHEN julianday(NEW.start_dt, printf('-%d minutes', minutes_before))
                    > julianday('now') THEN NULL
               WHEN sent_at IS NULL AND julianday(NEW.start_dt) <= julianday('now')
                    THEN strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
               ELSE sent_at
           END
     WHERE event_id = NEW.id AND occurrence_at = OLD.start_dt;
END;

CREATE TRIGGER calendar_events_rsvps_follow_start
AFTER UPDATE OF start_dt ON calendar_events
WHEN NEW.start_dt <> OLD.start_dt
 AND COALESCE(OLD.rrule, '') = ''
 AND COALESCE(NEW.rrule, '') = ''
BEGIN
    DELETE FROM calendar_event_rsvps
     WHERE event_id = NEW.id AND occurrence_at = NEW.start_dt;
    UPDATE calendar_event_rsvps
       SET occurrence_at = NEW.start_dt
     WHERE event_id = NEW.id AND occurrence_at = OLD.start_dt;
END;

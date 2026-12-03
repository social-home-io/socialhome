-- 0161 — a one-off space event's RSVPs and reminders follow its start.
--
-- ``space_calendar_rsvps`` and ``space_calendar_rsvp_reminders`` are keyed
-- per occurrence (``occurrence_at``) so a recurring series takes an answer
-- per date; for a one-off event the key is its start (``start_dt``). Moving
-- a one-off event rewrote ``start_dt`` and nothing else: every answer stayed
-- under the old start, so the going list emptied, a capped event counted its
-- seats from zero (the next "going" got a seat already taken) and the
-- waitlist promoted nobody — on the host and on every member household,
-- which apply the same ``SPACE_CALENDAR_EVENT_UPDATED`` / sync record. Its
-- reminders kept firing at the old time.
--
-- 1. Trigger ``space_calendar_events_rsvps_follow_start`` — when a live
--    one-off event (no ``rrule`` before or after the write) moves its start,
--    the RSVPs and reminders under the OLD start move to the new one: one
--    answer per person — the one under the old start, the live answer; a row
--    under the new start can only be a stray (a dropped series rule's date,
--    an older move), since every answer to a one-off event is stored under
--    its start — and one reminder per person and offset; a reminder's
--    ``fire_at`` is recomputed from the new start (UTC), armed again if that
--    time is ahead, closed if the event itself has passed (or the instant
--    is out of SQLite's date range). Every writer reaches it — a local edit,
--    the live inbound update, the §25.6 sync receiver, a moderation release
--    — so the host and each household derive the same rows from the event
--    update they already get: nothing new on the wire. Rows under any other
--    date are never touched, so an edit that drops and restores a series'
--    rule (any writer may edit an event) loses no per-date answer.
-- 2. Repair: for each live one-off event, a person with no answer under its
--    start gets their newest answer from under another start re-keyed to it
--    (likewise the newest reminder per offset). Nothing is deleted: any
--    other stray row stays as unseen as it was.
--
-- A recurring series is not re-keyed: its answers name dates of their own,
-- and moving the series is a new set of dates; an answer for a date the
-- series no longer has stays unseen (as before).
--
-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every code path that touches these rows. All SQL lives in
--       ``SqliteSpaceCalendarRepo`` (``save_event`` — the upsert every
--       event writer uses: ``SpaceCalendarService.update_event`` / create,
--       the inbound ``SPACE_CALENDAR_EVENT_*`` handler, the sync receiver,
--       the moderation release; ``upsert_rsvp`` / ``remove_rsvp`` /
--       ``list_rsvps``, which now resolve a one-off event's key in the same
--       statement so an answer sent before a move and delivered after it
--       lands on the moved start; the reminder methods) plus the whole-table
--       backup dump / restore and the per-user data export (rows copied as
--       they are). Triggers already on these tables: 0085 (a tombstone drops
--       the RSVPs — this trigger skips tombstones), 0086 / 0146 (sync stamps:
--       a re-keyed RSVP marks its event changed, as any RSVP write does),
--       0100 (bound shape — the trigger and the repair never write a
--       bound). ``pending_federated_rsvps`` is not touched: its rows are
--       applied through ``upsert_rsvp``, which keys them. A row left under
--       another date is no answer to a one-off event: ``list_rsvps`` reads
--       only the one under its start, so no reader counts, exports, syncs
--       or "drops" a stray (a drop would resolve to the start's row).
--   (2) Non-migration alternatives considered and rejected: re-keying in
--       ``SpaceCalendarService.update_event`` (the host only — every
--       receiving household applies the move through the inbound handler or
--       the sync receiver, three writers to keep in step, and the rows
--       already orphaned stay); a new federation event carrying the re-key
--       (fan-out for something every household can derive from the update
--       it already gets); matching RSVPs to a one-off event by event id
--       alone at read time (every reader must remember it, reminders still
--       fire at the old time, the orphaned rows stay on disk).
--   (3) Smallest change: one trigger and a re-key of only the rows an
--       earlier move stranded (no delete). No column, no index (the rows
--       are found by the existing ``(event_id, …)`` keys), no rewrite of a
--       row that is already right.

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
     WHERE event_id = NEW.id
       AND occurrence_at = NEW.start_dt
       AND EXISTS (
           SELECT 1 FROM space_calendar_rsvps k
            WHERE k.event_id = NEW.id
              AND k.user_id = space_calendar_rsvps.user_id
              AND k.occurrence_at = OLD.start_dt
       );
    UPDATE space_calendar_rsvps
       SET occurrence_at = NEW.start_dt
     WHERE event_id = NEW.id AND occurrence_at = OLD.start_dt;
    DELETE FROM space_calendar_rsvp_reminders
     WHERE event_id = NEW.id
       AND occurrence_at = NEW.start_dt
       AND EXISTS (
           SELECT 1 FROM space_calendar_rsvp_reminders k
            WHERE k.event_id = NEW.id
              AND k.user_id = space_calendar_rsvp_reminders.user_id
              AND k.minutes_before = space_calendar_rsvp_reminders.minutes_before
              AND k.occurrence_at = OLD.start_dt
       );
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

-- Repair: the newest stranded answer of a person with none under the start.
UPDATE space_calendar_rsvps
   SET occurrence_at = (
       SELECT e.start_dt FROM space_calendar_events e
        WHERE e.id = space_calendar_rsvps.event_id
   )
 WHERE EXISTS (
         SELECT 1 FROM space_calendar_events e
          WHERE e.id = space_calendar_rsvps.event_id
            AND COALESCE(e.rrule, '') = ''
            AND e.start_dt <> ''
            AND e.deleted_at IS NULL
            AND e.start_dt <> space_calendar_rsvps.occurrence_at
       )
   AND NOT EXISTS (
         SELECT 1 FROM space_calendar_rsvps k
          JOIN space_calendar_events e ON e.id = k.event_id
          WHERE k.event_id = space_calendar_rsvps.event_id
            AND k.user_id = space_calendar_rsvps.user_id
            AND k.occurrence_at <> space_calendar_rsvps.occurrence_at
            AND (
                k.occurrence_at = e.start_dt
                OR k.updated_at > space_calendar_rsvps.updated_at
                OR (
                    k.updated_at = space_calendar_rsvps.updated_at
                    AND k.occurrence_at > space_calendar_rsvps.occurrence_at
                )
            )
       );

-- … and the newest stranded reminder per offset, timed from the start.
UPDATE space_calendar_rsvp_reminders
   SET occurrence_at = (
           SELECT e.start_dt FROM space_calendar_events e
            WHERE e.id = space_calendar_rsvp_reminders.event_id
       ),
       fire_at = COALESCE(
           (SELECT strftime(
                       '%Y-%m-%dT%H:%M:%S+00:00',
                       e.start_dt,
                       printf('-%d minutes', space_calendar_rsvp_reminders.minutes_before)
                   )
              FROM space_calendar_events e
             WHERE e.id = space_calendar_rsvp_reminders.event_id),
           fire_at
       ),
       sent_at = (
           SELECT CASE
               WHEN julianday(e.start_dt, printf('-%d minutes', space_calendar_rsvp_reminders.minutes_before))
                    IS NULL
                    THEN COALESCE(space_calendar_rsvp_reminders.sent_at,
                                  strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
               WHEN julianday(e.start_dt, printf('-%d minutes', space_calendar_rsvp_reminders.minutes_before))
                    > julianday('now') THEN NULL
               WHEN space_calendar_rsvp_reminders.sent_at IS NULL
                    AND julianday(e.start_dt) <= julianday('now')
                    THEN strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
               ELSE space_calendar_rsvp_reminders.sent_at
           END
             FROM space_calendar_events e
            WHERE e.id = space_calendar_rsvp_reminders.event_id
       )
 WHERE EXISTS (
         SELECT 1 FROM space_calendar_events e
          WHERE e.id = space_calendar_rsvp_reminders.event_id
            AND COALESCE(e.rrule, '') = ''
            AND e.start_dt <> ''
            AND e.deleted_at IS NULL
            AND e.start_dt <> space_calendar_rsvp_reminders.occurrence_at
       )
   AND NOT EXISTS (
         SELECT 1 FROM space_calendar_rsvp_reminders k
          JOIN space_calendar_events e ON e.id = k.event_id
          WHERE k.event_id = space_calendar_rsvp_reminders.event_id
            AND k.user_id = space_calendar_rsvp_reminders.user_id
            AND k.minutes_before = space_calendar_rsvp_reminders.minutes_before
            AND k.occurrence_at <> space_calendar_rsvp_reminders.occurrence_at
            AND (
                k.occurrence_at = e.start_dt
                OR k.occurrence_at > space_calendar_rsvp_reminders.occurrence_at
            )
       );

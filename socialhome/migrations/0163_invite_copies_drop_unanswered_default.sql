-- 0163 — an invitee's copy of a personal-calendar invite holds only
-- answers the invitee gave.
--
-- On receipt of a cross-household invite with ``rsvp_enabled``, the
-- inbound handler stored a ``tentative`` in the invitee's name on their
-- ``remote_invite`` copy. It was never sent, so the organiser never saw
-- it; now that invitees answer in the app, the copy would show "Maybe"
-- to someone who never answered. The handler no longer writes it, and
-- this drops the ones already stored. Until this release nothing else
-- could write an answer on a copy (``CalendarService.set_rsvp`` had no
-- caller), so every ``tentative`` there is that default.
--
-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every code path that touches these rows. All SQL is in
--       ``SqliteCalendarRepo``. Writers of ``calendar_event_rsvps``: the
--       inbound receipt default (removed in this change),
--       ``CalendarService.set_rsvp`` / ``clear_rsvp`` (no caller before
--       this change; now the invitee's own answer, on their copy), and
--       ``PERSONAL_CALENDAR_RSVP_*`` on the organiser's ``local`` event
--       (untouched here). Readers: ``list_rsvps`` (now the
--       ``GET …/rsvps`` route). The 0162 trigger and repair key rows by
--       start and never read status. Backup / export name a
--       ``calendar_rsvps`` table that does not exist (pre-existing).
--   (2) Non-migration alternatives considered and rejected: hiding a
--       ``tentative`` on a copy at read time (it can't tell the default
--       from a real "maybe", and a real one would vanish); leaving the
--       rows (the invitee sees an answer they never gave, the organiser
--       sees none — the two households disagree).
--   (3) Smallest change: one ``DELETE`` of the default status on copies
--       only. No schema change.

DELETE FROM calendar_event_rsvps
 WHERE status = 'tentative'
   AND event_id IN (
       SELECT id FROM calendar_events WHERE origin = 'remote_invite'
   );

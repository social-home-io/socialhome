-- 0166 — the federated RSVP buffer is keyed by space as well.
--
-- ``pending_federated_rsvps`` holds an inbound RSVP whose event has not
-- arrived yet (or whose date a series' rule does not have yet), with the
-- space the §24.11 pipeline gated its sender on (0056). Its key was
-- ``(event_id, user_id, occurrence_at)`` without the space, and the upsert
-- refuses to rewrite a row of another space — so the first row buffered for
-- a key held it, and an answer for the same key gated on the event's real
-- space was dropped until gc (7 days). A household gated on another space
-- the same person sits in (that space's host relaying for them, say) could
-- so strand that person's answer (Fable F6, #1469). With the space in the
-- key each space's row waits on its own; the flush already drains only the
-- event's own space, so another space's row is never applied and ages out.
--
-- Rebuilt with the 0001 columns plus 0056's ``space_id`` in the same order;
-- the one change is the key (and ``space_id`` NOT NULL, which the key
-- needs to be one row per key). SQLite cannot change a PRIMARY KEY in
-- place: the documented create → copy → drop → rename
-- (https://sqlite.org/lang_altertable.html, "Making Other Kinds Of Table
-- Schema Changes"), as 0065. The table has no index, no trigger and no
-- foreign key in or out.
--
-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every code path that touches this data: the repo's
--       ``buffer_pending_rsvp`` (upsert, per-person bound),
--       ``drop_pending_rsvp`` and ``flush_pending_rsvps`` (both already
--       space-scoped), ``gc_pending_rsvps`` (by age, any space), the
--       callers in ``federation_inbound/space_content.py`` and
--       ``federation/sync/space/receive_calendar.py`` (always pass the
--       gated space), the whole-table backup / restore
--       (``backup_service``, by column name) and the data export
--       (``data_export_service``). 0089 deletes from it once; no trigger
--       writes it.
--   (2) Non-migration alternatives considered and rejected: letting the
--       upsert take over another space's row (the other space's household
--       could then overwrite a pending answer of this space — the exact
--       write 0056 fenced off); keeping the refusal (the bug). The key is
--       the invariant, so it lives in the schema.
--   (3) Smallest possible change: one key, every row and value kept as
--       is (an unstamped row takes its own ``received_at`` as its stamp),
--       no new column. The rows dropped are 0056's legacy NULL-space
--       rows, which no flush ever applies and gc removes anyway.

-- One transaction: the runner's ``executescript`` runs in autocommit, so
-- without it a run killed between the DROP and the RENAME would leave no
-- buffer table and a half-built one that fails every later start. Re-run
-- safe as well: killed after COMMIT but before ``schema_version`` records
-- it, the next start rebuilds the (already new-shaped) table again.
BEGIN;

DROP TABLE IF EXISTS pending_federated_rsvps_0166;

CREATE TABLE pending_federated_rsvps_0166 (
    event_id      TEXT NOT NULL,
    user_id       TEXT NOT NULL,
    occurrence_at TEXT NOT NULL,
    status        TEXT NOT NULL CHECK(
        status IN ('going','maybe','declined','requested','waitlist','removed')
    ),
    updated_at    TEXT NOT NULL,
    received_at   TEXT NOT NULL DEFAULT (datetime('now')),
    space_id      TEXT NOT NULL,
    PRIMARY KEY (event_id, user_id, occurrence_at, space_id)
);

INSERT INTO pending_federated_rsvps_0166(
    event_id, user_id, occurrence_at, status, updated_at, received_at, space_id
)
-- A row buffered unstamped ('') takes its arrival as its stamp, as a new
-- unstamped answer is stamped now (``answer_stamp``) — the flush would
-- otherwise stamp it at flush time and let it beat a newer stored answer.
SELECT event_id, user_id, occurrence_at, status,
       CASE WHEN updated_at = ''
            THEN replace(received_at, ' ', 'T') || '+00:00'
            ELSE updated_at END,
       received_at, space_id
  FROM pending_federated_rsvps
 WHERE space_id IS NOT NULL;

DROP TABLE pending_federated_rsvps;

ALTER TABLE pending_federated_rsvps_0166 RENAME TO pending_federated_rsvps;

COMMIT;

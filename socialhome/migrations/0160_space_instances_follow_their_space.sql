-- 0160 — a space's ``space_instances`` rows go with the space.
--
-- ``space_instances`` has no foreign key to ``spaces`` (0001 left its
-- cleanup to "the delete-space code path"), but the owner's dissolve
-- (``SpaceService.dissolve_space`` → ``SqliteSpaceRepo.purge``) never
-- removed them: every dissolved space left its member households' rows
-- behind. ``instance_in_any_space`` therefore kept answering "yes" for those
-- households, so a link-joined household's §D2b seat (its session keys) was
-- never revoked, and its first row in a new space never ran the mesh version
-- announcement (#1447). Only the unjoined-stub purge dropped them by hand.
--
-- CLAUDE.md "audit before a migration":
--   (1) Audited: rows are written by the seating / roster paths
--       (``add_space_instance``) and read by every space fan-out, the sync
--       scheduler, the §D2b orphan check, the media outbox prune and the
--       member directory; the only space deletes are
--       ``SqliteSpaceRepo.purge`` (owner dissolve, unjoined-stub purge) and
--       migration 0155 (follow-only mirrors with no rows by its own filter).
--       A row whose space is gone is read by nothing that wants it.
--   (2) Alternatives rejected: deleting the rows in ``purge`` alone fixes
--       future dissolves but leaves the rows already on disk (and every
--       later writer must remember it); joining ``spaces`` in every reader
--       leaves the rows in place and spreads the rule over many queries.
--   (3) Smallest change: one DELETE of rows that name no space, and one
--       trigger so a deleted space takes its rows along — no table rebuild
--       (adding a foreign key would need one), no column change.

DELETE FROM space_instances
 WHERE NOT EXISTS (SELECT 1 FROM spaces s WHERE s.id = space_instances.space_id);

CREATE TRIGGER IF NOT EXISTS spaces_delete_drops_space_instances
AFTER DELETE ON spaces
BEGIN
    DELETE FROM space_instances WHERE space_id = OLD.id;
END;

-- 0166 — a guardian link names an active guardian (§CP.A1 / §CP.A2).
--
-- ``add_guardian`` refuses an inactive guardian (#1466, 422), but
-- deprovisioning a guardian (``UserService.deprovision`` /
-- ``deprovision_ha_user`` → ``SqliteUserRepo.soft_delete``, ``state =
-- 'inactive'``) left their links in place: re-provisioning the same
-- username (``UserService.provision`` reactivates the row, same
-- ``user_id``) handed back every guardianship without an admin choosing
-- it, and the row kept granting ``is_guardian_of`` while they were gone.
--
-- The rule, at the one place every writer passes through:
--   * a link's guardian is active (``users.state = 'active'``);
--   * a guardian leaving the active state ends their links — coming back
--     restores none.
-- Inactive is ``state`` alone: ``soft_delete`` sets it with
-- ``deleted_at`` / ``grace_until``, reactivation clears all three, and the
-- CHECK allows only 'active' / 'inactive'. The hard delete after the grace
-- period already cascades (``ON DELETE CASCADE``).
--
-- Repair: links of a guardian who is already inactive are dropped — they
-- would come back into force on reactivation; nothing else reads them.

-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every path to these rows. ``cp_guardians`` SQL is in
--       ``SqliteCpRepo`` (``add_guardian`` / ``remove_guardian`` / the
--       readers) and the two gallery reads; the backup restores the table
--       after ``users`` (a refused row is logged and skipped, per row) —
--       see 0165. ``users.state`` is written by ``SqliteUserRepo.soft_delete``
--       and by the full-row upsert ``SqliteUserRepo.save`` (``state =
--       excluded.state``; the reactivation in ``UserService.provision``
--       goes through it), so a trigger on ``UPDATE OF state`` covers both.
--   (2) Non-migration alternatives considered and rejected: deleting the
--       links in ``UserService.deprovision`` (two deprovision entry points
--       plus the upsert, and ``UserService`` holds no CP repo); a "guardian
--       still active" check in each ``is_guardian_of`` reader (the same
--       drift 0165 removed).
--   (3) Smallest change: a DELETE of the links of inactive guardians, one
--       AFTER UPDATE trigger, and an insert/update refusal mirroring 0165's.
--       No table, column or index.

DELETE FROM cp_guardians
 WHERE guardian_user_id IN (
        SELECT user_id FROM users WHERE state <> 'active');

CREATE TRIGGER users_inactive_ends_guardianships
AFTER UPDATE OF state ON users
WHEN NEW.state <> 'active'
BEGIN
    DELETE FROM cp_guardians WHERE guardian_user_id = NEW.user_id;
END;

CREATE TRIGGER cp_guardians_only_active_guardian_insert
BEFORE INSERT ON cp_guardians
WHEN EXISTS (
    SELECT 1 FROM users
     WHERE user_id = NEW.guardian_user_id AND state <> 'active')
BEGIN
    SELECT RAISE(ABORT, 'cp_guardians: a guardian is an active person');
END;

CREATE TRIGGER cp_guardians_only_active_guardian_update
BEFORE UPDATE OF guardian_user_id ON cp_guardians
WHEN EXISTS (
    SELECT 1 FROM users
     WHERE user_id = NEW.guardian_user_id AND state <> 'active')
BEGIN
    SELECT RAISE(ABORT, 'cp_guardians: a guardian is an active person');
END;

-- 0166 — a guardian link names an active guardian, and a protected
-- account is not an admin (§CP.A1 / §CP.A2).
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
--
-- A protected account is not an admin. A protected admin could lift its
-- own protection (and so the blocks its guardians set), or promote an
-- accomplice — or create a new admin — who lifts it. So no row may become
-- both: ``users.is_admin = 1`` and ``child_protection_enabled = 1`` is
-- refused when an UPDATE would newly produce it (promoting a protected
-- person, protecting an admin). ``ChildProtectionService.enable_protection``
-- and ``UserService.set_admin`` refuse first (422); ``provision`` and the
-- platform bootstraps (standalone admin, HA owner, setup mirror) never
-- promote a protected row. The last admin can't be demoted, so a household
-- can't protect its way out of having an admin.
-- No repair of a row that is already both: demoting it could leave a
-- household without an admin. Such a legacy row keeps every other write
-- (the user upsert rewrites ``is_admin`` on each save, so the trigger only
-- fires on a new combination), and it carries no admin rights anywhere:
-- ``AuthContext.from_user`` gives a protected account no admin flag and the
-- §CP gates (``_is_household_admin``) refuse it. No INSERT trigger: a new
-- person is never created protected, and refusing such a row in a backup
-- restore would drop that person and everything that is theirs.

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
--       ``users.is_admin`` is written by ``SqliteUserRepo.set_admin`` / ``save``,
--       the standalone admin bootstrap, the HAOS owner bootstrap and the
--       setup admin mirror (each now leaves a protected row's flag alone);
--       the flag is read through ``AuthContext`` (sessions) and
--       ``SqliteCpRepo.is_admin`` (§CP gates). A "not protected" check in
--       those two readers is kept too — it covers the legacy rows.
--   (3) Smallest change: a DELETE of the links of inactive guardians, one
--       AFTER UPDATE trigger, an insert/update refusal mirroring 0165's, and
--       one BEFORE UPDATE refusal on ``users``. No table, column or index.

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

CREATE TRIGGER users_protected_is_no_admin
BEFORE UPDATE OF is_admin, child_protection_enabled ON users
WHEN NEW.is_admin = 1 AND NEW.child_protection_enabled = 1
 AND NOT (OLD.is_admin = 1 AND OLD.child_protection_enabled = 1)
BEGIN
    SELECT RAISE(ABORT, 'users: a protected account is not an admin');
END;

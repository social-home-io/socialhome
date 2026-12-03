-- 0167 — a guardian link names an active guardian, and a protected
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
-- promote a protected row. The last usable admin (active, not protected)
-- can't be demoted or deprovisioned (409 ``LAST_ADMIN``), so a household
-- always keeps one.
--
-- Repair of the rows that are already both (released builds allowed it):
--   * where the household has another usable admin, the protected one is
--     demoted (``is_admin = 0``) and stays protected;
--   * where it has none, demoting would leave nobody to run the household,
--     so the protection is lifted instead, as ``disable_protection`` does
--     (``child_protection_enabled = 0``, ``is_minor = 0``,
--     ``declared_age = NULL``; 0165's trigger ends the guardian links).
--     Nothing enforceable is lost: on the released build that admin could
--     lift its own protection at any time. What a migration can't do is
--     what ``disable_protection`` does at runtime besides the columns —
--     tell paired households the account's full profile again; that
--     follows on the account's next profile update.
--   * any row still both (an inactive one) is demoted.
-- ``BackupService`` applies the same rule to a restored archive, so a
-- pre-0167 backup can't bring the state back. The BEFORE UPDATE trigger
-- still lets a row that is both keep its other writes (the user upsert
-- rewrites ``is_admin`` on every save); after the repair none is left, and
-- ``AuthContext.from_user`` / the §CP gates refuse one regardless. No
-- INSERT trigger: a new person is never created protected, and refusing
-- such a row in a restore would drop that person and all that is theirs.
--
-- One definition of active: ``state = 'active' AND deleted_at IS NULL``
-- (``User.is_active``; sign-in, the admin count and the §CP gates use it).
-- An older HAOS boot reactivated its owner with ``state = 'active'`` but
-- left ``deleted_at`` / ``grace_until``; those rows are completed here.

-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every path to these rows. ``cp_guardians`` SQL is in
--       ``SqliteCpRepo`` (``add_guardian`` / ``remove_guardian`` / the
--       readers) and the two gallery reads; the backup restores the table
--       after ``users`` (a refused row is logged and skipped, per row) —
--       see 0165. ``users.state`` is written by ``SqliteUserRepo.soft_delete``
--       and by the full-row upsert ``SqliteUserRepo.save`` (``state =
--       excluded.state``; the reactivation in ``UserService.provision``
--       goes through it) and by the HAOS owner bootstrap, so a trigger on
--       ``UPDATE OF state`` covers them. ``users.is_admin`` is written by
--       ``SqliteUserRepo.set_admin`` / ``save``, the standalone admin
--       bootstrap, the HAOS owner bootstrap and the setup admin mirror
--       (each leaves a protected row's flag alone); it is read through
--       ``AuthContext`` (sessions), ``SqliteCpRepo.is_admin`` (§CP gates)
--       and ``SqliteUserRepo.count_usable_admins`` (the last-admin guard).
--   (2) Non-migration alternatives considered and rejected: deleting the
--       links in ``UserService.deprovision`` (two deprovision entry points
--       plus the upsert, and ``UserService`` holds no CP repo); a "guardian
--       still active" check in each ``is_guardian_of`` reader (the same
--       drift 0165 removed); leaving protected admins in place behind
--       read-side checks (``is_admin`` is read in many services — a
--       household whose only admin was protected had no usable admin).
--   (3) Smallest change: three repair UPDATEs, a DELETE and an audit
--       INSERT, one AFTER UPDATE trigger, an insert/update refusal
--       mirroring 0165's, and two BEFORE UPDATE refusals on ``users`` (no
--       protected admin; keep a usable admin). No table, column or index.
--
-- Re-run safe: each trigger (and the temp table) is dropped if it exists
-- before it is created, and the repairs are idempotent, so a start that
-- crashed after this script ran but before ``schema_version`` recorded it
-- applies it again cleanly.

UPDATE users SET deleted_at = NULL, grace_until = NULL
 WHERE state = 'active' AND deleted_at IS NOT NULL;

DELETE FROM cp_guardians
 WHERE guardian_user_id IN (
        SELECT user_id FROM users WHERE state <> 'active');

-- Whether the household has a usable admin, decided once: the lift below
-- makes rows usable, which must not change the answer for the next row.
DROP TABLE IF EXISTS temp.m0167_no_usable_admin;
CREATE TEMP TABLE m0167_no_usable_admin AS
SELECT NOT EXISTS (
    SELECT 1 FROM users
     WHERE is_admin = 1 AND child_protection_enabled = 0
       AND state = 'active' AND deleted_at IS NULL) AS none_left;

-- The lift is written to each account's guardian audit log (shown to its
-- admins), as a guardian action would be.
INSERT INTO guardian_audit_log(id, guardian_id, minor_id, action, detail)
SELECT lower(hex(randomblob(16))), 'system', user_id, 'protection_lifted',
       '{"reason": "migration 0167: a protected account is not an admin, and this was the household''s only admin"}'
  FROM users
 WHERE is_admin = 1 AND child_protection_enabled = 1
   AND state = 'active' AND deleted_at IS NULL
   AND (SELECT none_left FROM m0167_no_usable_admin) = 1;

UPDATE users
   SET child_protection_enabled = 0, is_minor = 0, declared_age = NULL
 WHERE is_admin = 1 AND child_protection_enabled = 1
   AND state = 'active' AND deleted_at IS NULL
   AND (SELECT none_left FROM m0167_no_usable_admin) = 1;

UPDATE users SET is_admin = 0
 WHERE is_admin = 1 AND child_protection_enabled = 1;

DROP TABLE m0167_no_usable_admin;

DROP TRIGGER IF EXISTS users_inactive_ends_guardianships;
CREATE TRIGGER users_inactive_ends_guardianships
AFTER UPDATE OF state ON users
WHEN NEW.state <> 'active'
BEGIN
    DELETE FROM cp_guardians WHERE guardian_user_id = NEW.user_id;
END;

DROP TRIGGER IF EXISTS cp_guardians_only_active_guardian_insert;
CREATE TRIGGER cp_guardians_only_active_guardian_insert
BEFORE INSERT ON cp_guardians
WHEN EXISTS (
    SELECT 1 FROM users
     WHERE user_id = NEW.guardian_user_id AND state <> 'active')
BEGIN
    SELECT RAISE(ABORT, 'cp_guardians: a guardian is an active person');
END;

DROP TRIGGER IF EXISTS cp_guardians_only_active_guardian_update;
CREATE TRIGGER cp_guardians_only_active_guardian_update
BEFORE UPDATE OF guardian_user_id ON cp_guardians
WHEN EXISTS (
    SELECT 1 FROM users
     WHERE user_id = NEW.guardian_user_id AND state <> 'active')
BEGIN
    SELECT RAISE(ABORT, 'cp_guardians: a guardian is an active person');
END;

DROP TRIGGER IF EXISTS users_protected_is_no_admin;
CREATE TRIGGER users_protected_is_no_admin
BEFORE UPDATE OF is_admin, child_protection_enabled ON users
WHEN NEW.is_admin = 1 AND NEW.child_protection_enabled = 1
 AND NOT (OLD.is_admin = 1 AND OLD.child_protection_enabled = 1)
BEGIN
    SELECT RAISE(ABORT, 'users: a protected account is not an admin');
END;

-- The household keeps a usable admin (active, admin, not protected): no
-- UPDATE may take the last one away — demote, deprovision, or mark deleted.
-- ``UserService`` checks first (409 ``LAST_ADMIN``); this holds under two
-- concurrent changes too (the check was check-then-act). It judges an
-- UPDATE only: no production path DELETEs a ``users`` row or rewrites one
-- with INSERT OR REPLACE (deprovisioning is a soft delete), so those are
-- accepted as out of reach. Only a change
-- away from being a usable admin is judged, so a household before setup
-- (no admin yet) and every promotion pass.
DROP TRIGGER IF EXISTS users_keep_a_usable_admin;
CREATE TRIGGER users_keep_a_usable_admin
BEFORE UPDATE OF is_admin, state, deleted_at, child_protection_enabled ON users
WHEN OLD.is_admin = 1 AND OLD.child_protection_enabled = 0
 AND OLD.state = 'active' AND OLD.deleted_at IS NULL
 AND NOT (NEW.is_admin = 1 AND NEW.child_protection_enabled = 0
          AND NEW.state = 'active' AND NEW.deleted_at IS NULL)
 AND NOT EXISTS (
     SELECT 1 FROM users
      WHERE user_id <> OLD.user_id
        AND is_admin = 1 AND child_protection_enabled = 0
        AND state = 'active' AND deleted_at IS NULL)
BEGIN
    SELECT RAISE(ABORT, 'users: the last usable admin stays');
END;

-- Existing pairs keep what they see (owner 2026-12-03). A protected account
-- is hidden from a household until an admin allows it — no
-- ``peer_user_visibility`` row means hidden for her — but only households
-- paired (or re-paired: an unpair drops the rows) after this update start
-- that way. Before it, no row meant visible, so on every pair confirmed now
-- each protected account gets the explicit allow that says the same thing.
-- Insert only: a row an admin set (a hide included) is never changed, adults
-- get none (no row = visible for them), a pair still pending starts hidden
-- when it confirms. A space seat (``source = 'space_session'``) isn't a
-- pair and gets none: it carries no switch, so when it is upgraded to a
-- pair (in place) she starts hidden there. Runs after the protected-admin
-- repair, so a lifted account gets no row. Re-run safe (INSERT OR IGNORE on the primary key).
INSERT OR IGNORE INTO peer_user_visibility(instance_id, user_id, visible)
SELECT ri.id, u.user_id, 1
  FROM remote_instances ri
  JOIN users u ON u.child_protection_enabled = 1
 WHERE ri.status = 'confirmed' AND ri.source = 'manual';

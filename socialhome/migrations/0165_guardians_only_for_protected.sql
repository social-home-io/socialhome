-- 0165 — a guardian link only joins an unprotected person to a protected
-- account of this household (§CP.A1 / §CP.A2).
--
-- ``add_guardian`` stored a link to any local person, and
-- ``disable_protection`` kept the links once protection was lifted. A
-- link is all most guardian rights ask for (``is_guardian_of``): the
-- holder could still read an adult's DM list and contacts, spaces and
-- guardian audit log, set blocks that would come back into force with
-- protection, and turning protection on again restored every earlier
-- guardian without an admin choosing them. Kick and the §CP.F2 leave
-- already asked "still a protected minor" (#1462); the rest did not.
--
-- The rule, at the one place every writer passes through:
--   * a link names a protected account (``child_protection_enabled = 1``)
--     and a guardian who is not protected, never the same person;
--   * lifting an account's protection ends its guardians' links;
--   * protecting a person ends the links that make them a guardian.
-- ``ChildProtectionService`` checks the same rule first (a clear 422) and
-- tells each guardian whose link ended (``CpGuardianRemoved``).
--
-- A guardian block (``cp_minor_blocks``) is a guardian's decision for a
-- protected account, read only while the account is protected: it ends
-- with the protection too, so re-protecting starts with no block an
-- earlier guardian set (Fable review), and only a protected account can
-- have one.
--
-- Repair: the links and blocks that break the rule are dropped. Links
-- grant rights over an adult (or a guardian who is a protected child),
-- blocks of an unprotected account are inert; keeping either would bring
-- it back on re-protection.
--
-- CLAUDE.md "audit before a migration":
--
--   (1) Audited every path to these rows. SQL is in ``SqliteCpRepo``
--       (``add_guardian`` / ``remove_guardian`` / the readers) and the two
--       gallery reads (``_ALBUM_VISIBLE_TO_SQL``, ``get_album_audience``,
--       which already join on ``child_protection_enabled = 1``); the
--       backup restores the table after ``users`` (a refused row is
--       logged and skipped, per row). The flag is written by
--       ``SqliteCpRepo.enable_protection`` / ``disable_protection`` only:
--       the full-row user upsert (``SqliteUserRepo.save``) no longer writes
--       the protection columns, so a stale save can't flip it. Blocks are
--       read only through joins on ``child_protection_enabled = 1``
--       (``cp_repo``'s pair / counterpart / household reads). Readers:
--       ``is_guardian_of`` (blocks, the Parent Dashboard lists, audit
--       logs, kick), ``list_guardians`` (app requests, the realtime §CP
--       fan-out, the guardians endpoint), ``list_minors_for_guardian``.
--   (2) Non-migration alternatives considered and rejected: a "still
--       protected" check in every reader (eight call sites in four
--       services, and the next reader forgets it — #1462 added it to two);
--       deleting the links in ``disable_protection`` only (the upsert is a
--       second writer of the flag, and nothing would refuse a bad insert).
--   (3) Smallest change: two DELETEs of the rows that break the rule and
--       five triggers. No table, column or index.

DELETE FROM cp_guardians
 WHERE minor_user_id = guardian_user_id
    OR minor_user_id NOT IN (
        SELECT user_id FROM users WHERE child_protection_enabled = 1)
    OR guardian_user_id IN (
        SELECT user_id FROM users WHERE child_protection_enabled = 1);

DELETE FROM cp_minor_blocks
 WHERE minor_user_id NOT IN (
        SELECT user_id FROM users WHERE child_protection_enabled = 1);

CREATE TRIGGER cp_minor_blocks_only_for_protected_insert
BEFORE INSERT ON cp_minor_blocks
WHEN NOT EXISTS (
      SELECT 1 FROM users
       WHERE user_id = NEW.minor_user_id AND child_protection_enabled = 1)
BEGIN
    SELECT RAISE(ABORT, 'cp_minor_blocks: only a protected account has guardian blocks');
END;

CREATE TRIGGER cp_guardians_only_for_protected_insert
BEFORE INSERT ON cp_guardians
WHEN NEW.minor_user_id = NEW.guardian_user_id
  OR NOT EXISTS (
      SELECT 1 FROM users
       WHERE user_id = NEW.minor_user_id AND child_protection_enabled = 1)
  OR EXISTS (
      SELECT 1 FROM users
       WHERE user_id = NEW.guardian_user_id AND child_protection_enabled = 1)
BEGIN
    SELECT RAISE(ABORT,
        'cp_guardians: a guardian is an unprotected person of a protected account');
END;

CREATE TRIGGER cp_guardians_only_for_protected_update
BEFORE UPDATE OF minor_user_id, guardian_user_id ON cp_guardians
WHEN NEW.minor_user_id = NEW.guardian_user_id
  OR NOT EXISTS (
      SELECT 1 FROM users
       WHERE user_id = NEW.minor_user_id AND child_protection_enabled = 1)
  OR EXISTS (
      SELECT 1 FROM users
       WHERE user_id = NEW.guardian_user_id AND child_protection_enabled = 1)
BEGIN
    SELECT RAISE(ABORT,
        'cp_guardians: a guardian is an unprotected person of a protected account');
END;

CREATE TRIGGER users_protection_lifted_ends_guardians
AFTER UPDATE OF child_protection_enabled ON users
WHEN OLD.child_protection_enabled = 1 AND NEW.child_protection_enabled = 0
BEGIN
    DELETE FROM cp_guardians WHERE minor_user_id = NEW.user_id;
    DELETE FROM cp_minor_blocks WHERE minor_user_id = NEW.user_id;
END;

CREATE TRIGGER users_protected_ends_guardianships
AFTER UPDATE OF child_protection_enabled ON users
WHEN OLD.child_protection_enabled = 0 AND NEW.child_protection_enabled = 1
BEGIN
    DELETE FROM cp_guardians WHERE guardian_user_id = NEW.user_id;
END;

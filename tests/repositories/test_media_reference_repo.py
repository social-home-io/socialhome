"""Tests for the media-reference live-set query (orphan-sweep safety net)."""

import pytest

from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.space_media_fields import space_media_columns
from socialhome.domain.space_media_ref import space_page_media_name
from socialhome.repositories import media_reference_repo as mrr
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.page_repo import encode_side_body

pytestmark = pytest.mark.asyncio


async def test_empty_db_returns_empty_set(db):
    """The query must run against every source table without error."""
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.referenced_basenames() == set()


async def test_collects_basenames_from_every_source(db):
    # Parents to satisfy FKs.
    await db.enqueue(
        "INSERT INTO users(user_id, display_name) VALUES('u1', 'U1')",
    )
    await db.enqueue("INSERT INTO conversations(id, type) VALUES('c1', 'dm')")
    await db.enqueue("INSERT INTO gallery_albums(id, name) VALUES('al1', 'A')")
    await db.enqueue(
        "INSERT INTO highlights(id, author_user_id, highlight_date, expires_at) "
        "VALUES('h1', 'u1', '2026-01-01', '2099-01-01T00:00:00+00:00')",
    )

    # One media-bearing row per source (URLs in the stored api/media/ form).
    await db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id, "
        "media_url) VALUES('m1', 'c1', 'u1', 'api/media/dm.webp')",
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, media_url) "
        "VALUES('fp1', 'u1', 'image', '/api/media/feedsingle.webp?v=2')",
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, image_urls_json) "
        "VALUES('fp2', 'u1', 'image', "
        '\'["api/media/feed1.webp", "api/media/feed2.webp"]\')',
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, "
        "filename, thumbnail_filename, width, height) "
        "VALUES('gi1', 'al1', 'u1', 'photo', 'gal.webp', 'galt.webp', 1, 1)",
    )
    await db.enqueue(
        "INSERT INTO highlight_frames(id, highlight_id, sequence, frame_type, "
        "media_url) VALUES('hf1', 'h1', 1, 'image', 'api/media/hl.webp')",
    )
    await db.enqueue(
        "INSERT INTO moments(id, author_user_id, origin_instance_id, expires_at, "
        "media_url) VALUES('mo1', 'u1', 'self', '2099-01-01T00:00:00+00:00', "
        "'api/media/mom.webp')",
    )

    repo = SqliteMediaReferenceRepo(db)
    names = await repo.referenced_basenames()
    assert names == {
        "dm.webp",
        "feedsingle.webp",  # leading slash + ?query stripped
        "feed1.webp",
        "feed2.webp",
        "gal.webp",
        "galt.webp",
        "hl.webp",
        "mom.webp",
    }


async def _seed_parents(db) -> None:
    await db.enqueue(
        "INSERT INTO users(user_id, username, display_name) VALUES('u1', 'u1', 'U1')",
    )
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key) VALUES('sp1', 'S', 'self', 'u1', 'k')",
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type) VALUES('fp0', 'u1', 'text')",
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type) "
        "VALUES('sp0', 'sp1', 'u1', 'text')",
    )
    await db.enqueue(
        "INSERT INTO calendars(id, name, owner_username) VALUES('cal1', 'C', 'u1')",
    )


async def test_collects_the_remaining_media_sources(db):
    """Comments, bazaar listings, calendar / page covers, task attachments
    and drafts reference media too — none of them may be swept."""
    await _seed_parents(db)
    await _host_here(db)  # a space page's own names count on its host
    stmts = [
        (
            "INSERT INTO post_comments(id, post_id, author, media_url) "
            "VALUES('c1', 'fp0', 'u1', 'api/media/fcomment.webp')"
        ),
        (
            "INSERT INTO space_post_comments(id, post_id, author, media_url) "
            "VALUES('c2', 'sp0', 'u1', 'api/media/scomment.webp')"
        ),
        (
            "INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode, "
            "title, end_time, currency, image_urls_json) VALUES('sp0', 'sp1', 'u1', "
            "'fixed', 'T', '2099-01-01', 'USD', '[\"api/media/bazaar.webp\"]')"
        ),
        (
            "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt, "
            "created_by, cover_url) VALUES('e1', 'cal1', 'S', '2026-01-01T00:00:00+00:00', "
            "'2026-01-02T00:00:00+00:00', 'u1', '/api/media/calcover.webp')"
        ),
        (
            "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, "
            "end_dt, created_by, cover_url) VALUES('e2', 'sp1', 'S', '2026-01-01T00:00:00+00:00', "
            "'2026-01-02T00:00:00+00:00', 'u1', '/api/media/spcalcover.webp')"
        ),
        (
            "INSERT INTO pages(id, title, created_by, cover_image_url) "
            "VALUES('pg1', 'P', 'u1', 'api/media/pagecover.webp')"
        ),
        (
            "INSERT INTO space_pages(id, space_id, title, created_by, cover_image_url) "
            "VALUES('pg2', 'sp1', 'P', 'u1', 'api/media/spagecover.webp')"
        ),
        (
            "INSERT INTO page_edit_history(id, page_id, title, content, edited_by, "
            "version, cover_image_url) VALUES('h1', 'pg1', 'P', '', 'u1', 1, "
            "'api/media/oldcover.webp')"
        ),
        (
            "INSERT INTO task_attachments(id, task_id, uploaded_by, url, filename, "
            "mime, size_bytes) VALUES('a1', 't1', 'u1', 'api/media/attach.pdf', "
            "'report.pdf', 'application/pdf', 1)"
        ),
        (
            "INSERT INTO post_drafts(id, username, context, media_url) "
            "VALUES('d1', 'u1', 'feed', 'api/media/draft.webp')"
        ),
    ]
    for sql in stmts:
        await db.enqueue(sql)
    repo = SqliteMediaReferenceRepo(db)
    expected = {
        "fcomment.webp",
        "scomment.webp",
        "bazaar.webp",
        "calcover.webp",
        "spcalcover.webp",
        "pagecover.webp",
        "spagecover.webp",
        "oldcover.webp",
        "attach.pdf",
        "draft.webp",
    }
    referenced = await repo.referenced_basenames()
    # v_82: a space page's files also count under their page-scoped names.
    assert {n for n in referenced if not n.startswith("sp-")} == expected
    for name in expected:
        assert await repo.is_referenced(name), name


async def test_is_referenced_matches_the_whole_file_name(db):
    await _seed_parents(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url) "
        "VALUES('p1', 'sp1', 'u1', 'image', 'api/media/abc_1.webp')",
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json) "
        "VALUES('p2', 'sp1', 'u1', 'image', '[\"api/media/x.webp\"]')",
    )
    await db.enqueue("INSERT INTO gallery_albums(id, name) VALUES('al1', 'A')")
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, "
        "filename, thumbnail_filename, width, height) "
        "VALUES('gi1', 'al1', 'u1', 'photo', 'gal.webp', 'galt.webp', 1, 1)",
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.is_referenced("abc_1.webp")
    assert await repo.is_referenced("x.webp")
    assert await repo.is_referenced("galt.webp")
    # A substring, or a LIKE wildcard, is not a match.
    assert not await repo.is_referenced("c_1.webp")
    assert not await repo.is_referenced("abc%.webp")
    assert not await repo.is_referenced("abcx1.webp")
    assert not await repo.is_referenced("")


async def test_a_deleted_post_no_longer_references_its_images(db):
    """Soft delete clears ``media_url`` and ``link_preview_json`` but keeps
    ``image_urls_json`` (and ``file_meta_json``); a deleted row must not pin
    the files forever."""
    await _seed_parents(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json, "
        "deleted) VALUES('p1', 'sp1', 'u1', 'image', '[\"api/media/gone.webp\"]', 1)",
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, image_urls_json, deleted) "
        "VALUES('f1', 'u1', 'image', '[\"api/media/fgone.webp\"]', 1)",
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.is_referenced("gone.webp")
    assert not await repo.is_referenced("fgone.webp")
    assert await repo.referenced_basenames() == set()


async def test_link_preview_images_are_referenced(db):
    """The re-encoded link-preview image a post carries is live media — the
    orphan sweep must not delete it, nor may deleting one of two posts that
    share it."""
    await _seed_parents(db)
    rows = [
        (
            "feed_posts",
            "f1",
            '{"url": "https://e.example/", "thumbnail_url": "api/media/lp_1.webp"}',
        ),
        (
            "space_posts",
            "p1",
            '{"url": "https://e.example/", "thumbnail_url": "api/media/lp_2.webp"}',
        ),
        # A preview without an image, and a corrupt value, reference nothing.
        ("space_posts", "p2", '{"url": "https://e.example/"}'),
        ("space_posts", "p3", "not json lp_2.webp"),
    ]
    for table, pid, value in rows:
        if table == "feed_posts":
            await db.enqueue(
                "INSERT INTO feed_posts(id, author, type, link_preview_json) "
                "VALUES(?, 'u1', 'text', ?)",
                (pid, value),
            )
        else:
            await db.enqueue(
                "INSERT INTO space_posts(id, space_id, author, type, "
                "link_preview_json) VALUES(?, 'sp1', 'u1', 'text', ?)",
                (pid, value),
            )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.referenced_basenames() == {"lp_1.webp", "lp_2.webp"}
    assert await repo.is_referenced("lp_1.webp")
    assert await repo.is_referenced("lp_2.webp")
    assert not await repo.is_referenced("lp_.webp")


async def test_pending_moderation_payloads_keep_their_media(db):
    """A queued post's images are referenced only by its queue payload until
    it is approved (up to 7 days) — the orphan sweep must keep them; once the
    item is decided the payload no longer counts."""
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp', 'S', 'i', 'o', 'aa')"
    )
    payload = (
        '{"entity": "post", "image_urls": ["api/media/pend1.webp",'
        ' "/api/media/pend2.webp?exp=1&sig=x"],'
        ' "attachments": {"bazaar": {"image_urls": ["api/media/listing.webp"]}}}'
    )
    for item_id, status in (("m1", "pending"), ("m2", "rejected")):
        await db.enqueue(
            "INSERT INTO space_moderation_queue(id, space_id, feature, action,"
            " submitted_by, payload_json, expires_at, status)"
            " VALUES(?, 'sp', 'posts', 'create', 'u', ?, '2099-01-01', ?)",
            (
                item_id,
                payload.replace("pend", "pend" if status == "pending" else "gone"),
                status,
            ),
        )
    repo = SqliteMediaReferenceRepo(db)
    names = await repo.referenced_basenames()
    assert {"pend1.webp", "pend2.webp", "listing.webp"} <= names
    assert "gone1.webp" not in names
    assert await repo.is_referenced("pend2.webp")
    assert await repo.is_referenced("listing.webp")
    assert not await repo.is_referenced("gone1.webp")
    assert not await repo.is_referenced("pend")


# ─── may_reference: who may name a file in a write ───────────────────────


async def _people(db):
    for uid, name in (("u1", "ann"), ("u2", "tom"), ("u3", "lea")):
        await db.enqueue(
            "INSERT INTO users(user_id, username, display_name) VALUES(?, ?, ?)",
            (uid, name, name),
        )


async def test_an_unreferenced_file_is_free_to_name(db):
    await _people(db)
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("fresh.webp", "u3")
    assert not await repo.may_reference("", "u3")


async def test_a_private_album_file_only_by_its_uploader(db):
    await _people(db)
    await db.enqueue(
        "INSERT INTO gallery_albums(id, name, owner_user_id, audience)"
        " VALUES('al', 'Gifts', 'u1', 'chosen')"
    )
    await db.enqueue(
        "INSERT INTO gallery_album_audience(album_id, user_id) VALUES('al', 'u2')"
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height)"
        " VALUES('gi', 'al', 'u1', 'photo', 'p.webp', 'pt.webp', 1, 1)"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("p.webp", "u1")
    assert not await repo.may_reference("p.webp", "u2")  # chosen, not uploader
    assert not await repo.may_reference("pt.webp", "u3")  # the thumbnail too


async def test_a_household_or_space_album_file(db):
    await _people(db)
    await db.enqueue(
        "INSERT INTO gallery_albums(id, name, owner_user_id) VALUES('al', 'A', 'u1')"
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height)"
        " VALUES('gi', 'al', 'u1', 'photo', 'h.webp', 'ht.webp', 1, 1)"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("h.webp", "u3")


async def test_a_chat_attachment_only_by_its_members(db):
    await _people(db)
    await db.enqueue("INSERT INTO conversations(id, type) VALUES('c1', 'dm')")
    for name in ("ann", "tom"):
        await db.enqueue(
            "INSERT INTO conversation_members(conversation_id, username) VALUES('c1', ?)",
            (name,),
        )
    await db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " media_url) VALUES('m1', 'c1', 'u1', 'api/media/dm.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("dm.webp", "u2")
    assert not await repo.may_reference("dm.webp", "u3")


async def test_a_file_seen_through_any_row_may_be_named(db):
    """A DM attachment also posted to the feed: anyone at home may."""
    await _people(db)
    await db.enqueue("INSERT INTO conversations(id, type) VALUES('c1', 'dm')")
    await db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " media_url) VALUES('m1', 'c1', 'u1', 'api/media/both.webp')"
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, image_urls_json)"
        " VALUES('fp', 'u1', 'image', '[\"api/media/both.webp\"]')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("both.webp", "u3")


async def test_own_moment_highlight_draft_and_pending_item(db):
    await _people(db)
    await db.enqueue(
        "INSERT INTO moments(id, author_user_id, origin_instance_id, expires_at,"
        " media_url) VALUES('mo', 'u1', 'self', '2099-01-01T00:00:00+00:00',"
        " 'api/media/mom.webp')"
    )
    await db.enqueue(
        "INSERT INTO highlights(id, author_user_id, highlight_date, expires_at)"
        " VALUES('h1', 'u1', '2026-01-01', '2099-01-01T00:00:00+00:00')"
    )
    await db.enqueue(
        "INSERT INTO highlight_frames(id, highlight_id, sequence, frame_type,"
        " media_url) VALUES('hf', 'h1', 1, 'image', 'api/media/hl.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    for name in ("mom.webp", "hl.webp"):
        assert await repo.may_reference(name, "u1")
        assert not await repo.may_reference(name, "u3")


async def _queue_item(
    db,
    item_id: str,
    status: str,
    name: str,
    by: str = "u1",
    expires: str = "2099-01-01T00:00:00+00:00",
):
    await db.enqueue(
        "INSERT OR IGNORE INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp', 'S', 'i', 'ann', ?)",
        ("ab" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_moderation_queue(id, space_id, feature, action,"
        " submitted_by, payload_json, expires_at, status)"
        " VALUES(?, 'sp', 'calendar', 'create', ?, ?, ?, ?)",
        (item_id, by, f'{{"cover_url": "api/media/{name}"}}', expires, status),
    )


@pytest.mark.parametrize("status", ["pending", "approved"])
async def test_a_submitter_names_their_own_held_file_while_it_is_released(db, status):
    """Regression: the approve claims the item (``approved``) BEFORE the
    apply re-checks its files for the submitter, and only a *pending*
    item counted as theirs — so every reviewed calendar cover / page cover
    whose file nothing else names yet was refused at release."""
    await _people(db)
    await _queue_item(db, "q1", status, "held.webp")
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("held.webp", "u1")
    assert not await repo.may_reference("held.webp", "u3")


@pytest.mark.parametrize("status", ["rejected", "expired"])
async def test_a_decided_items_files_are_nobodys(db, status):
    await _people(db)
    await _queue_item(db, "q1", status, "gone.webp")
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.may_reference("gone.webp", "u1")


@pytest.mark.parametrize("status", ["pending", "approved"])
async def test_an_own_item_never_opens_a_file_another_row_closes(db, status):
    """A queue item is not a key of its own: a file that another space's
    post shows stays that space's seats' — whatever the submitter's own
    item names (a remote submission is never checked on its way in)."""
    await _people(db)
    await _queue_item(db, "q1", status, "other.webp")
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp2', 'T', 'i', 'ann', ?)",
        ("cd" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES('sp2', 'u2', 'owner')"
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url)"
        " VALUES('p2', 'sp2', 'u2', 'image', 'api/media/other.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.may_reference("other.webp", "u1")
    assert await repo.may_reference("other.webp", "u2")


_SD = "sd-" + "a" * 40 + ".webp"  # a space file as a household delivered it


@pytest.mark.parametrize("status", ["pending", "approved"])
async def test_a_remote_submitter_never_opens_an_orphan_file(db, status):
    """A remote submission's files always take the submitter household's
    ``sd-`` names here (``SpaceMediaNamer``). A remote item naming any other
    file nothing references — an orphan, or a fresh upload of ours not
    posted yet — must not hand it over; its own delivered copy still
    releases. A local submitter's own fresh upload is theirs."""
    await _people(db)
    await _queue_item(db, "q1", status, "orphan.webp", by="u-remote")
    await _queue_item(db, "q2", status, _SD, by="u-remote")
    await _queue_item(db, "q3", status, "fresh.webp", by="u1")
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.may_reference("orphan.webp", "u-remote")
    assert await repo.may_reference(_SD, "u-remote")
    assert await repo.may_reference("fresh.webp", "u1")


@pytest.mark.parametrize("theirs", ["pending", "approved", "rejected"])
async def test_an_own_item_never_piggybacks_on_someone_elses(db, theirs):
    """Naming a file in one's own item does not open it while another
    submitter's item names it too."""
    await _people(db)
    await _queue_item(db, "q-victim", theirs, "victim.webp", by="u1")
    await _queue_item(db, "q-attacker", "pending", "victim.webp", by="u3")
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.may_reference("victim.webp", "u3")


async def test_an_approved_item_past_its_window_is_settled(db):
    """An approved item can resume only inside its review window; after it
    the item no longer counts — for its submitter or the sweep."""
    await _people(db)
    await _queue_item(
        db, "q1", "approved", "late.webp", expires="2000-01-01T00:00:00+00:00"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.is_referenced("late.webp")
    assert "late.webp" not in await repo.referenced_basenames()


async def test_an_approved_items_files_survive_the_sweep_until_it_lands(db):
    """The approve claims the item before its apply: an apply that stopped
    part-way (resumable while the window is open) keeps its cover through
    an orphan sweep — the queue item is still its only reference."""
    await _people(db)
    await _queue_item(db, "q1", "approved", "resume.webp")
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.is_referenced("resume.webp")
    assert "resume.webp" in await repo.referenced_basenames()


async def test_household_files_are_never_a_remote_members(db):
    """A remote space member (no ``users`` row here) reaches this check
    only through a reviewed item it submitted — a household feed photo, a
    personal event cover or a household album's file is never theirs to
    name, even with their own item naming it."""
    await _people(db)
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, image_urls_json)"
        " VALUES('fp', 'u1', 'image', '[\"api/media/home.webp\"]')"
    )
    await db.enqueue(
        "INSERT INTO gallery_albums(id, name, owner_user_id, audience)"
        " VALUES('al', 'Home', 'u1', 'everyone')"
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height) VALUES('gi', 'al', 'u1', 'photo',"
        " 'album.webp', 'album_t.webp', 1, 1)"
    )
    for name in ("home.webp", "album.webp"):
        await _queue_item(db, f"q-{name}", "approved", name, by="u-remote")
    repo = SqliteMediaReferenceRepo(db)
    for name in ("home.webp", "album.webp"):
        assert await repo.may_reference(name, "u3"), name
        assert not await repo.may_reference(name, "u-remote"), name


async def test_a_space_photo_only_for_its_seats(db):
    await _people(db)
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp', 'S', 'i', 'ann', ?)",
        ("ab" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES('sp', 'u2', 'member')"
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url)"
        " VALUES('sp1', 'sp', 'u2', 'image', 'api/media/sp.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("sp.webp", "u2")
    assert not await repo.may_reference("sp.webp", "u3")


# ─── confined_to_space: may a space's media be sealed for its GFS readers ─


async def _two_spaces(db):
    await _seed_parents(db)
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key) VALUES('sp2', 'T', 'self', 'u1', 'k')",
    )


async def test_a_file_of_this_spaces_post_is_confined_to_it(db):
    """#1309 review D: a file is sealed for a space's GFS readers only when
    every row that references it is that space's content."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json)"
        " VALUES('p1', 'sp1', 'u1', 'image', ?)",
        ('["api/media/s1.webp"]',),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.confined_to_space("s1.webp", "sp1")
    assert not await repo.confined_to_space("s1.webp", "sp2")
    # Unreferenced: not a space file at all.
    assert not await repo.confined_to_space("nobody.webp", "sp1")
    assert not await repo.confined_to_space("", "sp1")


async def test_a_file_also_named_outside_the_space_is_not_confined(db):
    """A member naming a household post's, another space's or a DM's file
    in a post of S must not get it sealed under S's key."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url)"
        " VALUES('p1', 'sp1', 'u1', 'image', 'api/media/shared.webp')"
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, media_url)"
        " VALUES('f1', 'u1', 'image', 'api/media/shared.webp')"
    )
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " created_by, cover_url) VALUES('e2', 'sp2', 'S', '2026-01-01T00:00:00+00:00',"
        " '2026-01-02T00:00:00+00:00', 'u1', 'api/media/other.webp')"
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url)"
        " VALUES('p2', 'sp1', 'u1', 'image', 'api/media/other.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.confined_to_space("shared.webp", "sp1")
    assert not await repo.confined_to_space("other.webp", "sp1")


async def test_gallery_files_follow_their_album(db):
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO gallery_albums(id, name, owner_user_id, space_id)"
        " VALUES('sa', 'S', 'u1', 'sp1')"
    )
    await db.enqueue(
        "INSERT INTO gallery_albums(id, name, owner_user_id, audience)"
        " VALUES('pa', 'Private', 'u1', 'chosen')"
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height)"
        " VALUES('g1', 'sa', 'u1', 'photo', 'g.webp', 'gt.webp', 1, 1)"
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height)"
        " VALUES('g2', 'pa', 'u1', 'photo', 'priv.webp', 'privt.webp', 1, 1)"
    )
    # A member names the private album's file in a post of the space.
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url)"
        " VALUES('p3', 'sp1', 'u1', 'image', 'api/media/priv.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.confined_to_space("g.webp", "sp1")
    assert await repo.confined_to_space("gt.webp", "sp1")
    assert not await repo.confined_to_space("priv.webp", "sp1")


async def test_a_link_card_thumbnail_shared_with_other_posts_is_confined(db):
    """#1309 re-review 3 (members equal): a link-preview thumbnail is cached
    per URL, so the same file backs every post that linked the page — in
    the feed and in other spaces. It is public web content the household
    fetched itself; those references don't stop it reaching this space's
    link-joined members and followers."""
    await _two_spaces(db)
    card = '{"url": "https://example.org", "thumbnail_url": "api/media/card.webp"}'
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, link_preview_json)"
        " VALUES('p1', 'sp1', 'u1', 'text', ?)",
        (card,),
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, link_preview_json)"
        " VALUES('p2', 'sp2', 'u1', 'text', ?)",
        (card,),
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, link_preview_json)"
        " VALUES('f1', 'u1', 'text', ?)",
        (card,),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.confined_to_space("card.webp", "sp1")
    assert await repo.confined_to_space("card.webp", "sp2")


async def test_a_card_thumbnail_is_not_confined_when_named_as_other_media(db):
    """Only link-preview references are exempt: the same file named as a
    household post's picture still keeps it out."""
    await _two_spaces(db)
    card = '{"url": "https://example.org", "thumbnail_url": "api/media/card.webp"}'
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, link_preview_json)"
        " VALUES('p1', 'sp1', 'u1', 'text', ?)",
        (card,),
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, media_url)"
        " VALUES('f1', 'u1', 'image', 'api/media/card.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.confined_to_space("card.webp", "sp1")


async def test_a_file_only_other_spaces_cards_name_is_not_this_spaces(db):
    """Exempt references never make a file this space's: one only another
    space's card names is not confined to this space."""
    await _two_spaces(db)
    card = '{"url": "https://example.org", "thumbnail_url": "api/media/card.webp"}'
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, link_preview_json)"
        " VALUES('p2', 'sp2', 'u1', 'text', ?)",
        (card,),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.confined_to_space("card.webp", "sp1")


# ─── A page's body pictures (v_82) ──────────────────────────────────────

_BODY = (
    "![a](api/media/body.webp) ![b](/api/media/body2.webp?exp=1&sig=x) "
    "[link](https://elsewhere.example/api/media/notours.webp)"
)


async def _page_rows(db) -> None:
    await _seed_parents(db)
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, content, created_by)"
        " VALUES('pg', 'sp1', 'P', ?, 'u1')",
        (_BODY,),
    )
    await db.enqueue(
        "INSERT INTO pages(id, title, content, created_by)"
        " VALUES('hp', 'H', '![h](api/media/house.webp)', 'u1')"
    )
    await db.enqueue(
        "INSERT INTO page_edit_history(id, page_id, space_id, title, content,"
        " edited_by, version) VALUES('h1', 'pg', 'sp1', 'P',"
        " '![o](api/media/older.webp)', 'u1', 1)"
    )
    await db.enqueue(
        "INSERT INTO space_page_snapshots(page_id, space_id, snapshot_at, body,"
        " snapshot_by, side, conflict) VALUES('pg', 'sp1', '2026-01-01', ?,"
        " 'u1', 'theirs', 1)",
        ('{"content": "![s](api/media/side.webp)"}',),
    )


async def test_a_pages_body_pictures_are_never_swept(db):
    """Regression: only a page's cover counted as a reference, so the sweep
    deleted every picture a page body showed a day after it was posted —
    a space page, a household page, a version in its history, an open
    conflict side (on the space's host, where they are its own files). A
    path inside another URL is not a file here."""
    await _page_rows(db)
    await _host_here(db)
    repo = SqliteMediaReferenceRepo(db)
    names = await repo.referenced_basenames()
    for name in ("body.webp", "body2.webp", "house.webp", "older.webp", "side.webp"):
        assert name in names, name
        assert await repo.is_referenced(name), name
    assert "notours.webp" not in names
    assert not await repo.is_referenced("notours.webp")


async def _host_here(db, space_id: str = "sp1") -> None:
    """This household hosts *space_id* (its ``instance_identity``)."""
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES('self', 'k', 'p', ?)",
        ("aa" * 32,),
    )
    await db.enqueue(
        "UPDATE spaces SET owner_instance_id='self' WHERE id=?", (space_id,)
    )


async def test_a_page_grants_a_shared_file_only_on_the_spaces_host(db):
    """Review finding 6 (v_82): a space page's names are its host's choice.
    On a member household they never grant a seat a shared file — the
    page's files live under page-scoped ``sp-`` names there."""
    await _page_rows(db)
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES('me', 'k', 'p', ?)",
        ("aa" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp1', 'u-seat', 'member')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.may_reference("body.webp", "u-seat")
    assert not await repo.may_reference("older.webp", "u-seat")


async def test_a_member_keeps_a_pages_files_under_page_scoped_names(db):
    """The sweep keeps every page-scoped file a page, a version in its
    history or an open side shows — and nothing else under ``sp-``."""
    await _page_rows(db)
    repo = SqliteMediaReferenceRepo(db)
    names = await repo.referenced_basenames()
    for name in ("body.webp", "body2.webp", "older.webp", "side.webp"):
        sp = space_page_media_name("sp1", name)
        assert sp in names, name
        assert await repo.is_referenced(sp), name
    assert space_page_media_name("sp1", "house.webp") not in names
    assert not await repo.is_referenced(space_page_media_name("sp2", "body.webp"))


async def test_a_space_pages_picture_is_its_seats_and_confined_to_it(db):
    await _page_rows(db)
    await _host_here(db)
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp1', 'u-seat', 'member')"
    )
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key) VALUES('sp2', 'T', 'self', 'u1', 'k')",
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("body.webp", "u-seat")
    assert not await repo.may_reference("body.webp", "u-stranger")
    assert await repo.may_reference("house.webp", "u1")
    assert not await repo.may_reference("house.webp", "u-seat")
    assert await repo.confined_to_space("body2.webp", "sp1")
    assert await repo.confined_to_space("older.webp", "sp1")
    assert not await repo.confined_to_space("body.webp", "sp2")
    assert not await repo.confined_to_space("house.webp", "sp1")
    # A file another space's row names too is no longer this space's.
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url)"
        " VALUES('p2', 'sp2', 'u1', 'image', 'api/media/body.webp')"
    )
    assert not await repo.confined_to_space("body.webp", "sp1")


async def test_a_host_written_page_keeps_no_shared_file_alive_on_a_member(db):
    """Review finding 6: on a member household a page the host wrote names
    files of the host's choosing — they keep only their page-scoped copies
    alive, never a shared file of that name (a DM's, another space's). A
    page of a space we host, or one our own people wrote, still counts."""
    await _seed_parents(db)
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES('me', 'k', 'p', ?)",
        ("aa" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, content, cover_image_url,"
        " created_by, last_editor_user_id) VALUES('pg-h', 'sp1', 'P',"
        " '![d](api/media/dm-x.webp)', 'api/media/hostcover.webp', 'u-host',"
        " 'u-host')"
    )
    await db.enqueue(
        "INSERT INTO page_edit_history(id, page_id, space_id, title, content,"
        " edited_by, version) VALUES('h1', 'pg-h', 'sp1', 'P',"
        " '![o](api/media/oldhost.webp)', 'u-host', 1)"
    )
    repo = SqliteMediaReferenceRepo(db)
    names = await repo.referenced_basenames()
    for raw in ("dm-x.webp", "hostcover.webp", "oldhost.webp"):
        assert raw not in names, raw
        assert not await repo.is_referenced(raw), raw
        assert space_page_media_name("sp1", raw) in names, raw
    # A row naming one of our users as its writer is still the host's copy.
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, content, created_by,"
        " last_editor_user_id) VALUES('pg-f', 'sp1', 'P',"
        " '![f](api/media/forged.webp)', 'u1', 'u1')"
    )
    assert not await repo.is_referenced("forged.webp")
    # Our own draft (local state only) counts its own files.
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, content, created_by,"
        " pending_base_seq) VALUES('pg-o', 'sp1', 'P',"
        " '![m](api/media/mine.webp)', 'u1', 0)"
    )
    assert await repo.is_referenced("mine.webp")
    # A space we host: its pages' names are our files.
    await db.enqueue("UPDATE spaces SET owner_instance_id='me' WHERE id='sp1'")
    assert await repo.is_referenced("hostcover.webp")


async def test_a_file_only_a_deleted_or_held_row_names_is_not_live(db):
    """v_83 review M6 — on demand a household sends only a file the space
    shows NOW: a deleted post's picture, or one only a moderation queue
    names, is never re-sent (that would undo the delete for GFS readers)."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json)"
        " VALUES('p1', 'sp1', 'u1', 'image', ?)",
        ('["api/media/live.webp"]',),
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url, deleted)"
        " VALUES('p2', 'sp1', 'u1', 'image', 'api/media/gone.webp', 1)"
    )
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " created_by, cover_url, deleted_at) VALUES('e1', 'sp1', 'S',"
        " '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00', 'u1',"
        " 'api/media/cover.webp', '2026-01-03')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.live_in_space("live.webp", "sp1")
    assert not await repo.live_in_space("live.webp", "sp2")
    assert not await repo.live_in_space("gone.webp", "sp1")
    assert not await repo.live_in_space("cover.webp", "sp1")
    assert not await repo.live_in_space("nobody.webp", "sp1")
    # Still the space's content for the eager path (unchanged).
    assert await repo.confined_to_space("gone.webp", "sp1")


async def test_a_deleted_listings_photo_is_not_live(db):
    """Review round 2 (M6): a listing whose post was deleted keeps its row;
    its photos are not live."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, deleted)"
        " VALUES('lp', 'sp1', 'u1', 'listing', 1)"
    )
    await db.enqueue(
        "INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode, title,"
        " image_urls_json, end_time, currency)"
        " VALUES('lp', 'sp1', 'u1', 'fixed', 'T', ?, '2030-01-01', 'EUR')",
        ('["api/media/sold.webp"]',),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.live_in_space("sold.webp", "sp1")
    await db.enqueue("UPDATE space_posts SET deleted = 0 WHERE id = 'lp'")
    assert await repo.live_in_space("sold.webp", "sp1")


async def test_a_live_pages_files_history_and_open_sides_are_live(db):
    """v_83 × v_82 — on demand a household sends a LIVE page's files: its
    cover and every picture its body shows, and (v_97, coordinator 1A) the
    files of its version history and of its open conflict sides, which its
    members see — under the host's own name or a member's page-scoped
    ``sp-`` copy; never another space's, never a closed snapshot's, and
    nothing of a deleted page."""
    await _page_rows(db)
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key) VALUES('sp2', 'T', 'self', 'u1', 'k')",
    )
    await db.enqueue(
        "UPDATE space_pages SET cover_image_url = 'api/media/pcover.webp' WHERE id = 'pg'"
    )
    repo = SqliteMediaReferenceRepo(db)
    # A MEMBER household (sp1 is not hosted here): a page's raw names are the
    # host's — they never make a file of our shared store confined or live
    # (#1317 review: a hostile host naming one of our own files in a page
    # body would otherwise have us re-seal and send it). Only our
    # page-scoped sp- copies count.
    for name in ("body.webp", "body2.webp", "pcover.webp"):
        assert not await repo.live_in_space(name, "sp1"), name
        assert not await repo.confined_to_space(name, "sp1"), name
    await _host_here(db)
    for name in ("body.webp", "body2.webp", "pcover.webp"):
        assert await repo.live_in_space(name, "sp1"), name
        assert await repo.confined_to_space(name, "sp1"), name
        page_copy = space_page_media_name("sp1", name)
        assert await repo.confined_to_space(page_copy, "sp1"), name
        assert await repo.live_in_space(page_copy, "sp1"), name
        assert not await repo.confined_to_space(page_copy, "sp2"), name
        assert not await repo.live_in_space(page_copy, "sp2"), name
    for name in ("older.webp", "side.webp"):
        assert await repo.live_in_space(name, "sp1"), name
        assert await repo.live_in_space(space_page_media_name("sp1", name), "sp1")
        assert not await repo.live_in_space(space_page_media_name("sp2", name), "sp2")
        # …and this space's own on the host (review M1: a side-only file).
        assert await repo.confined_to_space(name, "sp1"), name
        assert not await repo.confined_to_space(name, "sp2"), name
    # A plain snapshot (no open side) is no live content.
    await db.enqueue(
        "INSERT INTO space_page_snapshots(page_id, space_id, snapshot_at, body,"
        " snapshot_by, side, conflict) VALUES('pg', 'sp1', '2026-01-02', ?,"
        " 'u1', 'mine', 0)",
        ('{"content": "![c](api/media/closed.webp)"}',),
    )
    assert not await repo.live_in_space("closed.webp", "sp1")
    assert not await repo.live_in_space(
        space_page_media_name("sp1", "closed.webp"), "sp1"
    )
    # An sp- name no page of the space shows is nobody's.
    stray = space_page_media_name("sp1", "nothing.webp")
    assert not await repo.confined_to_space(stray, "sp1")
    assert not await repo.live_in_space(stray, "sp1")
    # A deleted page's files are not live.
    await db.enqueue("UPDATE space_pages SET deleted_at = '2026-01-02' WHERE id = 'pg'")
    assert not await repo.live_in_space("body.webp", "sp1")
    assert not await repo.live_in_space(
        space_page_media_name("sp1", "body.webp"), "sp1"
    )
    for name in ("older.webp", "side.webp"):
        assert not await repo.live_in_space(name, "sp1"), name
        assert not await repo.live_in_space(
            space_page_media_name("sp1", name), "sp1"
        ), name


# The stored shape (``encode_side_body``): the cover under ``cover``.
_SIDE = encode_side_body(
    "T",
    "![s](api/media/side.webp) [x](https://evil.example/api/media/notours.webp)",
    cover_image_url="api/media/sidecover.webp",
)


async def test_a_conflict_sides_names_are_read_with_the_strict_pattern(db):
    """#1317 review 2: an open conflict side's body is decoded and read like
    a page body (the shared strict pattern) — a path inside another URL is
    no reference."""
    await _seed_parents(db)
    await _host_here(db)
    await db.enqueue(
        "INSERT INTO space_page_snapshots(page_id, space_id, snapshot_at, body,"
        " snapshot_by, side, conflict) VALUES('pg', 'sp1', '2026-01-01', ?,"
        " 'u1', 'theirs', 1)",
        (_SIDE,),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.is_referenced("side.webp")
    assert await repo.is_referenced("sidecover.webp")
    assert not await repo.is_referenced("notours.webp")
    names = await repo.referenced_basenames()
    assert "side.webp" in names and "notours.webp" not in names
    assert "sidecover.webp" in names


async def test_a_legacy_bare_content_snapshot_keeps_its_pictures(db):
    """A snapshot body from before v_48 is the bare page markdown
    (``decode_side_body``'s fallback): its pictures stay referenced."""
    await _seed_parents(db)
    await _host_here(db)
    await db.enqueue(
        "INSERT INTO space_page_snapshots(page_id, space_id, snapshot_at, body,"
        " snapshot_by, side, conflict) VALUES('pg', 'sp1', '2026-01-01', ?,"
        " 'u1', 'theirs', 1)",
        ("Old text ![p](api/media/legacy.webp)",),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.is_referenced("legacy.webp")
    assert "legacy.webp" in await repo.referenced_basenames()


async def test_a_legacy_conflict_side_cover_key_is_still_read(db):
    """A side body written with the ``cover_image_url`` key still keeps its
    cover referenced."""
    await _seed_parents(db)
    await _host_here(db)
    await db.enqueue(
        "INSERT INTO space_page_snapshots(page_id, space_id, snapshot_at, body,"
        " snapshot_by, side, conflict) VALUES('pg', 'sp1', '2026-01-01', ?,"
        " 'u1', 'theirs', 1)",
        ('{"content": "", "cover_image_url": "api/media/oldcover.webp"}',),
    )
    assert await SqliteMediaReferenceRepo(db).is_referenced("oldcover.webp")


async def test_content_names_of_an_item(db):
    """v_85 — the content-addressed files a space item shows (a GFS re-upload
    holder's candidates), each once; never another item's, never a legacy
    name."""
    await _seed_parents(db)
    a = space_content_media_name("sp1", "a" * 64, "a.webp")
    b = space_content_media_name("sp1", "b" * 64, "b.webp")
    t = space_content_media_name("sp1", "c" * 64, "t.webp")
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url,"
        " image_urls_json, link_preview_json) VALUES('p-sc', 'sp1', 'u1',"
        " 'image', ?, ?, ?)",
        (
            f"api/media/{a}",
            f'["api/media/{a}", "api/media/{b}", "api/media/sd-legacy.webp"]',
            f'{{"url": "https://x.example", "thumbnail_url": "api/media/{t}"}}',
        ),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.content_names_of_item("p-sc") == [a, b, t]
    assert await repo.content_names_of_item("sp0") == []
    assert await repo.content_names_of_item("nope") == []


# ─── space_rows_of / live_item_files: the v_92 SPACE_MEDIA_WANTED reads ───


async def _item_rows(db) -> None:
    """One live item of each kind in sp1 showing ``sc-x.webp``, a deleted
    one of each in sp2, a household album item and a comment on a deleted
    post."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO users(user_id, username, display_name) VALUES('u2', 'u2', 'U2')"
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json,"
        " created_at) VALUES('p1', 'sp1', 'u1', 'image', ?,"
        " '2026-11-01 10:00:00')",
        ('["api/media/sc-x.webp", "api/media/plain.webp"]',),
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, link_preview_json,"
        " created_at) VALUES('p-link', 'sp1', 'u2', 'text', ?, '2026-11-01 11:00:00')",
        ('{"url": "https://x.example", "thumbnail_url": "api/media/sc-x.webp"}',),
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url, deleted,"
        " created_at) VALUES('p-gone', 'sp2', 'u1', 'image',"
        " 'api/media/sc-x.webp', 1, '2026-11-02 10:00:00')",
    )
    await db.enqueue(
        "INSERT INTO space_post_comments(id, post_id, author, type, media_url,"
        " created_at) VALUES('c1', 'p1', 'u2', 'image', 'api/media/sc-x.webp',"
        " '2026-11-01 12:00:00')",
    )
    await db.enqueue(
        "INSERT INTO space_post_comments(id, post_id, author, type, media_url,"
        " created_at) VALUES('c-gone', 'p-gone', 'u2', 'image',"
        " 'api/media/sc-x.webp', '2026-11-02 12:00:00')",
    )
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " created_by, cover_url, created_at) VALUES('e1', 'sp1', 'S',"
        " '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00', 'u2',"
        " 'api/media/sc-x.webp', '2026-11-03 09:00:00')"
    )
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " created_by, cover_url, deleted_at, created_at) VALUES('e-gone', 'sp2',"
        " 'S', '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00', 'u2',"
        " 'api/media/sc-x.webp', '2026-11-04', '2026-11-03 09:00:00')"
    )
    await db.enqueue(
        "INSERT INTO gallery_albums(id, space_id, name) VALUES('al-s', 'sp1', 'A')"
    )
    await db.enqueue("INSERT INTO gallery_albums(id, name) VALUES('al-h', 'H')")
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height, created_at) VALUES('g1', 'al-s', 'u2',"
        " 'photo', 'big.webp', 'sc-x.webp', 1, 1, '2026-11-05 08:00:00')"
    )
    await db.enqueue(
        "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type, filename,"
        " thumbnail_filename, width, height) VALUES('g-house', 'al-h', 'u1',"
        " 'photo', 'sc-x.webp', 'th.webp', 1, 1)"
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, created_at)"
        " VALUES('p-bz', 'sp1', 'u1', 'bazaar', '2026-11-06 08:00:00')"
    )
    await db.enqueue(
        "INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode,"
        " title, image_urls_json, end_time, currency, created_at) VALUES('p-bz',"
        " 'sp1', 'u1', 'fixed', 'T', ?, '2099-01-01', 'EUR', '2026-11-06 08:00:00')",
        ('["api/media/sc-x.webp"]',),
    )


async def test_space_rows_of_names_every_live_item_showing_a_file(db):
    """v_92: every LIVE space item showing the file — posts (images, link
    card), comments, calendar covers, space-album items, bazaar listings —
    as ``(space, item, created_at)``; never a deleted one, a comment on a
    deleted post, or a household album's item."""
    await _item_rows(db)
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.space_rows_of("sc-x.webp") == [
        ("sp1", "c1", "2026-11-01 12:00:00"),
        ("sp1", "e1", "2026-11-03 09:00:00"),
        ("sp1", "g1", "2026-11-05 08:00:00"),
        ("sp1", "p-bz", "2026-11-06 08:00:00"),
        ("sp1", "p-link", "2026-11-01 11:00:00"),
        ("sp1", "p1", "2026-11-01 10:00:00"),
    ]
    assert await repo.space_rows_of("sc-none.webp") == []
    assert await repo.space_rows_of("") == []


async def test_live_item_files_are_the_files_a_live_item_of_the_space_shows(db):
    """v_92 provider side: the files one live item of THAT space shows, with
    the person it belongs to (the file gate's owner)."""
    await _item_rows(db)
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.live_item_files("sp1", "p1") == [
        ("sc-x.webp", "u1"),
        ("plain.webp", "u1"),
    ]
    assert await repo.live_item_files("sp1", "p-link") == [("sc-x.webp", "u2")]
    assert await repo.live_item_files("sp1", "c1") == [("sc-x.webp", "u2")]
    assert await repo.live_item_files("sp1", "e1") == [("sc-x.webp", "u2")]
    # Registry order (``SPACE_MEDIA_ITEMS``): the thumbnail, then the file.
    assert await repo.live_item_files("sp1", "g1") == [
        ("sc-x.webp", "u2"),
        ("big.webp", "u2"),
    ]
    # The bazaar wrapper post shows no file; its listing does.
    assert await repo.live_item_files("sp1", "p-bz") == [("sc-x.webp", "u1")]
    # Another space's id, a deleted item, a comment on a deleted post, a
    # household album's item, an unknown id: nothing.
    assert await repo.live_item_files("sp2", "p1") == []
    assert await repo.live_item_files("sp2", "p-gone") == []
    assert await repo.live_item_files("sp2", "c-gone") == []
    assert await repo.live_item_files("sp2", "e-gone") == []
    assert await repo.live_item_files("sp1", "g-house") == []
    assert await repo.live_item_files("sp1", "nope") == []
    assert await repo.live_item_files("", "p1") == []


async def test_recent_item_files_are_a_spaces_newest_live_items_with_files(db):
    """The bounded catch-up's candidates: every LIVE item of the space
    created at or after the cutoff, newest first, with its owner and the
    files it shows — comments and post attachments included."""
    await _item_rows(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, file_meta_json,"
        " created_at) VALUES('p-file', 'sp1', 'u2', 'file', ?,"
        " '2026-11-07T08:00:00+00:00')",
        ('{"url": "api/media/doc.pdf", "mime_type": "application/pdf"}',),
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, media_url,"
        " created_at) VALUES('p-old', 'sp1', 'u1', 'image', 'api/media/old.webp',"
        " '2026-09-01 10:00:00')",
    )
    repo = SqliteMediaReferenceRepo(db)
    rows = await repo.recent_item_files("sp1", cutoff="2026-10-11 00:00:00", limit=100)
    assert [(r[1], r[2], r[3]) for r in rows] == [
        ("p-file", "u2", ["doc.pdf"]),
        ("p-bz", "u1", ["sc-x.webp"]),
        ("g1", "u2", ["sc-x.webp", "big.webp"]),
        ("e1", "u2", ["sc-x.webp"]),
        ("c1", "u2", ["sc-x.webp"]),
        ("p-link", "u2", ["sc-x.webp"]),
        ("p1", "u1", ["sc-x.webp", "plain.webp"]),
    ]
    assert rows[0][0] == "2026-11-07 08:00:00"
    # The bound is per source: the newest ``limit`` rows of each.
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json,"
        " created_at) VALUES('p2', 'sp1', 'u1', 'image', ?,"
        " '2026-11-01 10:30:00')",
        ('["api/media/two.webp"]',),
    )
    limited = await repo.recent_item_files("sp1", cutoff="2026-10-11 00:00:00", limit=1)
    assert "p1" not in [r[1] for r in limited]
    assert await repo.recent_item_files("sp1", cutoff="2026-11-08", limit=9) == []
    assert await repo.recent_item_files("", cutoff="2026-10-11", limit=9) == []
    # A deleted item of another space shows nothing.
    assert await repo.recent_item_files("sp2", cutoff="2026-10-11", limit=9) == []


async def test_post_mirrors_and_deleted_albums_are_not_space_items(db):
    """A gallery mirror of a post's media (``source_post_id``, in the
    system "Posts" album or not) shows the post's own file — the post
    source covers it, so it never counts twice against the catch-up
    budget — and an item of a deleted album is not live."""
    await _item_rows(db)
    await db.enqueue(
        "INSERT INTO gallery_albums(id, space_id, name, is_system)"
        " VALUES('al-sys', 'sp1', 'Posts', 1)"
    )
    await db.enqueue(
        "INSERT INTO gallery_albums(id, space_id, name, deleted_at)"
        " VALUES('al-gone', 'sp1', 'Gone', '2026-11-06 00:00:00')"
    )
    for item_id, album, src in (
        ("g-mirror-sys", "al-sys", "p1"),
        ("g-mirror", "al-s", "p-link"),
        ("g-in-gone", "al-gone", None),
        ("g-sys", "al-sys", None),
    ):
        await db.enqueue(
            "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type,"
            " filename, thumbnail_filename, width, height, source_post_id,"
            " created_at) VALUES(?, ?, 'u1', 'photo', 'sc-x.webp', 'sc-x.webp',"
            " 1, 1, ?, '2026-11-05 09:00:00')",
            (item_id, album, src),
        )
    repo = SqliteMediaReferenceRepo(db)
    ids = {"g-mirror-sys", "g-mirror", "g-in-gone", "g-sys"}
    assert not ids & {r[1] for r in await repo.space_rows_of("sc-x.webp")}
    for item_id in ids:
        assert await repo.live_item_files("sp1", item_id) == []
    recent = await repo.recent_item_files("sp1", cutoff="2026-10-11 00:00:00", limit=99)
    assert not ids & {r[1] for r in recent}
    # The ordinary space-album item still counts.
    assert "g1" in {r[1] for r in recent}


async def test_recent_item_files_cutoff_is_exact_across_timestamp_forms(db):
    """``created_at`` is stored naive (``YYYY-MM-DD HH:MM:SS``) or ISO
    (``…T…+00:00``); the cutoff holds to the second for both — an ISO row on
    the cutoff's day but before its time is out (raw text would compare it
    in: ``T`` sorts after a space)."""
    await _two_spaces(db)
    for post_id, at in (
        ("p-iso-before", "2026-11-01T09:00:00+00:00"),
        ("p-iso-after", "2026-11-01T11:00:00+00:00"),
        ("p-naive-before", "2026-11-01 09:30:00"),
        ("p-naive-after", "2026-11-01 10:30:00"),
    ):
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, media_url,"
            " created_at) VALUES(?, 'sp1', 'u1', 'image', 'api/media/a.webp', ?)",
            (post_id, at),
        )
    repo = SqliteMediaReferenceRepo(db)
    for cutoff in ("2026-11-01 10:00:00", "2026-11-01T10:00:00+00:00"):
        rows = await repo.recent_item_files("sp1", cutoff=cutoff, limit=9)
        assert [r[1] for r in rows] == ["p-iso-after", "p-naive-after"]


async def test_a_posts_attachment_is_one_of_its_item_files(db):
    """A post's file attachment (``file_meta``) is a file the item shows —
    the record rule's (``record_media_urls``) — on every item read."""
    await _item_rows(db)
    doc = space_content_media_name("sp1", "b" * 64, "doc.pdf")
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, file_meta_json,"
        " created_at) VALUES('p-file', 'sp1', 'u2', 'file', ?,"
        " '2026-11-07 08:00:00')",
        (f'{{"url": "api/media/{doc}"}}',),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.live_item_files("sp1", "p-file") == [(doc, "u2")]
    assert ("sp1", "p-file", "2026-11-07 08:00:00") in await repo.space_rows_of(doc)
    assert await repo.content_names_of_item("p-file") == [doc]


# ─── A space post's file attachment (file_meta.url) is a reference ───────


async def _file_post(db, *, deleted: int = 0) -> None:
    await _people(db)
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp', 'S', 'i', 'ann', ?)",
        ("ab" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES('sp', 'u2', 'member')"
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, file_meta_json, deleted)"
        " VALUES('pf', 'sp', 'u2', 'file', ?, ?)",
        ('{"url": "api/media/attach.pdf", "mime_type": "application/pdf"}', deleted),
    )


async def test_a_space_posts_attachment_is_never_swept(db):
    """The orphan sweep's reference set holds a space post's attached file
    (``file_meta_json`` ``$.url``) — before, only ``_SPACE_ITEM_FILES``
    named it, so the sweep could delete an attached file."""
    await _file_post(db)
    repo = SqliteMediaReferenceRepo(db)
    assert "attach.pdf" in await repo.referenced_basenames()
    assert await repo.is_referenced("attach.pdf")


async def test_a_deleted_space_posts_attachment_is_released(db):
    """A soft delete keeps ``file_meta_json`` (like the image list): the
    attachment counts only while the post is live."""
    await _file_post(db, deleted=1)
    repo = SqliteMediaReferenceRepo(db)
    assert "attach.pdf" not in await repo.referenced_basenames()
    assert not await repo.is_referenced("attach.pdf")


async def test_a_space_posts_attachment_only_for_its_seats(db):
    """``may_reference``: the attachment is the space's — a seat may name
    it again, nobody else (before, it read as unreferenced: free to all)."""
    await _file_post(db)
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.may_reference("attach.pdf", "u2")
    assert not await repo.may_reference("attach.pdf", "u3")


async def test_a_space_posts_attachment_is_live_and_confined_to_its_space(db):
    """``live_in_space`` / ``confined_to_space``: what a household sends on
    demand (v_83) and seals for GFS readers includes the attachment."""
    await _file_post(db)
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.live_in_space("attach.pdf", "sp")
    assert await repo.confined_to_space("attach.pdf", "sp")
    assert not await repo.live_in_space("attach.pdf", "other")


# ─── Registry tripwire: every space item column in every SQL consumer ────


async def test_every_registry_column_is_in_every_sql_consumer():
    """Each SQL tuple holds every column ``space_media_columns`` names, or
    the column's table is a named exclusion of that tuple."""
    refs = {(t, c) for t, c, _ in mrr._SINGLE_COLUMNS + mrr._LIST_COLUMNS}
    refs |= {(t, c) for t, c, _ in mrr._MARKDOWN_COLUMNS}
    refs |= {(t, c) for t, c, _, _ in mrr._JSON_FIELD_COLUMNS}
    access = {(t, c, s) for t, c, s, _ in mrr._ACCESS_SOURCES}
    live = {(t, c, s) for t, c, s, _ in mrr._LIVE_SPACE_SOURCES}
    item_values = " ".join(row[3] for row in mrr._SPACE_ITEM_FILES)
    for table, col, shape in space_media_columns():
        assert (table, col) in refs, (table, col)
        if table in mrr._OWN_GALLERY_QUERIES:
            continue  # gallery: _GALLERY_ACCESS_SQL + its own live query
        assert (table, col, shape) in access, (table, col)
        assert (table, col, shape) in live, (table, col)
        assert table in mrr._SPACE_OF, table
        if table not in mrr._NOT_SPACE_ITEM_FILES:  # pages: host-only, v_82
            assert f"t.{col}" in item_values, (table, col)


#: The columns a space item row needs besides its files, per table — a new
#: registry table fails here until it is listed (and so tested).
_REQUIRED: dict[str, dict[str, object]] = {
    "space_posts": {"id": "pr", "space_id": "sp1", "author": "u1", "type": "file"},
    "space_post_comments": {"id": "cr", "post_id": "sp0", "author": "u1"},
    "space_calendar_events": {
        "id": "er",
        "space_id": "sp1",
        "summary": "S",
        "start_dt": "2026-01-01T00:00:00+00:00",
        "end_dt": "2026-01-02T00:00:00+00:00",
        "created_by": "u1",
    },
    "gallery_items": {
        "id": "gr",
        "album_id": "al-reg",
        "uploaded_by": "u1",
        "item_type": "photo",
        "width": 1,
        "height": 1,
    },
    "bazaar_listings": {
        "post_id": "sp0",
        "space_id": "sp1",
        "seller_user_id": "u1",
        "mode": "fixed",
        "title": "T",
        "end_time": "2099-01-01",
        "currency": "EUR",
    },
    "space_pages": {"id": "pgr", "space_id": "sp1", "title": "P", "created_by": "u1"},
}


def _registry_value(name: str, shape: str) -> str:
    url = f"api/media/{name}"
    if shape == "list":
        return f'["{url}"]'
    if shape == "markdown":
        return f"intro ![x]({url}) end"
    if shape.startswith("json:"):
        return f'{{"{shape[len("json:$.") :]}": "{url}"}}'
    return url


async def _registry_rows(db) -> list[str]:
    """One live row per registry table in sp1 (hosted here, u1 seated),
    a unique file in each registry column; the file names."""
    await _seed_parents(db)
    await _host_here(db)
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES('sp1', 'u1', 'owner')"
    )
    await db.enqueue(
        "INSERT INTO gallery_albums(id, space_id, name) VALUES('al-reg', 'sp1', 'A')"
    )
    rows: dict[str, dict[str, object]] = {}
    names: list[str] = []
    for table, col, shape in space_media_columns():
        name = f"{table}-{col}.webp".replace("_", "")
        names.append(name)
        # A gallery item stores bare basenames.
        value = name if table == "gallery_items" else _registry_value(name, shape)
        rows.setdefault(table, dict(_REQUIRED[table]))[col] = value
    for table, values in rows.items():
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        await db.enqueue(
            f"INSERT INTO {table}({cols}) VALUES({marks})", tuple(values.values())
        )
    return names


async def test_every_registry_column_is_a_live_reference(db):
    names = await _registry_rows(db)
    repo = SqliteMediaReferenceRepo(db)
    referenced = await repo.referenced_basenames()
    for name in names:
        assert name in referenced, name
        assert await repo.is_referenced(name), name
        assert await repo.may_reference(name, "u1"), name
        assert not await repo.may_reference(name, "u-stranger"), name
        assert await repo.live_in_space(name, "sp1"), name
        assert await repo.confined_to_space(name, "sp1"), name


async def test_every_registry_item_column_is_an_item_file(db):
    names = await _registry_rows(db)
    repo = SqliteMediaReferenceRepo(db)
    for name in names:
        if name.startswith("spacepages-"):
            continue  # pages: v_82 named exclusion
        assert await repo.space_rows_of(name), name


async def test_space_files_are_every_registry_column_of_the_space(db):
    """A space purge frees every file field of every space item — a post's
    attachment and link card, a calendar cover, a page — not only a post's
    pictures, a comment's, a gallery item's and a listing's."""
    names = await _registry_rows(db)
    repo = SqliteMediaReferenceRepo(db)
    files = set(await repo.space_files("sp1"))
    assert set(names) <= files
    # The rest: the page's page-scoped (``sp-``) names, harmless on a host.
    assert all(f.startswith("sp-") for f in files - set(names))
    assert await repo.space_files("sp2") == []
    assert await repo.space_files("") == []


async def test_space_files_of_a_member_take_a_pages_scoped_copies(db):
    """On a member household a page's raw names are its host's: the purge
    frees the page-scoped ``sp-`` copies instead, never a shared name."""
    await _seed_parents(db)  # sp1 is NOT hosted here
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, created_by, cover_image_url)"
        " VALUES('pg', 'sp1', 'P', 'u1', 'api/media/host.webp')"
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.space_files("sp1") == [space_page_media_name("sp1", "host.webp")]


async def test_a_hostile_hosts_draft_never_names_a_household_file_to_purge(db):
    """A member's own draft of a page (``pending_base_seq``) still carries
    the HOST's raw names: a hostile host can put one of our household
    files (fresh in its grace window) in the body. A purge frees a page's
    raw names only on the space's host — never through a member's draft."""
    await _seed_parents(db)  # sp1 is NOT hosted here
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, created_by, content,"
        " pending_base_seq) VALUES('pg', 'sp1', 'P', 'u1',"
        " '![x](api/media/household.webp)', 3)"
    )
    repo = SqliteMediaReferenceRepo(db)
    files = await repo.space_files("sp1")
    assert "household.webp" not in files
    # Only its page-scoped copy, which is this space's alone.
    assert files == [space_page_media_name("sp1", "household.webp")]


async def test_space_files_never_name_a_reserved_or_junk_reference(db):
    """A legacy synced row may hold a value that was never validated (an
    attachment naming a DM's ``dm-`` file, a GFS reader copy, a foreign
    URL): only a canonical, non-reserved space file is purge material."""
    await _seed_parents(db)
    for i, url in enumerate(
        (
            "api/media/dm-0123456789abcdef0123456789abcdef01234567.pdf",
            "api/media/sg-0123456789abcdef0123456789abcdef01234567.webp",
            "https://evil.example/api/media/x.pdf",
            "api/media/ok.pdf",
        )
    ):
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, file_meta_json)"
            " VALUES(?, 'sp1', 'u1', 'file', ?)",
            (f"pf{i}", f'{{"url": "{url}"}}'),
        )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.space_files("sp1") == ["ok.pdf"]


_SG_OWN = "sg-" + "a1" * 20 + ".webp"
_SG_OTHER = "sg-" + "b2" * 20 + ".webp"


async def test_space_files_take_this_spaces_gfs_reader_copies(db):
    """A GFS reader copy (``sg-``) an item of THIS space shows is the
    space's file (its ``space_media_refs`` row names the space) — freed
    with the space; one another space's row maps stays."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json)"
        " VALUES('p1', 'sp1', 'u1', 'image', ?)",
        (f'["api/media/{_SG_OWN}", "api/media/{_SG_OTHER}"]',),
    )
    await db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id, suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?, 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
        (_SG_OWN, "sp1", "c" * 64, "p1"),
    )
    await db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id, suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?, 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
        (_SG_OTHER, "sp2", "d" * 64, "p9"),
    )
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.space_files("sp1") == [_SG_OWN]
    assert await repo.gfs_copies_in_space("sp1", [_SG_OWN, _SG_OTHER]) == {_SG_OWN}
    assert await repo.gfs_copies_in_space("sp1", []) == set()


async def test_a_household_feed_posts_attachment_is_never_swept(db):
    """``feed_posts.file_meta_json`` ``$.url`` is in the reference set
    while the post is live — the orphan sweep never deletes a household
    feed attachment."""
    await _seed_parents(db)
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, file_meta_json, deleted)"
        " VALUES('ff', 'u1', 'file', ?, 0), ('fg', 'u1', 'file', ?, 1)",
        ('{"url": "api/media/feeddoc.pdf"}', '{"url": "api/media/gonedoc.pdf"}'),
    )
    repo = SqliteMediaReferenceRepo(db)
    referenced = await repo.referenced_basenames()
    assert "feeddoc.pdf" in referenced
    assert await repo.is_referenced("feeddoc.pdf")
    assert "gonedoc.pdf" not in referenced


async def test_a_page_copy_another_row_names_is_referenced(db):
    """``is_referenced`` has one rule for every name: a page-scoped
    (``sp-``) copy no page shows is still referenced while a feed post
    (or any other row) names it."""
    await _seed_parents(db)
    name = space_page_media_name("sp1", "x.webp")
    repo = SqliteMediaReferenceRepo(db)
    assert not await repo.is_referenced(name)
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, media_url)"
        " VALUES('f9', 'u1', 'image', ?)",
        (f"api/media/{name}",),
    )
    assert await repo.is_referenced(name)


async def test_a_feed_attachment_reused_in_a_space_is_not_confined_to_it(db):
    """A household feed post's attachment (``file_meta_json`` ``$.url``)
    named again in a space post is not the space's file: never
    ``confined_to_space`` (so never sealed into the GFS media cache), and
    ``may_reference`` sees the feed row (a household person may name it)."""
    await _two_spaces(db)
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, file_meta_json)"
        " VALUES('ff', 'u1', 'file', ?)",
        ('{"url": "api/media/feedfile.pdf"}',),
    )
    repo = SqliteMediaReferenceRepo(db)
    # Only the feed names it: referenced, and open to the household.
    assert await repo.may_reference("feedfile.pdf", "u1")
    assert not await repo.may_reference("feedfile.pdf", "nobody")
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, image_urls_json)"
        " VALUES('sp9', 'sp1', 'u1', 'image', ?)",
        ('["api/media/feedfile.pdf"]',),
    )
    assert not await repo.confined_to_space("feedfile.pdf", "sp1")


async def _ref_row(db, name: str, space: str, *, at: str | None = None) -> None:
    await db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
        " suite, epoch, size, scope, addr_suite, item_id, origin, created_at)"
        " VALUES(?, 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1',"
        " 'i', 'o', COALESCE(?, datetime('now')))",
        (name, space, name[3:13].ljust(64, "0"), at),
    )


async def test_forget_space_media_refs_drops_exactly_the_named_rows(db):
    """The descriptor rows of the named files go, whatever their space;
    every other row stays, and an empty call writes nothing."""
    await _two_spaces(db)
    third = "sc-" + "c3" * 32 + ".webp"
    await _ref_row(db, _SG_OWN, "sp1")
    await _ref_row(db, _SG_OTHER, "sp2")
    await _ref_row(db, third, "sp1")
    repo = SqliteMediaReferenceRepo(db)
    await repo.forget_space_media_refs([])
    await repo.forget_space_media_refs([_SG_OWN, _SG_OTHER, "plain.webp"])
    rows = await db.fetchall("SELECT local_name FROM space_media_refs")
    assert {r["local_name"] for r in rows} == {third}


async def test_stale_space_media_ref_names_reads_rows_older_than_the_cutoff(db):
    await _two_spaces(db)
    await _ref_row(db, _SG_OWN, "sp1", at="2026-01-01 00:00:00")
    await _ref_row(db, _SG_OTHER, "sp1", at="2026-03-01 00:00:00")
    repo = SqliteMediaReferenceRepo(db)
    assert await repo.stale_space_media_ref_names("2026-02-01 00:00:00") == [_SG_OWN]

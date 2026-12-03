"""T02.6: migrations, repository functions, parameterised queries, transaction behaviour."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from contextlib import closing

import pytest

from app.core.contracts import DeliveryMode, ItemKind, JobState, Platform
from app.core.errors import ErrorCode, IllegalTransitionError
from app.storage.db import MIGRATIONS_DIR, CachedMediaItem, CachedPost, Database, ReserveOutcome, iso
from tests.helpers import Clock, make_job


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(clock):
    d = Database(":memory:", clock=clock)
    d.migrate()
    yield d
    d.close()


def test_migrations_apply_once(clock):
    d = Database(":memory:", clock=clock)
    assert d.migrate() == [
        "001_initial.sql",
        "002_media_cache.sql",
        "003_original_button_preferences.sql",
        "004_original_button_platforms.sql",
        "005_video_caps_and_post_text.sql",
        "006_post_screenshots.sql",
        "007_photo_quality.sql",
    ]
    assert d.migrate() == []  # idempotent
    d.close()


def test_platform_button_preferences_preserve_the_old_x_choice_and_persist(tmp_path, clock, monkeypatch):
    path = tmp_path / "bot.sqlite3"
    old_migrations = tmp_path / "old_migrations"
    old_migrations.mkdir()
    for migration in sorted(MIGRATIONS_DIR.glob("*.sql"))[:3]:
        shutil.copyfile(migration, old_migrations / migration.name)
    with closing(Database(path, clock=clock)) as d:
        with monkeypatch.context() as previous:
            previous.setattr("app.storage.db.MIGRATIONS_DIR", old_migrations)
            d.migrate()
        d._conn.execute("INSERT INTO original_button_preferences (owner_id, enabled) VALUES (1, 0)")
        d.set_delivery_mode(1, DeliveryMode.MEDIA)
        assert d.migrate() == [
            "004_original_button_platforms.sql",
            "005_video_caps_and_post_text.sql",
            "006_post_screenshots.sql",
            "007_photo_quality.sql",
        ]
        assert not d.original_button_enabled(1, Platform.X) and d.original_button_enabled(2, Platform.X)
        assert not d.original_button_enabled(1, Platform.INSTAGRAM)
        assert not d.original_button_enabled(1, Platform.TIKTOK)
        d.set_original_button_enabled(1, Platform.INSTAGRAM, True)
        d.set_original_button_enabled(1, Platform.TIKTOK, True)
        d.set_original_button_enabled(1, Platform.TIKTOK, False)
    with closing(Database(path, clock=clock)) as d:
        assert d.original_button_enabled(1, Platform.INSTAGRAM)
        assert not d.original_button_enabled(2, Platform.INSTAGRAM)
        assert not d.original_button_enabled(1, Platform.TIKTOK) and not d.original_button_enabled(1, Platform.X)
        assert d.get_delivery_mode(1, DeliveryMode.ORIGINAL) is DeliveryMode.MEDIA


def test_file_database_uses_wal_and_restricted_permissions(tmp_path, clock):
    path = tmp_path / "data" / "bot.sqlite3"
    d = Database(path, clock=clock)
    d.migrate()
    mode = d._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    if sys.platform != "win32":
        assert os.stat(path).st_mode & 0o077 == 0, "database must not be group/world readable"
        assert os.stat(path.parent).st_mode & 0o077 == 0
    assert d.check_writable()
    d.close()


def test_video_cap_migration_preserves_uncapped_cache_and_stores_the_new_rendition(tmp_path, clock, monkeypatch):
    path = tmp_path / "bot.sqlite3"
    old_migrations = tmp_path / "old_migrations"
    old_migrations.mkdir()
    for migration in sorted(MIGRATIONS_DIR.glob("*.sql"))[:4]:
        shutil.copyfile(migration, old_migrations / migration.name)
    tid = "1700000000000000000"
    key = (Platform.X, tid, DeliveryMode.MEDIA)
    cap = 5_000_000
    newer = CachedPost(
        *key,
        expected_count=1,
        items=[CachedMediaItem(0, ItemKind.VIDEO, "video", "capped-file", size_bytes=cap)],
        video_cap_bytes=cap,
    )
    with closing(Database(path, clock=clock)) as d:
        with monkeypatch.context() as previous:
            previous.setattr("app.storage.db.MIGRATIONS_DIR", old_migrations)
            d.migrate()
        d._conn.execute(
            "INSERT INTO media_cache VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*key, 1, '[{"position":0,"kind":"video","send_as":"video","file_id":"old-file"}]',
             iso(clock()), "9999-01-01T00:00:00.000000Z"),
        )  # fmt: skip
        assert d.migrate() == ["005_video_caps_and_post_text.sql", "006_post_screenshots.sql", "007_photo_quality.sql"]
        d.put_media_cache(newer, ttl_seconds=60)
        d.set_video_cap(1, cap)
    with closing(Database(path, clock=clock)) as d:
        legacy = d.get_media_cache(*key)
        assert legacy.items[0].file_id == "old-file"
        assert not legacy.fits_video_cap(cap)
        assert d.get_media_cache(*key, cap) == newer
        assert d.get_video_cap(1) == cap and d.get_video_cap(2) is None
        clock.advance(seconds=61)
        d.purge_expired()
        assert d.get_media_cache(*key) == legacy and d.get_media_cache(*key, cap) is None


def test_reserve_accepts_then_dedupes_then_limits_per_user(db):
    job, _, _ = make_job(db, message_id=1)
    assert db.reserve_job(job, max_active_per_user=1) is ReserveOutcome.ACCEPTED
    # the SAME telegram event again -> duplicate, not a second job and not "busy"
    assert db.reserve_job(job, max_active_per_user=1) is ReserveOutcome.DUPLICATE
    again = job.model_copy(update={"id": "b" * 32})
    assert db.reserve_job(again, max_active_per_user=1) is ReserveOutcome.DUPLICATE
    # an intentional repeat = a NEW message id: not suppressed by dedupe, but the per-user cap applies
    other, _, _ = make_job(db, message_id=2)
    assert db.reserve_job(other, max_active_per_user=1) is ReserveOutcome.USER_BUSY
    assert db.reserve_job(other, max_active_per_user=2) is ReserveOutcome.ACCEPTED


def test_other_users_are_not_blocked(db):
    a, _, _ = make_job(db, owner_id=1, message_id=1)
    b, _, _ = make_job(db, owner_id=2, message_id=1)
    assert db.reserve_job(a, max_active_per_user=1) is ReserveOutcome.ACCEPTED
    assert db.reserve_job(b, max_active_per_user=1) is ReserveOutcome.ACCEPTED


def test_finished_jobs_free_the_user_slot(db):
    first, _, _ = make_job(db, message_id=1)
    db.reserve_job(first, max_active_per_user=1)
    db.transition(first.id, JobState.CANCELLED)
    second, _, _ = make_job(db, message_id=2)
    assert db.reserve_job(second, max_active_per_user=1) is ReserveOutcome.ACCEPTED


def test_callback_request_key_creates_distinct_job_without_overwriting_the_original(db):
    base, _, _ = make_job(db, message_id=5)
    db.reserve_job(base, max_active_per_user=5)
    db.transition(base.id, JobState.RUNNING)
    db.transition(base.id, JobState.PREPARING)
    db.transition(base.id, JobState.UPLOADING)
    db.transition(base.id, JobState.COMPLETED)
    cb, _, _ = make_job(db, message_id=5, mode=DeliveryMode.ORIGINAL, request_key="cbq-1", parent_job_id=base.id)
    assert db.reserve_job(cb, max_active_per_user=1) is ReserveOutcome.ACCEPTED
    # the same callback delivered twice is idempotent
    dup, _, _ = make_job(db, message_id=5, mode=DeliveryMode.ORIGINAL, request_key="cbq-1", parent_job_id=base.id)
    assert db.reserve_job(dup, max_active_per_user=1) is ReserveOutcome.DUPLICATE
    assert db.get_job(base.id).state is JobState.COMPLETED  # untouched


def test_legal_lifecycle_and_illegal_transitions(db):
    job, _, _ = make_job(db)
    db.reserve_job(job, max_active_per_user=1)
    for state in (JobState.RUNNING, JobState.PREPARING, JobState.UPLOADING, JobState.PARTIAL):
        assert db.transition(job.id, state).state is state
    with pytest.raises(IllegalTransitionError):
        db.transition(job.id, JobState.RUNNING)  # terminal -> anything
    j2, _, _ = make_job(db, message_id=2, owner_id=9)
    db.reserve_job(j2, max_active_per_user=1)
    with pytest.raises(IllegalTransitionError):
        db.transition(j2.id, JobState.UPLOADING)  # QUEUED cannot skip ahead
    with pytest.raises(IllegalTransitionError):
        db.transition(j2.id, JobState.COMPLETED)
    with pytest.raises(KeyError):
        db.transition("f" * 32, JobState.RUNNING)


@pytest.mark.parametrize(
    ("path", "final"),
    [
        ((JobState.RUNNING, JobState.FAILED), JobState.FAILED),
        ((JobState.CANCELLED,), JobState.CANCELLED),
        ((JobState.RUNNING, JobState.PREPARING, JobState.CANCELLED), JobState.CANCELLED),
        (
            (JobState.RUNNING, JobState.PREPARING, JobState.UPLOADING, JobState.DELIVERY_UNKNOWN),
            JobState.DELIVERY_UNKNOWN,
        ),
        ((JobState.RUNNING, JobState.PREPARING, JobState.UPLOADING, JobState.UNVERIFIED), JobState.UNVERIFIED),
        ((JobState.RUNNING, JobState.INTERRUPTED), JobState.INTERRUPTED),
    ],
)
def test_diagram_paths(db, path, final):
    job, _, _ = make_job(db)
    db.reserve_job(job, max_active_per_user=1)
    for state in path:
        db.transition(job.id, state, error_code=ErrorCode.CANCELLED if state is JobState.CANCELLED else None)
    assert db.get_job(job.id).state is final


def test_hostile_url_is_stored_verbatim_and_never_executed(db):
    # The URL validator already rejects whitespace, but the DB layer must be safe on its own:
    # build the record directly so the validator cannot mask a missing parameterisation.
    nasty = "https://x.com/s/status/1';DROP TABLE jobs;-- \" OR 1=1 /* \x00 */"
    job, _, _ = make_job(db)
    job = job.model_copy(update={"original_url": nasty})
    assert db.reserve_job(job, max_active_per_user=1) is ReserveOutcome.ACCEPTED
    assert db.get_job(job.id).original_url == nasty
    assert db.active_jobs()  # the table still exists and holds the job
    db.set_delivery_mode(1, DeliveryMode.MEDIA)  # and other tables are intact


def test_validator_blocks_the_same_payload_before_it_reaches_the_db():
    from app.core.errors import BotError
    from app.core.url_validator import validate_url

    with pytest.raises(BotError):
        validate_url("https://x.com/someuser/status/1700000000000?q=1'; DROP TABLE jobs;--")


def test_delivery_rows_update_counters_and_ordering(db):
    job, _, _ = make_job(db)
    db.reserve_job(job, max_active_per_user=1)
    db.record_delivery(job.id, 0, [0, 1, 2], "sent", [11, 12, 13])
    db.record_delivery(job.id, 1, [3, 4], "unknown", [])
    db.record_delivery(job.id, 2, [5], "failed", [], ErrorCode.FILE_TOO_LARGE)
    db.record_delivery(job.id, 3, [6, 7], "sent", [14, 15])
    j = db.get_job(job.id)
    assert j.delivered_count == 5  # only confirmed ("sent") batches count
    assert j.result_message_ids == [11, 12, 13, 14, 15]
    rows = db.list_deliveries(job.id)
    assert [r.batch_index for r in rows] == [0, 1, 2, 3]
    assert [r.outcome for r in rows] == ["sent", "unknown", "failed", "sent"]
    assert rows[2].error_code == "FILE_TOO_LARGE"


def test_failed_write_rolls_back_completely(db):
    # FK violation (no such job) must leave no partial row behind
    with pytest.raises(sqlite3.IntegrityError):
        db.record_delivery("e" * 32, 0, [0], "sent", [1])
    assert db._conn.execute("SELECT COUNT(*) FROM job_deliveries").fetchone()[0] == 0
    assert not db._conn.in_transaction


def test_startup_recovery_interrupts_only_nonterminal_jobs(db):
    queued, _, _ = make_job(db, owner_id=1)
    running, _, _ = make_job(db, owner_id=2)
    done, _, _ = make_job(db, owner_id=3)
    for j in (queued, running, done):
        db.reserve_job(j, max_active_per_user=1)
    db.transition(running.id, JobState.RUNNING)
    db.transition(done.id, JobState.CANCELLED)
    interrupted = db.interrupt_nonterminal()
    assert {j.id for j in interrupted} == {queued.id, running.id}
    assert db.get_job(queued.id).state is JobState.INTERRUPTED
    assert db.get_job(queued.id).error_code == "INTERRUPTED"
    assert db.get_job(done.id).state is JobState.CANCELLED
    assert db.active_jobs() == []


def test_ttl_purge_removes_expired_urls_and_deliveries(db, clock):
    old, _, _ = make_job(db, owner_id=1, ttl_hours=24)
    db.reserve_job(old, max_active_per_user=1)
    db.record_delivery(old.id, 0, [0], "sent", [1])
    db.transition(old.id, JobState.CANCELLED)
    clock.advance(hours=23)
    fresh, _, _ = make_job(db, owner_id=2, ttl_hours=24)  # TTL starts when the job is created
    db.reserve_job(fresh, max_active_per_user=1)
    db.transition(fresh.id, JobState.CANCELLED)
    clock.advance(hours=2)  # old is now 25h old, fresh is 2h old
    result = db.purge_expired()
    assert (result.jobs, result.deliveries) == (1, 1)
    assert db.get_job(old.id) is None  # its URL is gone
    assert db.get_job(fresh.id) is not None
    assert db._conn.execute("SELECT COUNT(*) FROM job_deliveries").fetchone()[0] == 0


def test_purge_never_deletes_an_active_job(db, clock):
    job, _, _ = make_job(db, ttl_hours=1)
    db.reserve_job(job, max_active_per_user=1)
    db.transition(job.id, JobState.RUNNING)
    clock.advance(hours=5)
    assert db.purge_expired().jobs == 0
    assert db.get_job(job.id) is not None


def test_preferences_default_and_update(db):
    assert db.get_delivery_mode(1, DeliveryMode.MEDIA) is DeliveryMode.MEDIA
    db.set_delivery_mode(1, DeliveryMode.ORIGINAL)
    assert db.get_delivery_mode(1, DeliveryMode.MEDIA) is DeliveryMode.ORIGINAL
    db.set_delivery_mode(1, DeliveryMode.MEDIA)
    assert db.get_delivery_mode(1, DeliveryMode.ORIGINAL) is DeliveryMode.MEDIA
    assert db.get_delivery_mode(2, DeliveryMode.MEDIA) is DeliveryMode.MEDIA  # per owner


def test_post_screenshot_file_ids_round_trip_expire_and_purge(db, clock):
    from app.storage.db import CachedScreenshot

    shot = CachedScreenshot("photo-file-id", "photo")
    db.put_post_screenshot(Platform.X, "1700000000000000000", shot, ttl_seconds=60)
    assert db.get_post_screenshot(Platform.X, "1700000000000000000") == shot
    assert db.get_post_screenshot(Platform.X, "1700000000000000001") is None
    assert db.get_post_screenshot(Platform.TIKTOK, "1700000000000000000") is None

    db.put_post_screenshot(Platform.X, "1700000000000000000", CachedScreenshot("doc-id", "document"), ttl_seconds=60)
    assert db.get_post_screenshot(Platform.X, "1700000000000000000") == CachedScreenshot("doc-id", "document")

    clock.advance(seconds=61)
    assert db.get_post_screenshot(Platform.X, "1700000000000000000") is None  # expired: never served
    db.purge_expired()
    with closing(db._conn.execute("SELECT COUNT(*) FROM post_screenshots")) as cur:
        assert cur.fetchone()[0] == 0

    db.put_post_screenshot(Platform.X, "1", shot, ttl_seconds=0)  # cache disabled
    db.put_post_screenshot(Platform.X, "2", CachedScreenshot("x", "video"), ttl_seconds=60)  # not a caption image
    db.put_post_screenshot(Platform.X, "3", CachedScreenshot("", "photo"), ttl_seconds=60)
    assert all(db.get_post_screenshot(Platform.X, pid) is None for pid in ("1", "2", "3"))

    db.put_post_screenshot(Platform.X, "4", shot, ttl_seconds=60)
    db.delete_post_screenshot(Platform.X, "4")
    assert db.get_post_screenshot(Platform.X, "4") is None

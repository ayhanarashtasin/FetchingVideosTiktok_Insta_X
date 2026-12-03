"""SQLite metadata store (T02.6).

Synchronous `sqlite3` behind one lock: every statement is a sub-millisecond local operation and
the bot is a bounded personal-use service, so a thread-pool/async wrapper would add complexity
without benefit. All SQL is parameterised. Reservation and state changes run in explicit
transactions; the database runs in WAL mode.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from app.core.contracts import (
    ACTIVE_STATES,
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    DeliveryMode,
    ItemKind,
    JobRecord,
    JobState,
    Platform,
)
from app.core.errors import ErrorCode, IllegalTransitionError

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
MEDIA_CACHE_MEM_LIMIT = 512


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


class ReserveOutcome(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    USER_BUSY = "user_busy"


@dataclass(frozen=True)
class PurgeResult:
    jobs: int
    deliveries: int


@dataclass(frozen=True)
class DeliveryRow:
    batch_index: int
    positions: list[int]
    outcome: str
    message_ids: list[int]
    error_code: str | None


@dataclass(frozen=True)
class CachedMediaItem:
    position: int
    kind: ItemKind
    send_as: str  # "photo" | "video" | "document"
    file_id: str
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    size_bytes: int | None = None


@dataclass(frozen=True)
class CachedPost:
    platform: Platform
    post_id: str
    delivery_mode: DeliveryMode
    expected_count: int | None
    items: list[CachedMediaItem]
    video_cap_bytes: int | None = None

    def fits_video_cap(self, cap: int | None) -> bool:
        return cap is None or all(
            item.kind is not ItemKind.VIDEO or (type(item.size_bytes) is int and 0 < item.size_bytes <= cap)
            for item in self.items
        )


@dataclass(frozen=True)
class CachedScreenshot:
    """A post's caption image that Telegram already holds: resend it by `file_id`, the same way (photo/document)."""

    file_id: str
    send_as: str  # "photo" | "document"


class Database:
    def __init__(self, path: Path | str, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._path = str(path)
        self._clock = clock
        self._lock = threading.RLock()
        self._media_mem: OrderedDict[tuple[str, str, str, int], tuple[CachedPost, str]] = OrderedDict()
        if self._path != ":memory:":
            parent = Path(self._path).parent
            parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(parent, 0o700)  # no-op semantics on Windows
        self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if self._path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            with contextlib.suppress(OSError):
                os.chmod(self._path, 0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction (BEGIN IMMEDIATE ... COMMIT / ROLLBACK)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # ------------------------------------------------------------------ migrations
    def migrate(self) -> list[str]:
        """Apply pending migrations in order. Returns the names applied."""
        applied: list[str] = []
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            done = {r["name"] for r in self._conn.execute("SELECT name FROM schema_migrations")}
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if sql_file.name in done:
                    continue
                script = sql_file.read_text(encoding="utf-8")
                # executescript() commits implicitly, so wrap it manually for atomicity.
                self._conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + script
                    + "\nINSERT INTO schema_migrations (name, applied_at) VALUES "
                    + f"('{sql_file.name}', '{iso(self._clock())}');"
                    + "\nCOMMIT;"
                )
                applied.append(sql_file.name)
        return applied

    def check_writable(self) -> bool:
        """Health probe: can we write a row inside a rolled-back transaction?"""
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._conn.execute("CREATE TABLE IF NOT EXISTS _health (x INTEGER)")
                    self._conn.execute("INSERT INTO _health VALUES (1)")
                finally:
                    self._conn.execute("ROLLBACK")
            return True
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------------ jobs
    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            id=row["id"],
            owner_id=row["owner_id"],
            chat_id=row["chat_id"],
            origin_message_id=row["origin_message_id"],
            original_url=row["original_url"],
            platform=Platform(row["platform"]),
            delivery_mode=DeliveryMode(row["delivery_mode"]),
            state=JobState(row["state"]),
            request_key=row["request_key"],
            expected_count=row["expected_count"],
            delivered_count=row["delivered_count"],
            result_message_ids=json.loads(row["result_message_ids"]),
            error_code=row["error_code"],
            parent_job_id=row["parent_job_id"],
            status_message_id=row["status_message_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            expires_at=row["expires_at"],
            video_cap_bytes=row["video_cap_bytes"],
            inline_photos=bool(row["photo_sd"]),  # Preserve the old HD + SD selection as inline photos.
        )

    def new_job_record(
        self,
        *,
        job_id: str,
        owner_id: int,
        chat_id: int,
        origin_message_id: int,
        original_url: str,
        platform: Platform,
        delivery_mode: DeliveryMode,
        ttl_hours: int,
        request_key: str = "",
        parent_job_id: str | None = None,
        video_cap_bytes: int | None = None,
        inline_photos: bool = False,
    ) -> JobRecord:
        now = self._clock()
        return JobRecord(
            id=job_id,
            owner_id=owner_id,
            chat_id=chat_id,
            origin_message_id=origin_message_id,
            original_url=original_url,
            platform=platform,
            delivery_mode=delivery_mode,
            state=JobState.QUEUED,
            request_key=request_key,
            parent_job_id=parent_job_id,
            created_at=iso(now),
            updated_at=iso(now),
            expires_at=iso(now + timedelta(hours=ttl_hours)),
            video_cap_bytes=video_cap_bytes,
            inline_photos=inline_photos,
        )

    def reserve_job(self, job: JobRecord, *, max_active_per_user: int) -> ReserveOutcome:
        """Atomically enforce the per-user active-job cap and insert the job.

        The unique key makes a repeated Telegram event (same chat, message, mode and request key)
        a no-op instead of a second job.
        """
        return self._reserve_jobs((job,), max_active_per_user=max_active_per_user)

    def has_batch(self, job: JobRecord) -> bool:
        """Check the originating Telegram message, independent of later delivery-mode changes."""
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM jobs WHERE chat_id = ? AND origin_message_id = ? "
                "AND request_key GLOB 'batch:*' AND parent_job_id IS NULL LIMIT 1",
                (job.chat_id, job.origin_message_id),
            ).fetchone()
        return existing is not None

    def reserve_batch(self, jobs: Sequence[JobRecord]) -> ReserveOutcome:
        """Reserve all jobs from one message together; only an idle owner can start a batch."""
        return self._reserve_jobs(jobs, max_active_per_user=1, batch=True)

    def _reserve_jobs(
        self, jobs: Sequence[JobRecord], *, max_active_per_user: int, batch: bool = False
    ) -> ReserveOutcome:
        first = jobs[0]
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._tx() as conn:
            if batch:
                duplicate = self.has_batch(first)
            else:
                existing = conn.execute(
                    "SELECT 1 FROM jobs WHERE chat_id = ? AND origin_message_id = ? "
                    "AND delivery_mode = ? AND request_key = ?",
                    (first.chat_id, first.origin_message_id, first.delivery_mode.value, first.request_key),
                ).fetchone()
                duplicate = existing is not None
            if duplicate:
                return ReserveOutcome.DUPLICATE
            (active,) = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE owner_id = ? AND state IN ({placeholders})",
                (first.owner_id, *[s.value for s in ACTIVE_STATES]),
            ).fetchone()
            if active >= max_active_per_user:
                return ReserveOutcome.USER_BUSY
            conn.executemany(
                "INSERT INTO jobs (id, owner_id, chat_id, origin_message_id, original_url, platform, "
                "delivery_mode, state, request_key, expected_count, delivered_count, result_message_ids, "
                "error_code, parent_job_id, status_message_id, created_at, updated_at, expires_at, video_cap_bytes, "
                "photo_sd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    (
                        job.id,
                        job.owner_id,
                        job.chat_id,
                        job.origin_message_id,
                        job.original_url,
                        job.platform.value,
                        job.delivery_mode.value,
                        job.state.value,
                        job.request_key,
                        job.expected_count,
                        job.delivered_count,
                        json.dumps(job.result_message_ids),
                        job.error_code,
                        job.parent_job_id,
                        job.status_message_id,
                        job.created_at,
                        job.updated_at,
                        job.expires_at,
                        job.video_cap_bytes,
                        job.inline_photos,
                    )
                    for job in jobs
                ),
            )
        return ReserveOutcome.ACCEPTED

    def cancel_queued_jobs(self, job_ids: Sequence[str]) -> None:
        if not job_ids:
            return
        now = iso(self._clock())
        with self._tx() as conn:
            updated = conn.executemany(
                "UPDATE jobs SET state = ?, updated_at = ? WHERE id = ? AND state = ?",
                ((JobState.CANCELLED.value, now, job_id, JobState.QUEUED.value) for job_id in job_ids),
            )
            if updated.rowcount != len(job_ids):
                raise IllegalTransitionError("one or more jobs are no longer queued")

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def transition(
        self,
        job_id: str,
        new_state: JobState,
        *,
        error_code: ErrorCode | str | None = None,
        expected_count: int | None = None,
    ) -> JobRecord:
        """Move a job along the lifecycle diagram; illegal moves raise IllegalTransitionError."""
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            current = JobState(row["state"])
            if new_state not in ALLOWED_TRANSITIONS.get(current, frozenset()):
                raise IllegalTransitionError(f"{current.value} -> {new_state.value}")
            conn.execute(
                "UPDATE jobs SET state = ?, updated_at = ?, "
                "error_code = COALESCE(?, error_code), expected_count = COALESCE(?, expected_count) "
                "WHERE id = ?",
                (
                    new_state.value,
                    iso(self._clock()),
                    str(error_code) if error_code is not None else None,
                    expected_count,
                    job_id,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def set_status_message(self, job_id: str, message_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE jobs SET status_message_id = ?, updated_at = ? WHERE id = ?",
                (message_id, iso(self._clock()), job_id),
            )

    def record_delivery(
        self,
        job_id: str,
        batch_index: int,
        positions: list[int],
        outcome: str,
        message_ids: list[int],
        error_code: ErrorCode | str | None = None,
    ) -> None:
        """Persist one batch outcome and keep the job's confirmed counters in step."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO job_deliveries (job_id, batch_index, positions, outcome, "
                "message_ids, error_code, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    job_id,
                    batch_index,
                    json.dumps(positions),
                    outcome,
                    json.dumps(message_ids),
                    str(error_code) if error_code is not None else None,
                    iso(self._clock()),
                ),
            )
            if outcome == "sent":
                row = conn.execute(
                    "SELECT delivered_count, result_message_ids FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
                if row:
                    ids = json.loads(row["result_message_ids"]) + message_ids
                    conn.execute(
                        "UPDATE jobs SET delivered_count = ?, result_message_ids = ?, updated_at = ? WHERE id = ?",
                        (row["delivered_count"] + len(positions), json.dumps(ids), iso(self._clock()), job_id),
                    )

    def list_deliveries(self, job_id: str) -> list[DeliveryRow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_deliveries WHERE job_id = ? ORDER BY batch_index", (job_id,)
            ).fetchall()
        return [
            DeliveryRow(
                r["batch_index"],
                json.loads(r["positions"]),
                r["outcome"],
                json.loads(r["message_ids"]),
                r["error_code"],
            )
            for r in rows
        ]

    def active_jobs(self, owner_id: int | None = None) -> list[JobRecord]:
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        sql = f"SELECT * FROM jobs WHERE state IN ({placeholders})"
        params: list[object] = [s.value for s in ACTIVE_STATES]
        if owner_id is not None:
            sql += " AND owner_id = ?"
            params.append(owner_id)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY created_at", params).fetchall()
        return [self._row_to_job(r) for r in rows]

    # ------------------------------------------------------------------ recovery / retention
    def interrupt_nonterminal(self) -> list[JobRecord]:
        """Startup recovery: every job left in a non-terminal state belongs to a dead process."""
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        now = iso(self._clock())
        with self._tx() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE state IN ({placeholders})",
                [s.value for s in ACTIVE_STATES],
            ).fetchall()
            conn.execute(
                f"UPDATE jobs SET state = ?, error_code = ?, updated_at = ? WHERE state IN ({placeholders})",
                (JobState.INTERRUPTED.value, ErrorCode.INTERRUPTED.value, now, *[s.value for s in ACTIVE_STATES]),
            )
        interrupted = []
        for r in rows:
            job = self._row_to_job(r)
            interrupted.append(
                job.model_copy(update={"state": JobState.INTERRUPTED, "error_code": ErrorCode.INTERRUPTED.value})
            )
        return interrupted

    def purge_expired(self) -> PurgeResult:
        """Delete jobs (and, by cascade, their delivery rows) whose TTL has passed.

        Only terminal jobs are purged; a still-active job is never deleted from under its worker.
        """
        now = iso(self._clock())
        placeholders = ",".join("?" for _ in TERMINAL_STATES)
        with self._tx() as conn:
            (deliveries,) = conn.execute(
                f"SELECT COUNT(*) FROM job_deliveries WHERE job_id IN "
                f"(SELECT id FROM jobs WHERE expires_at <= ? AND state IN ({placeholders}))",
                (now, *[s.value for s in TERMINAL_STATES]),
            ).fetchone()
            cur = conn.execute(
                f"DELETE FROM jobs WHERE expires_at <= ? AND state IN ({placeholders})",
                (now, *[s.value for s in TERMINAL_STATES]),
            )
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("DELETE FROM media_cache WHERE expires_at <= ?", (now,))
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("DELETE FROM post_screenshots WHERE expires_at <= ?", (now,))
            expired_keys = [k for k, (_entry, exp) in self._media_mem.items() if exp <= now]
            for k in expired_keys:
                self._media_mem.pop(k, None)
        return PurgeResult(jobs=cur.rowcount, deliveries=deliveries)

    # ------------------------------------------------------------------ media file_id cache
    def get_media_cache(
        self, platform: Platform, post_id: str, delivery_mode: DeliveryMode, video_cap_bytes: int | None = None
    ) -> CachedPost | None:
        key = (platform.value, post_id, delivery_mode.value, video_cap_bytes or 0)
        now = iso(self._clock())
        with self._lock:
            mem = self._media_mem.get(key)
            if mem is not None:
                entry, expires_at = mem
                if expires_at > now:
                    self._media_mem.move_to_end(key)
                    return entry
                self._media_mem.pop(key, None)
            try:
                row = self._conn.execute(
                    "SELECT expected_count, items_json, expires_at FROM media_cache "
                    "WHERE platform = ? AND post_id = ? AND delivery_mode = ? AND video_cap_bytes = ? "
                    "AND expires_at > ?",
                    (*key, now),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            if row is None:
                return None
            try:
                raw_items = json.loads(row["items_json"])
                items = [
                    CachedMediaItem(
                        position=int(i["position"]),
                        kind=ItemKind(i["kind"]),
                        send_as=str(i["send_as"]),
                        file_id=str(i["file_id"]),
                        width=i.get("width"),
                        height=i.get("height"),
                        duration_seconds=i.get("duration_seconds"),
                        size_bytes=i.get("size_bytes"),
                    )
                    for i in raw_items
                ]
            except (ValueError, KeyError, TypeError):
                return None
            if not items:
                return None
            entry = CachedPost(
                platform=platform,
                post_id=post_id,
                delivery_mode=delivery_mode,
                expected_count=row["expected_count"],
                items=items,
                video_cap_bytes=video_cap_bytes,
            )
            self._media_mem[key] = (entry, row["expires_at"])
            self._media_mem.move_to_end(key)
            while len(self._media_mem) > MEDIA_CACHE_MEM_LIMIT:
                self._media_mem.popitem(last=False)
            return entry

    def put_media_cache(self, entry: CachedPost, *, ttl_seconds: int) -> None:
        if ttl_seconds <= 0 or not entry.items:
            return
        now_dt = self._clock()
        now = iso(now_dt)
        expires_at = iso(now_dt + timedelta(seconds=ttl_seconds))
        payload = json.dumps([asdict(item) for item in entry.items])
        key = (entry.platform.value, entry.post_id, entry.delivery_mode.value, entry.video_cap_bytes or 0)
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO media_cache "
                "(platform, post_id, delivery_mode, video_cap_bytes, expected_count, items_json, "
                "created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
                (*key, entry.expected_count, payload, now, expires_at),
            )
            self._media_mem[key] = (entry, expires_at)
            self._media_mem.move_to_end(key)
            while len(self._media_mem) > MEDIA_CACHE_MEM_LIMIT:
                self._media_mem.popitem(last=False)

    def delete_media_cache(
        self, platform: Platform, post_id: str, delivery_mode: DeliveryMode, video_cap_bytes: int | None = None
    ) -> None:
        key = (platform.value, post_id, delivery_mode.value, video_cap_bytes or 0)
        with self._tx() as conn:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute(
                    "DELETE FROM media_cache "
                    "WHERE platform = ? AND post_id = ? AND delivery_mode = ? AND video_cap_bytes = ?",
                    key,
                )
            self._media_mem.pop(key, None)

    # ------------------------------------------------------------------ caption image file_id cache
    def get_post_screenshot(self, platform: Platform, post_id: str) -> CachedScreenshot | None:
        now = iso(self._clock())
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT file_id, send_as FROM post_screenshots "
                    "WHERE platform = ? AND post_id = ? AND expires_at > ?",
                    (platform.value, post_id, now),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
        if row is None or not row["file_id"] or row["send_as"] not in ("photo", "document"):
            return None
        return CachedScreenshot(file_id=str(row["file_id"]), send_as=str(row["send_as"]))

    def put_post_screenshot(
        self, platform: Platform, post_id: str, shot: CachedScreenshot, *, ttl_seconds: int
    ) -> None:
        if ttl_seconds <= 0 or not shot.file_id or shot.send_as not in ("photo", "document"):
            return
        now_dt = self._clock()
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO post_screenshots (platform, post_id, file_id, send_as, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    platform.value,
                    post_id,
                    shot.file_id,
                    shot.send_as,
                    iso(now_dt),
                    iso(now_dt + timedelta(seconds=ttl_seconds)),
                ),
            )

    def delete_post_screenshot(self, platform: Platform, post_id: str) -> None:
        with self._tx() as conn, contextlib.suppress(sqlite3.OperationalError):
            conn.execute("DELETE FROM post_screenshots WHERE platform = ? AND post_id = ?", (platform.value, post_id))

    # ------------------------------------------------------------------ preferences
    def inline_photos_enabled(self, owner_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT photo_sd FROM photo_quality_preferences WHERE owner_id = ?", (owner_id,)
            ).fetchone()
        return bool(row["photo_sd"]) if row else False

    def set_inline_photos_enabled(self, owner_id: int, enabled: bool) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO photo_quality_preferences (owner_id, photo_sd) VALUES (?, ?) "
                "ON CONFLICT(owner_id) DO UPDATE SET photo_sd = excluded.photo_sd",
                (owner_id, enabled),
            )

    def get_video_cap(self, owner_id: int) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT max_bytes FROM video_cap_preferences WHERE owner_id = ?", (owner_id,)
            ).fetchone()
        return row["max_bytes"] if row else None

    def set_video_cap(self, owner_id: int, max_bytes: int | None) -> None:
        with self._tx() as conn:
            if max_bytes is None:
                conn.execute("DELETE FROM video_cap_preferences WHERE owner_id = ?", (owner_id,))
            else:
                conn.execute(
                    "INSERT INTO video_cap_preferences (owner_id, max_bytes) VALUES (?, ?) "
                    "ON CONFLICT(owner_id) DO UPDATE SET max_bytes = excluded.max_bytes",
                    (owner_id, max_bytes),
                )

    def get_delivery_mode(self, owner_id: int, default: DeliveryMode) -> DeliveryMode:
        with self._lock:
            row = self._conn.execute("SELECT delivery_mode FROM preferences WHERE owner_id = ?", (owner_id,)).fetchone()
        return DeliveryMode(row["delivery_mode"]) if row else default

    def set_delivery_mode(self, owner_id: int, mode: DeliveryMode) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO preferences (owner_id, delivery_mode) VALUES (?, ?) "
                "ON CONFLICT(owner_id) DO UPDATE SET delivery_mode = excluded.delivery_mode",
                (owner_id, mode.value),
            )

    def original_button_enabled(self, owner_id: int, platform: Platform) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT enabled FROM original_button_preferences WHERE owner_id = ? AND platform = ?",
                (owner_id, platform.value),
            ).fetchone()
        return (platform is Platform.X) if row is None else bool(row["enabled"])

    def set_original_button_enabled(self, owner_id: int, platform: Platform, enabled: bool) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO original_button_preferences (owner_id, platform, enabled) VALUES (?, ?, ?) "
                "ON CONFLICT(owner_id, platform) DO UPDATE SET enabled = excluded.enabled",
                (owner_id, platform.value, int(enabled)),
            )

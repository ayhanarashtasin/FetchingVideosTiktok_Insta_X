"""Shared application context injected into handlers (`ctx` workflow-data key)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.config import Settings
from app.core.contracts import DeliveryMode, ExtractionRequest, JobRecord, Platform
from app.core.job_queue import BatchPosition, JobHandle, JobQueue, SubmitResult
from app.core.ports import Notifier
from app.core.url_validator import ValidatedUrl
from app.storage.db import Database


@dataclass
class AppContext:
    settings: Settings
    db: Database
    queue: JobQueue
    notifier: Notifier
    extra_hosts: dict[str, Platform] = field(default_factory=dict)

    def enqueue(
        self,
        *,
        owner_id: int,
        chat_id: int,
        origin_message_id: int,
        validated: ValidatedUrl,
        mode: DeliveryMode,
        request_key: str = "",
        parent_job_id: str | None = None,
        video_cap_bytes: int | None = None,
        inline_photos: bool | None = None,
    ) -> SubmitResult:
        """Create a job for an already-validated URL and try to reserve a queue slot."""
        job, request = self._new_job(
            owner_id=owner_id,
            chat_id=chat_id,
            origin_message_id=origin_message_id,
            validated=validated,
            mode=mode,
            request_key=request_key,
            parent_job_id=parent_job_id,
            video_cap_bytes=video_cap_bytes,
            inline_photos=self.db.inline_photos_enabled(owner_id) if inline_photos is None else inline_photos,
        )
        return self.queue.submit(job, request, validated)

    def enqueue_batch(
        self,
        *,
        owner_id: int,
        chat_id: int,
        origin_message_id: int,
        links: Sequence[tuple[int, ValidatedUrl]],
        total: int,
        mode: DeliveryMode,
        video_cap_bytes: int | None = None,
    ) -> SubmitResult:
        handles = []
        inline_photos = self.db.inline_photos_enabled(owner_id)
        for number, validated in links:
            job, request = self._new_job(
                owner_id=owner_id,
                chat_id=chat_id,
                origin_message_id=origin_message_id,
                validated=validated,
                mode=mode,
                request_key=f"batch:{number}",
                video_cap_bytes=video_cap_bytes,
                inline_photos=inline_photos,
            )
            handles.append(JobHandle(job, request, validated, batch=BatchPosition(number, total)))
        return self.queue.submit_batch(handles)

    def _new_job(
        self,
        *,
        owner_id: int,
        chat_id: int,
        origin_message_id: int,
        validated: ValidatedUrl,
        mode: DeliveryMode,
        request_key: str,
        parent_job_id: str | None = None,
        video_cap_bytes: int | None = None,
        inline_photos: bool,
    ) -> tuple[JobRecord, ExtractionRequest]:
        job_id = uuid.uuid4()
        job = self.db.new_job_record(
            job_id=job_id.hex,
            owner_id=owner_id,
            chat_id=chat_id,
            origin_message_id=origin_message_id,
            original_url=validated.original_url,
            platform=validated.platform,
            delivery_mode=mode,
            ttl_hours=self.settings.job_metadata_ttl_hours,
            request_key=request_key,
            parent_job_id=parent_job_id,
            video_cap_bytes=video_cap_bytes,
            inline_photos=inline_photos,
        )
        request = ExtractionRequest(
            job_id=job_id,
            owner_id=owner_id,
            chat_id=chat_id,
            origin_message_id=origin_message_id,
            original_url=validated.original_url,
            extraction_url=validated.extraction_url,
            platform=validated.platform,
            delivery_mode=mode,
            post_hint=validated.post_hint,
            video_cap_bytes=video_cap_bytes,
        )
        return job, request

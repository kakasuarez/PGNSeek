"""
app/review/tasks.py

Celery worker for opening reviews.

Jobs survive a worker that dies mid-review (crash, out of memory, redeploy):

- The task is acknowledged only when it finishes (`task_acks_late`), so the broker
  redelivers it if the worker is lost: at once if only the worker's child process
  died, otherwise after REVIEW_REDELIVERY_SECONDS (Redis's visibility timeout).
- Each attempt claims the job in MongoDB and keeps a heartbeat on it. A delivery
  can claim a job only while it is queued, or running with a stale heartbeat, so
  a redelivered task never runs alongside a live attempt: it waits and checks
  again instead. Every write an attempt makes is conditioned on its attempt
  number, so an attempt that was taken over cannot overwrite its successor.
- After REVIEW_MAX_ATTEMPTS attempts the job is marked failed, so a PGN that
  keeps crashing the worker is not retried forever.
- A job running longer than REVIEW_JOB_TIMEOUT_SECONDS is stopped and marked failed.
"""

import asyncio
import contextlib
import os
from datetime import datetime, timedelta, timezone
import tempfile
import structlog
from celery import Celery
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from app.config import settings
from app.review.schemas import ReviewJob
from app.review.sources.factory import create_source
from app.review.service import AnalyzerService
from supabase import create_client, Client

log = structlog.get_logger()

# Initialize Supabase client
supabase: Client = create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY)

celery_app = Celery(
    "pgnseek_tasks",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
)
celery_app.conf.update(
    # Acknowledge after the task finishes, and requeue it if the worker is lost
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Reviews are long: don't let one worker reserve jobs another could start
    worker_prefetch_multiplier=1,
    # Unacknowledged tasks are redelivered after this long. Redelivering a task
    # that is still running is harmless: the heartbeat makes it wait (see above).
    broker_transport_options={"visibility_timeout": settings.REVIEW_REDELIVERY_SECONDS},
)


class RetryLater(Exception):
    """The job cannot start now: another attempt is alive, or MongoDB is unreachable."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _claim(db: AsyncIOMotorDatabase, job_id: str) -> dict | None:
    """Start an attempt on the job. Returns the updated job, or None if it can't be claimed."""
    stale = _now() - timedelta(seconds=settings.REVIEW_STALE_SECONDS)
    return await db.review_jobs.find_one_and_update(
        {
            "_id": job_id,
            "$or": [
                {"status": "queued"},
                {"status": "running", "heartbeat_at": {"$lt": stale}},
                # Jobs started before heartbeats existed
                {"status": "running", "heartbeat_at": {"$exists": False}},
            ],
        },
        {
            "$set": {"status": "running", "heartbeat_at": _now()},
            "$inc": {"attempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )


async def _heartbeat(db: AsyncIOMotorDatabase, job_id: str, attempt: int) -> None:
    while True:
        await asyncio.sleep(settings.REVIEW_HEARTBEAT_SECONDS)
        try:
            await db.review_jobs.update_one(
                {"_id": job_id, "status": "running", "attempts": attempt},
                {"$set": {"heartbeat_at": _now()}},
            )
        except Exception as exc:
            # A missed beat only matters if they keep failing for REVIEW_STALE_SECONDS
            log.warning("task_review_heartbeat_failed", job_id=job_id, error=str(exc))


async def _remove_upload(object_key: str) -> None:
    try:
        await asyncio.to_thread(
            supabase.storage.from_(settings.SUPABASE_BUCKET).remove, [object_key]
        )
    except Exception as cleanup_err:
        log.warning("cleanup_storage_failed", error=str(cleanup_err))


async def process_job(job: ReviewJob):
    job_id = str(job.job_id)

    client = AsyncIOMotorClient(settings.MONGODB_URI)
    db = client[settings.MONGODB_DB]

    try:
        try:
            claimed = await _claim(db, job_id)
            current = (
                None
                if claimed
                else await db.review_jobs.find_one({"_id": job_id}, {"status": 1})
            )
        except PyMongoError as exc:
            raise RetryLater(f"MongoDB unavailable: {exc}") from exc

        if claimed is None:
            if current is not None and current.get("status") == "running":
                # Another attempt's heartbeat is fresh: it may still be working
                raise RetryLater("another attempt is running")
            # Finished, failed, or expired: nothing to do
            log.info(
                "task_review_opening_skipped",
                job_id=job_id,
                status=current.get("status") if current else None,
            )
            return

        attempt = claimed["attempts"]
        if attempt > settings.REVIEW_MAX_ATTEMPTS:
            log.error(
                "task_review_opening_gave_up", job_id=job_id, attempts=attempt - 1
            )
            await db.review_jobs.update_one(
                {"_id": job_id, "attempts": attempt},
                {
                    "$set": {
                        "status": "failed",
                        "error": (
                            f"The review stopped unexpectedly {attempt - 1} times, "
                            "so it was abandoned. The PGN file may be too large: "
                            "try a smaller one."
                        ),
                    }
                },
            )
            await _remove_upload(job.source_config.temp_file)
            return

        if attempt > 1:
            log.warning("task_review_opening_resumed", job_id=job_id, attempt=attempt)
        await _run_attempt(db, job, attempt)
    finally:
        # Each job opens its own client: close it, or connections pile up in the worker
        client.close()


async def _run_attempt(db: AsyncIOMotorDatabase, job: ReviewJob, attempt: int):
    job_id = str(job.job_id)
    # Writes are conditioned on the attempt, so one that was taken over changes nothing
    this_attempt = {"_id": job_id, "attempts": attempt}

    object_key = job.source_config.temp_file
    local_temp_path = None
    service = None
    heartbeat = asyncio.create_task(_heartbeat(db, job_id, attempt))

    try:
        # Download the PGN from Supabase Storage
        res = await asyncio.to_thread(
            supabase.storage.from_(settings.SUPABASE_BUCKET).download, object_key
        )

        # Created only after a successful download, so a failed one leaks no file handle
        local_temp_fd, local_temp_path = tempfile.mkstemp(suffix=".pgn")
        with os.fdopen(local_temp_fd, "wb") as f:
            f.write(res)

        job.source_config.temp_file = local_temp_path

        source = create_source(job)
        player = source.player

        service = AnalyzerService(db)

        # The review lives for REVIEW_TTL_SECONDS from completion; positions expire with the job
        expires_at = _now() + timedelta(seconds=settings.REVIEW_TTL_SECONDS)
        try:
            report = await asyncio.wait_for(
                service.review(
                    source.iter_games(), player, tree_id=job_id, expires_at=expires_at
                ),
                timeout=settings.REVIEW_JOB_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            hours = settings.REVIEW_JOB_TIMEOUT_SECONDS / 3600
            raise RuntimeError(
                f"The review took longer than {hours:g} hours and was stopped. "
                "Try a smaller PGN file."
            ) from None

        await db.review_jobs.update_one(
            this_attempt,
            {
                "$set": {
                    "status": "completed",
                    "report": report,
                    "expires_at": expires_at,
                }
            },
        )
        log.info("task_review_opening_completed", job_id=job_id, attempt=attempt)

    except Exception as exc:
        log.error(
            "task_review_opening_failed", job_id=job_id, error=str(exc), exc_info=True
        )
        await db.review_jobs.update_one(
            this_attempt, {"$set": {"status": "failed", "error": str(exc)}}
        )
        raise exc
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
        # Each step is guarded separately, so one failure cannot skip the others.
        # The engine goes first: a Stockfish process left behind outlives the job.
        if service is not None:
            try:
                service.close()
            except Exception as cleanup_err:
                log.warning("cleanup_engine_failed", error=str(cleanup_err))
        try:
            if local_temp_path is not None and os.path.exists(local_temp_path):
                os.remove(local_temp_path)
        except Exception as cleanup_err:
            log.warning("cleanup_temp_file_failed", error=str(cleanup_err))
        # Only reached when the attempt ended: if the worker died, the upload is kept
        # for the next attempt
        await _remove_upload(object_key)


@celery_app.task(
    bind=True, name="app.review.tasks.review_opening_task", max_retries=None
)
def review_opening_task(self, job_dict: dict):
    job = ReviewJob(**job_dict)
    log.info("task_review_opening_started", job_id=str(job.job_id))
    try:
        asyncio.run(process_job(job))
    except RetryLater as exc:
        # Unbounded, but a job is either finished by a live attempt, claimed once
        # that attempt's heartbeat goes stale, or removed when it expires
        log.info(
            "task_review_opening_retry_later", job_id=str(job.job_id), reason=str(exc)
        )
        raise self.retry(countdown=settings.REVIEW_STALE_SECONDS)

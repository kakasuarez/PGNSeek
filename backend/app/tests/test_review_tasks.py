"""
Tests for the review worker: claiming and resuming jobs, cleanup, and the local
engine's shutdown.

Run from backend/: .venv/bin/python -m pytest app/tests
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo.errors import ServerSelectionTimeoutError

import app.review.tasks as tasks
from app.review.analyzers.local import LocalAnalyzer
from app.review.schemas import ReviewJob, UploadSourceConfig
from app.tests.fake_mongo import FakeDB


def ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def job_doc(db: FakeDB, job: ReviewJob) -> dict:
    return asyncio.run(db.review_jobs.find_one({"_id": str(job.job_id)}))


def set_job(db: FakeDB, job: ReviewJob, **fields) -> None:
    """Replace the job's document, as the API or an earlier attempt left it."""
    db.review_jobs.documents = [{"_id": str(job.job_id), **fields}]


@pytest.fixture
def worker(monkeypatch):
    """process_job on a queued job, with MongoDB faked and Supabase and the analyzer mocked."""
    db = FakeDB()
    client = MagicMock()
    client.__getitem__.return_value = db
    monkeypatch.setattr(tasks, "AsyncIOMotorClient", MagicMock(return_value=client))

    storage = MagicMock()
    storage.download.return_value = b'[White "me"]\n[Black "them"]\n\n1. e4 *'
    supabase = MagicMock()
    supabase.storage.from_.return_value = storage
    monkeypatch.setattr(tasks, "supabase", supabase)

    service = MagicMock()
    service.review = AsyncMock(return_value={"summary": {}})
    monkeypatch.setattr(tasks, "AnalyzerService", MagicMock(return_value=service))

    job = ReviewJob(
        source="upload",
        source_config=UploadSourceConfig(temp_file="job.pgn", player="me"),
    )
    set_job(db, job, status="queued")
    return job, storage, service, db


def test_engine_is_closed_when_storage_cleanup_fails(worker):
    job, storage, service, db = worker
    storage.remove.side_effect = RuntimeError("storage unavailable")

    asyncio.run(tasks.process_job(job))

    service.close.assert_called_once()
    storage.remove.assert_called_once_with(["job.pgn"])
    assert job_doc(db, job)["status"] == "completed"


def test_storage_is_cleaned_when_engine_close_fails(worker):
    job, storage, service, _ = worker
    service.close.side_effect = RuntimeError("engine stuck")

    asyncio.run(tasks.process_job(job))

    storage.remove.assert_called_once_with(["job.pgn"])


def test_engine_is_closed_when_review_fails(worker):
    job, storage, service, db = worker
    service.review.side_effect = RuntimeError("analysis crashed")

    with pytest.raises(RuntimeError):
        asyncio.run(tasks.process_job(job))

    service.close.assert_called_once()
    storage.remove.assert_called_once_with(["job.pgn"])
    assert job_doc(db, job)["status"] == "failed"


def test_local_analyzer_force_closes_an_engine_that_cannot_quit():
    analyzer = LocalAnalyzer(depth=1, engine_path=None)
    engine = MagicMock()
    engine.quit.side_effect = RuntimeError("engine terminated")
    analyzer._engine = engine

    analyzer.close()

    engine.close.assert_called_once()
    assert analyzer._engine is None
    analyzer.close()  # a second close is a no-op
    engine.quit.assert_called_once()


def test_no_file_handle_leaks_when_download_fails(worker, monkeypatch):
    job, storage, service, db = worker
    storage.download.side_effect = RuntimeError("download failed")
    opened = []
    mkstemp = tasks.tempfile.mkstemp

    def spy_mkstemp(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        opened.append((fd, path))
        return fd, path

    monkeypatch.setattr(tasks.tempfile, "mkstemp", spy_mkstemp)

    with pytest.raises(RuntimeError):
        asyncio.run(tasks.process_job(job))

    for fd, path in opened:
        os.unlink(path)  # in case the test fails, keep the temp dir clean
        with pytest.raises(OSError):
            os.fstat(fd)  # the handle must be closed
    assert job_doc(db, job)["status"] == "failed"


@pytest.mark.parametrize(
    "failure, raises",
    [(None, None), ("review", RuntimeError), ("claim", tasks.RetryLater)],
)
def test_mongo_client_is_closed(worker, monkeypatch, failure, raises):
    job, _, service, db = worker
    client = tasks.AsyncIOMotorClient.return_value
    if failure == "review":
        service.review.side_effect = RuntimeError("analysis crashed")
    if failure == "claim":
        monkeypatch.setattr(
            db.review_jobs,
            "find_one_and_update",
            AsyncMock(side_effect=ServerSelectionTimeoutError("database unavailable")),
        )

    if raises is None:
        asyncio.run(tasks.process_job(job))
    else:
        with pytest.raises(raises):
            asyncio.run(tasks.process_job(job))

    client.close.assert_called_once()


# -- Claiming and resuming jobs -----------------------------------------------


def test_queued_job_is_claimed_and_completed(worker):
    job, storage, service, db = worker

    asyncio.run(tasks.process_job(job))

    doc = job_doc(db, job)
    assert doc["status"] == "completed"
    assert doc["attempts"] == 1
    assert doc["heartbeat_at"] > ago(60)
    storage.remove.assert_called_once_with(["job.pgn"])


@pytest.mark.parametrize(
    "previous",
    [
        {"heartbeat_at": ago(3600), "attempts": 1},  # the worker died an hour ago
        {},  # started before heartbeats existed
    ],
)
def test_job_left_running_by_a_dead_worker_is_resumed(worker, previous):
    job, storage, service, db = worker
    set_job(db, job, status="running", **previous)

    asyncio.run(tasks.process_job(job))

    doc = job_doc(db, job)
    assert doc["status"] == "completed"
    assert doc["attempts"] == previous.get("attempts", 0) + 1
    service.review.assert_awaited_once()


def test_job_with_a_live_attempt_is_retried_later(worker):
    job, storage, service, db = worker
    set_job(db, job, status="running", heartbeat_at=ago(5), attempts=1)

    with pytest.raises(tasks.RetryLater):
        asyncio.run(tasks.process_job(job))

    # Nothing was touched: the live attempt still needs the upload
    doc = job_doc(db, job)
    assert (doc["status"], doc["attempts"]) == ("running", 1)
    service.review.assert_not_awaited()
    storage.download.assert_not_called()
    storage.remove.assert_not_called()


def test_job_is_abandoned_after_max_attempts(worker):
    job, storage, service, db = worker
    max_attempts = tasks.settings.REVIEW_MAX_ATTEMPTS
    set_job(db, job, status="running", heartbeat_at=ago(3600), attempts=max_attempts)

    asyncio.run(tasks.process_job(job))

    doc = job_doc(db, job)
    assert doc["status"] == "failed"
    assert f"stopped unexpectedly {max_attempts} times" in doc["error"]
    service.review.assert_not_awaited()
    storage.remove.assert_called_once_with(["job.pgn"])


@pytest.mark.parametrize("status", ["completed", "failed", None])
def test_finished_or_expired_job_is_skipped(worker, status):
    job, storage, service, db = worker
    if status is None:
        db.review_jobs.documents = []  # expired: the TTL index removed it
    else:
        set_job(db, job, status=status, attempts=1)

    asyncio.run(tasks.process_job(job))

    if status is not None:
        assert job_doc(db, job) == {
            "_id": str(job.job_id),
            "status": status,
            "attempts": 1,
        }
    service.review.assert_not_awaited()
    storage.remove.assert_not_called()


def test_attempt_that_was_taken_over_does_not_overwrite_its_successor(worker):
    job, storage, service, db = worker

    async def review_while_taken_over(*args, **kwargs):
        # Meanwhile, this attempt's heartbeat looked stale and another attempt claimed it
        db.review_jobs.documents[0]["attempts"] = 2
        return {"summary": {}}

    service.review.side_effect = review_while_taken_over

    asyncio.run(tasks.process_job(job))

    doc = job_doc(db, job)
    assert doc["status"] == "running"
    assert "report" not in doc


def test_heartbeat_is_kept_while_the_review_runs(worker, monkeypatch):
    job, storage, service, db = worker
    monkeypatch.setattr(tasks.settings, "REVIEW_HEARTBEAT_SECONDS", 0.01)
    beats = []

    async def slow_review(*args, **kwargs):
        for _ in range(3):
            await asyncio.sleep(0.03)
            beats.append(db.review_jobs.documents[0]["heartbeat_at"])
        return {"summary": {}}

    service.review.side_effect = slow_review

    asyncio.run(tasks.process_job(job))

    assert beats == sorted(beats) and len(set(beats)) == 3


def test_review_past_the_time_limit_is_stopped(worker, monkeypatch):
    job, storage, service, db = worker
    monkeypatch.setattr(tasks.settings, "REVIEW_JOB_TIMEOUT_SECONDS", 0.01)

    async def endless_review(*args, **kwargs):
        await asyncio.sleep(10)

    service.review.side_effect = endless_review

    with pytest.raises(RuntimeError):
        asyncio.run(tasks.process_job(job))

    doc = job_doc(db, job)
    assert doc["status"] == "failed"
    assert "took longer than" in doc["error"]
    service.close.assert_called_once()


def test_task_retries_later_when_the_job_cannot_start(worker, monkeypatch):
    job, *_ = worker

    class Retry(Exception):
        pass

    retry = MagicMock(return_value=Retry())
    monkeypatch.setattr(tasks.review_opening_task, "retry", retry)
    monkeypatch.setattr(
        tasks, "process_job", AsyncMock(side_effect=tasks.RetryLater("busy"))
    )

    with pytest.raises(Retry):
        tasks.review_opening_task.run(job.model_dump(mode="json"))

    retry.assert_called_once_with(countdown=tasks.settings.REVIEW_STALE_SECONDS)


def test_celery_requeues_tasks_of_lost_workers():
    conf = tasks.celery_app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert (
        conf.broker_transport_options["visibility_timeout"]
        == tasks.settings.REVIEW_REDELIVERY_SECONDS
    )
    assert tasks.review_opening_task.max_retries is None

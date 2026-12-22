"""
Tests for the review worker's cleanup and the local engine's shutdown.

Run from backend/: .venv/bin/python -m pytest app/tests
"""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.review.tasks as tasks
from app.review.analyzers.local import LocalAnalyzer
from app.review.schemas import ReviewJob, UploadSourceConfig


@pytest.fixture
def worker(monkeypatch):
    """process_job with MongoDB, Supabase and the analyzer service mocked out."""
    db = MagicMock()
    db.review_jobs.update_one = AsyncMock()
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
    return job, storage, service, db


def test_engine_is_closed_when_storage_cleanup_fails(worker):
    job, storage, service, db = worker
    storage.remove.side_effect = RuntimeError("storage unavailable")

    asyncio.run(tasks.process_job(job))

    service.close.assert_called_once()
    storage.remove.assert_called_once_with(["job.pgn"])
    assert db.review_jobs.update_one.await_args.args[1]["$set"]["status"] == "completed"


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
    assert db.review_jobs.update_one.await_args.args[1]["$set"]["status"] == "failed"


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
    assert db.review_jobs.update_one.await_args.args[1]["$set"]["status"] == "failed"


@pytest.mark.parametrize("failure", [None, "review", "first_update"])
def test_mongo_client_is_closed(worker, failure):
    job, _, service, db = worker
    client = tasks.AsyncIOMotorClient.return_value
    if failure == "review":
        service.review.side_effect = RuntimeError("analysis crashed")
    if failure == "first_update":
        db.review_jobs.update_one.side_effect = RuntimeError("database unavailable")

    if failure is None:
        asyncio.run(tasks.process_job(job))
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(tasks.process_job(job))

    client.close.assert_called_once()

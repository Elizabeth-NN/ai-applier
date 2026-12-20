"""Opt-in PostgreSQL integration tests for application-batch row locking."""

import os
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401 - register all model tables and foreign keys
from app.db.session import Base
from app.models.application_batch import ApplicationBatch
from app.models.automation_run import AutomationRun
from app.models.automation_task import AutomationTask
from app.workers.automation_worker import _reconcile_run
from app.models.job import Job
from app.api.application_batches import archive_application_batch


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest.fixture
def postgres_schema():
    if not TEST_DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests.")

    url = make_url(TEST_DATABASE_URL)
    if url.get_backend_name() != "postgresql":
        pytest.fail("TEST_DATABASE_URL must use PostgreSQL.")
    if url.database != "ai_applier_test":
        pytest.fail("PostgreSQL integration tests may only use ai_applier_test.")

    admin_engine = create_engine(url)
    schema = f"batch_lock_test_{uuid.uuid4().hex}"

    try:
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        test_engine = create_engine(
            url,
            connect_args={"options": f"-csearch_path={schema}"},
            pool_size=3,
            max_overflow=0,
        )
        Base.metadata.create_all(test_engine)
        yield sessionmaker(
            bind=test_engine,
            autoflush=False,
            expire_on_commit=False,
        )
    finally:
        if "test_engine" in locals():
            test_engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin_engine.dispose()


def test_archive_waits_for_batch_parent_row_lock(postgres_schema):
    session_factory = postgres_schema

    with session_factory() as db:
        job = Job(
            title="PostgreSQL lock test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/postgres-lock-test",
        )
        db.add(job)
        db.flush()

        batch = ApplicationBatch(
            user_id="postgres_lock_test_user",
            name="Lock serialization test",
            status="approved",
            approved_at=datetime.now(timezone.utc),
        )
        db.add(batch)
        db.commit()
        db.refresh(batch)
        batch_id = batch.id

    lock_holder = session_factory()
    lock_holder.execute(
        select(ApplicationBatch)
        .where(ApplicationBatch.id == batch_id)
        .with_for_update()
    ).scalar_one()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def archive_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'batch_lock_test_worker', false)"
                )
            )
            started.set()
            try:
                outcome["batch"] = archive_application_batch(
                    batch_id,
                    "postgres_lock_test_user",
                    db,
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=archive_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Archive worker did not start."

        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_stat_activity
                            WHERE application_name = 'batch_lock_test_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock:
                break
            if finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Archive transaction was not observed waiting on a PostgreSQL lock."
        )
    finally:
        lock_holder.commit()
        lock_holder.close()

    assert finished.wait(timeout=5), "Archive endpoint remained blocked."
    worker.join(timeout=1)

    if "error" in outcome:
        raise outcome["error"]

    assert outcome["batch"].status == "archived"

def test_reconcile_waits_for_cancellation_and_preserves_cancelled_status(
    postgres_schema,
):
    session_factory = postgres_schema

    with session_factory() as db:
        run = AutomationRun(
            user_id="postgres_lock_test_user",
            pipeline_type="job_screening",
            trigger_type="manual",
            status="queued",
        )
        db.add(run)
        db.flush()

        db.add(
            AutomationTask(
                run_id=run.id,
                user_id="postgres_lock_test_user",
                task_type="screen_jobs",
                status="queued",
                idempotency_key="reconcile-cancel-race",
            )
        )
        db.commit()
        run_id = run.id

    lock_holder = session_factory()
    run_to_cancel = lock_holder.execute(
        select(AutomationRun)
        .where(AutomationRun.id == run_id)
        .with_for_update()
    ).scalar_one()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def reconcile_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'reconcile_lock_test_worker', false)"
                )
            )
            started.set()
            try:
                _reconcile_run(db, run_id)
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=reconcile_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Reconciliation worker did not start."

        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_stat_activity
                            WHERE application_name = 'reconcile_lock_test_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock:
                break
            if finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Reconciliation was not observed waiting on the parent-run lock."
        )

        run_to_cancel.status = "cancelled"
        run_to_cancel.finished_at = datetime.now(timezone.utc)
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Reconciliation remained blocked."
    worker.join(timeout=1)

    if "error" in outcome:
        raise outcome["error"]

    with session_factory() as db:
        final_run = db.get(AutomationRun, run_id)
        assert final_run.status == "cancelled"


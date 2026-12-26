"""Opt-in PostgreSQL integration tests for application-batch row locking."""

import os
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401 - register all model tables and foreign keys
from app.db.session import Base
from app.models.application import Application
from app.models.application_execution import ApplicationExecution
from app.models.cover_letter_draft import CoverLetterDraft
from app.models.application_status_history import ApplicationStatusHistory
from app.models.candidate_answer import CandidateAnswer
from app.models.candidate_profile import CandidateProfile
from app.models.application_batch import ApplicationBatch
from app.models.automation_run import AutomationRun
from app.models.automation_task import AutomationTask
from app.workers.automation_worker import _reconcile_run
from app.services.application_preparation import (
    approve_application_execution,
    complete_application_submission,
    create_extension_handoff,
    fail_application_submission,
    redeem_extension_handoff,
    start_application_submission,
    prepare_application_execution,
    review_application_execution,
)
from app.models.job import Job
from app.models.resume import Resume
from app.api.application_batches import archive_application_batch
from app.api.application_executions import delete_application_execution
from app.api.applications import create_application, update_application
from app.schemas.application import ApplicationCreate, ApplicationStatusUpdate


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

def test_concurrent_submission_completion_is_atomic(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_execution_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent completion test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-completion",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="a" * 64,
            job_snapshot={"title": "Concurrent completion test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-concurrent-completion",
            status="submitting",
            submission_attempt_id=str(uuid.uuid4()),
            submission_started_at=datetime.now(timezone.utc),
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id
        application_id = application.id

    start_barrier = threading.Barrier(2)
    outcomes = []

    def complete_in_separate_transaction(reference):
        try:
            with session_factory() as db:
                start_barrier.wait(timeout=5)
                result = complete_application_submission(
                    db,
                    user_id=user_id,
                    execution_id=execution_id,
                    submission_reference=reference,
                )
                outcomes.append(("success", result.status))
        except BaseException as exc:
            outcomes.append(("error", exc))

    workers = [
        threading.Thread(
            target=complete_in_separate_transaction,
            args=(f"reference-{index}",),
            daemon=True,
        )
        for index in range(2)
    ]

    for worker in workers:
        worker.start()

    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers), (
        "A concurrent completion worker did not finish."
    )
    assert len(outcomes) == 2

    successes = [outcome for outcome in outcomes if outcome[0] == "success"]
    errors = [outcome[1] for outcome in outcomes if outcome[0] == "error"]

    assert len(successes) == 1
    assert successes[0][1] == "submitted"
    assert len(errors) == 1
    assert isinstance(errors[0], HTTPException)
    assert errors[0].status_code == 409

    with session_factory() as db:
        final_execution = db.get(ApplicationExecution, execution_id)
        final_application = db.get(Application, application_id)
        history = db.scalars(
            select(ApplicationStatusHistory).where(
                ApplicationStatusHistory.application_id == application_id,
                ApplicationStatusHistory.user_id == user_id,
            )
        ).all()

        assert final_execution.status == "submitted"
        assert final_execution.submitted_at is not None
        assert final_execution.submission_reference in {
            "reference-0",
            "reference-1",
        }
        assert final_application.status == "applied"
        assert final_application.applied_at is not None
        assert len(history) == 1
        assert history[0].from_status == "saved"
        assert history[0].to_status == "applied"




def test_manual_status_update_wins_race_with_submission_completion(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_application_status_race_user"

    with session_factory() as db:
        job = Job(
            title="Manual status race test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/manual-status-race",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="c" * 64,
            job_snapshot={"title": "Manual status race test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-manual-status-race",
            status="submitting",
            submission_attempt_id=str(uuid.uuid4()),
            submission_started_at=datetime.now(timezone.utc),
        )
        db.add(execution)
        db.commit()
        application_id = application.id
        execution_id = execution.id

    lock_holder = session_factory()
    lock_holder.execute(
        select(Application)
        .where(Application.id == application_id)
        .with_for_update()
    ).scalar_one()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def complete_in_separate_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'application_status_completion_race_worker', false)"
                )
            )
            started.set()
            try:
                outcome["execution"] = complete_application_submission(
                    db,
                    user_id=user_id,
                    execution_id=execution_id,
                    submission_reference="manual-status-race-reference",
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=complete_in_separate_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Completion worker did not start."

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
                            WHERE application_name =
                                'application_status_completion_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Completion was not observed waiting for the application row lock."
        )

        update_application(
            application_id,
            ApplicationStatusUpdate(status="interview"),
            user_id,
            lock_holder,
        )
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Completion remained blocked."
    worker.join(timeout=1)

    if "error" in outcome:
        raise outcome["error"]

    with session_factory() as db:
        final_execution = db.get(ApplicationExecution, execution_id)
        final_application = db.get(Application, application_id)
        history = db.scalars(
            select(ApplicationStatusHistory).where(
                ApplicationStatusHistory.application_id == application_id,
                ApplicationStatusHistory.user_id == user_id,
            )
        ).all()

        assert final_execution.status == "submitted"
        assert final_execution.submitted_at is not None
        assert final_application.status == "interview"
        assert final_application.applied_at is None
        assert len(history) == 1
        assert history[0].from_status == "saved"
        assert history[0].to_status == "interview"


def test_concurrent_submission_completion_and_failure_allow_one_outcome(
    postgres_schema,
):
    session_factory = postgres_schema
    user_id = "postgres_execution_outcome_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent outcome test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-outcome",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="b" * 64,
            job_snapshot={"title": "Concurrent outcome test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-concurrent-outcome",
            status="submitting",
            submission_attempt_id=str(uuid.uuid4()),
            submission_started_at=datetime.now(timezone.utc),
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id
        application_id = application.id

    start_barrier = threading.Barrier(2)
    outcomes = []

    def complete_in_separate_transaction():
        try:
            with session_factory() as db:
                start_barrier.wait(timeout=5)
                result = complete_application_submission(
                    db,
                    user_id=user_id,
                    execution_id=execution_id,
                    submission_reference="confirmed-reference",
                )
                outcomes.append(("success", result.status))
        except BaseException as exc:
            outcomes.append(("error", exc))

    def fail_in_separate_transaction():
        try:
            with session_factory() as db:
                start_barrier.wait(timeout=5)
                result = fail_application_submission(
                    db,
                    user_id=user_id,
                    execution_id=execution_id,
                    failure_reason="Employer submission failed.",
                )
                outcomes.append(("success", result.status))
        except BaseException as exc:
            outcomes.append(("error", exc))

    workers = [
        threading.Thread(target=complete_in_separate_transaction, daemon=True),
        threading.Thread(target=fail_in_separate_transaction, daemon=True),
    ]

    for worker in workers:
        worker.start()

    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers), (
        "A concurrent submission outcome worker did not finish."
    )
    assert len(outcomes) == 2

    successes = [outcome[1] for outcome in outcomes if outcome[0] == "success"]
    errors = [outcome[1] for outcome in outcomes if outcome[0] == "error"]

    assert len(successes) == 1
    assert successes[0] in {"submitted", "failed"}
    assert len(errors) == 1
    assert isinstance(errors[0], HTTPException)
    assert errors[0].status_code == 409

    with session_factory() as db:
        final_execution = db.get(ApplicationExecution, execution_id)
        final_application = db.get(Application, application_id)
        history = db.scalars(
            select(ApplicationStatusHistory).where(
                ApplicationStatusHistory.application_id == application_id,
                ApplicationStatusHistory.user_id == user_id,
            )
        ).all()

        assert final_execution.status == successes[0]

        if successes[0] == "submitted":
            assert final_execution.submitted_at is not None
            assert final_execution.submission_reference == "confirmed-reference"
            assert final_application.status == "applied"
            assert final_application.applied_at is not None
            assert len(history) == 1
            assert history[0].from_status == "saved"
            assert history[0].to_status == "applied"
        else:
            assert final_execution.submitted_at is None
            assert final_execution.failure_reason == "Employer submission failed."
            assert final_application.status == "saved"
            assert final_application.applied_at is None
            assert history == []



def test_delete_waits_for_submission_transition_and_preserves_execution(
    postgres_schema,
):
    session_factory = postgres_schema
    user_id = "postgres_execution_delete_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent delete test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-delete",
        )
        db.add(job)
        db.flush()
        application = Application(
            job_id=job.id, user_id=user_id, status="saved"
        )
        db.add(application)
        db.flush()
        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="d" * 64,
            job_snapshot={"title": "Concurrent delete test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-concurrent-delete",
            status="approved",
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

    transition_holder = session_factory()
    transition_holder.execute(
        update(ApplicationExecution)
        .where(ApplicationExecution.id == execution_id)
        .values(status="submitting")
    )

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def delete_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'execution_delete_race_worker', false)"
                )
            )
            started.set()
            try:
                delete_application_execution(execution_id, user_id, db)
                outcome["result"] = "deleted"
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(target=delete_in_second_transaction, daemon=True)
    worker.start()

    try:
        assert started.wait(timeout=2), "Delete worker did not start."
        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE application_name = 'execution_delete_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                    """)
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Execution deletion was not observed waiting for the state transition lock."
        )
    finally:
        transition_holder.commit()
        transition_holder.close()

    assert finished.wait(timeout=5), "Execution deletion remained blocked."
    worker.join(timeout=1)

    assert "error" in outcome, "Deletion unexpectedly succeeded."
    assert isinstance(outcome["error"], HTTPException)
    assert outcome["error"].status_code == 409

    with session_factory() as db:
        final_execution = db.get(ApplicationExecution, execution_id)
        assert final_execution is not None
        assert final_execution.status == "submitting"



def test_handoff_redemption_waits_for_submission_start_and_rejects_token(
    postgres_schema,
):
    session_factory = postgres_schema
    user_id = "postgres_handoff_start_race_user"
    target_url = "https://boards.greenhouse.io/example/jobs/123"

    with session_factory() as db:
        job = Job(
            title="Handoff redemption race test",
            company="Integration Test",
            location="Remote",
            source_url=target_url,
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="e" * 64,
            job_snapshot={"title": "Handoff redemption race test"},
            application_payload={},
            target_url=target_url,
            ats_platform="greenhouse",
            idempotency_key="postgres-handoff-start-race",
            status="approved",
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

        handoff = create_extension_handoff(
            db,
            user_id=user_id,
            execution_id=execution_id,
        )
        token = handoff["token"]

    transition_holder = session_factory()
    transition_holder.execute(
        update(ApplicationExecution)
        .where(ApplicationExecution.id == execution_id)
        .values(status="submitting")
    )

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def redeem_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'handoff_redeem_race_worker', false)"
                )
            )
            started.set()
            try:
                redeem_extension_handoff(
                    db,
                    token=token,
                    active_url=target_url,
                )
                outcome["result"] = "redeemed"
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=redeem_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Handoff redemption worker did not start."

        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_stat_activity
                            WHERE application_name = 'handoff_redeem_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                    """)
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Handoff redemption was not observed waiting for the submission-state lock."
        )
    finally:
        transition_holder.commit()
        transition_holder.close()

    assert finished.wait(timeout=5), "Handoff redemption remained blocked."
    worker.join(timeout=1)

    assert "error" in outcome, "Handoff redemption unexpectedly succeeded."
    assert isinstance(outcome["error"], HTTPException)
    assert outcome["error"].status_code == 401

    with session_factory() as db:
        final_execution = db.get(ApplicationExecution, execution_id)
        assert final_execution is not None
        assert final_execution.status == "submitting"
        assert final_execution.extension_handoff_redeemed_at is None


def test_concurrent_submission_start_allows_one_attempt(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_execution_start_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent start test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-start",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="c" * 64,
            job_snapshot={"title": "Concurrent start test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-concurrent-start",
            status="approved",
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

    start_barrier = threading.Barrier(2)
    outcomes = []

    def start_in_separate_transaction():
        try:
            with session_factory() as db:
                start_barrier.wait(timeout=5)
                result = start_application_submission(
                    db,
                    user_id=user_id,
                    execution_id=execution_id,
                )
                outcomes.append(
                    ("success", result.status, result.submission_attempt_id)
                )
        except BaseException as exc:
            outcomes.append(("error", exc))

    workers = [
        threading.Thread(target=start_in_separate_transaction, daemon=True)
        for _ in range(2)
    ]

    for worker in workers:
        worker.start()

    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers), (
        "A concurrent submission start worker did not finish."
    )
    assert len(outcomes) == 2

    successes = [outcome for outcome in outcomes if outcome[0] == "success"]
    errors = [outcome[1] for outcome in outcomes if outcome[0] == "error"]

    assert len(successes) == 1
    assert successes[0][1] == "submitting"
    assert successes[0][2] is not None
    assert len(errors) == 1
    assert isinstance(errors[0], HTTPException)
    assert errors[0].status_code == 409

    with session_factory() as db:
        final_execution = db.get(ApplicationExecution, execution_id)
        assert final_execution.status == "submitting"
        assert final_execution.submission_attempt_id == successes[0][2]
        assert final_execution.submission_started_at is not None

def test_preparation_waits_for_resume_deletion_and_rejects_pending_resume(
    postgres_schema, tmp_path, monkeypatch
):
    session_factory = postgres_schema
    user_id = "postgres_resume_preparation_race_user"
    resume_bytes = b"PostgreSQL resume preparation lock test."
    resume_file = tmp_path / "resume.pdf"
    resume_file.write_bytes(resume_bytes)

    import app.services.application_preparation as preparation

    monkeypatch.setattr(
        preparation, "_resume_storage_dir", lambda: tmp_path
    )
    monkeypatch.setattr(
        preparation,
        "extract_resume_text",
        lambda content, filename: "Valid extracted resume text.",
    )

    with session_factory() as db:
        job = Job(
            title="Resume preparation race test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/resume-preparation-race",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)

        resume = Resume(
            user_id=user_id,
            original_filename="resume.pdf",
            storage_key="resume.pdf",
            content_type="application/pdf",
            size_bytes=len(resume_bytes),
            deletion_pending=False,
        )
        db.add(resume)
        db.commit()
        application_id = application.id
        resume_id = resume.id

    lock_holder = session_factory()
    resume_to_delete = lock_holder.execute(
        select(Resume)
        .where(Resume.id == resume_id)
        .with_for_update()
    ).scalar_one()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def prepare_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'resume_preparation_lock_worker', false)"
                )
            )
            started.set()
            try:
                outcome["execution"] = prepare_application_execution(
                    db,
                    user_id=user_id,
                    application_id=application_id,
                    resume_id=resume_id,
                    idempotency_key="postgres-resume-preparation-race",
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=prepare_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Preparation worker did not start."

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
                            WHERE application_name =
                                'resume_preparation_lock_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Preparation was not observed waiting for the resume row lock."
        )

        resume_to_delete.deletion_pending = True
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Preparation remained blocked."
    worker.join(timeout=1)

    assert "execution" not in outcome
    assert isinstance(outcome.get("error"), HTTPException)
    assert outcome["error"].status_code == 404

    with session_factory() as db:
        executions = db.scalars(
            select(ApplicationExecution).where(
                ApplicationExecution.user_id == user_id,
                ApplicationExecution.idempotency_key
                == "postgres-resume-preparation-race",
            )
        ).all()
        assert executions == []

def test_preparation_waits_for_cover_letter_edit_and_snapshots_updated_content(
    postgres_schema, tmp_path, monkeypatch
):
    session_factory = postgres_schema
    user_id = "postgres_cover_letter_preparation_race_user"
    resume_bytes = b"PostgreSQL cover letter preparation lock test."
    resume_file = tmp_path / "resume.pdf"
    resume_file.write_bytes(resume_bytes)

    import app.services.application_preparation as preparation

    monkeypatch.setattr(preparation, "_resume_storage_dir", lambda: tmp_path)
    monkeypatch.setattr(
        preparation,
        "extract_resume_text",
        lambda content, filename: "Valid extracted resume text.",
    )

    with session_factory() as db:
        job = Job(
            title="Cover letter preparation race test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/cover-letter-preparation-race",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        resume = Resume(
            user_id=user_id,
            original_filename="resume.pdf",
            storage_key="resume.pdf",
            content_type="application/pdf",
            size_bytes=len(resume_bytes),
            deletion_pending=False,
        )
        draft = CoverLetterDraft(
            application_id=application.id,
            user_id=user_id,
            title="Original draft",
            content="Original cover letter content.",
        )
        db.add_all([resume, draft])
        db.commit()
        application_id = application.id
        resume_id = resume.id
        draft_id = draft.id

    lock_holder = session_factory()
    draft_to_edit = lock_holder.execute(
        select(CoverLetterDraft)
        .where(CoverLetterDraft.id == draft_id)
        .with_for_update()
    ).scalar_one()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def prepare_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'cover_letter_preparation_lock_worker', false)"
                )
            )
            started.set()
            try:
                outcome["execution"] = prepare_application_execution(
                    db,
                    user_id=user_id,
                    application_id=application_id,
                    resume_id=resume_id,
                    cover_letter_draft_id=draft_id,
                    idempotency_key="postgres-cover-letter-preparation-race",
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=prepare_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Preparation worker did not start."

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
                            WHERE application_name =
                                'cover_letter_preparation_lock_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Preparation was not observed waiting for the cover-letter row lock."
        )

        draft_to_edit.content = "Updated cover letter content."
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Preparation remained blocked."
    worker.join(timeout=1)

    if "error" in outcome:
        raise outcome["error"]

    assert outcome["execution"].cover_letter_snapshot == (
        "Updated cover letter content."
    )

    with session_factory() as db:
        saved_execution = db.get(ApplicationExecution, outcome["execution"].id)
        assert saved_execution.cover_letter_snapshot == (
            "Updated cover letter content."
        )

def test_review_waits_for_execution_deletion_and_returns_not_found(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_execution_review_delete_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent review-delete test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-review-delete",
        )
        db.add(job)
        db.flush()
        application = Application(
            job_id=job.id, user_id=user_id, status="saved"
        )
        db.add(application)
        db.flush()
        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="e" * 64,
            job_snapshot={"title": "Concurrent review-delete test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-review-delete-race",
            status="prepared",
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

    delete_holder = session_factory()
    execution_to_delete = delete_holder.scalar(
        select(ApplicationExecution)
        .where(ApplicationExecution.id == execution_id)
        .with_for_update()
    )
    delete_holder.delete(execution_to_delete)
    delete_holder.flush()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def review_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'execution_review_delete_worker', false)"
                )
            )
            started.set()
            try:
                review_application_execution(
                    db, user_id=user_id, execution_id=execution_id
                )
                outcome["result"] = "reviewed"
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=review_in_second_transaction, daemon=True
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Review worker did not start."
        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE application_name = 'execution_review_delete_worker'
                              AND wait_event_type = 'Lock'
                        )
                    """)
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Execution review was not observed waiting for the deletion lock."
        )
    finally:
        delete_holder.commit()
        delete_holder.close()

    assert finished.wait(timeout=5), "Execution review remained blocked."
    worker.join(timeout=1)

    assert "error" in outcome, "Review unexpectedly succeeded."
    assert isinstance(outcome["error"], HTTPException)
    assert outcome["error"].status_code == 404



def test_approval_waits_for_execution_deletion_and_returns_conflict(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_execution_approval_delete_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent approval-delete test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-approval-delete",
        )
        db.add(job)
        db.flush()
        application = Application(
            job_id=job.id, user_id=user_id, status="saved"
        )
        db.add(application)
        db.flush()
        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="f" * 64,
            job_snapshot={"title": "Concurrent approval-delete test"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="postgres-approval-delete-race",
            status="prepared",
            reviewed_at=datetime.now(timezone.utc),
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

    delete_holder = session_factory()
    execution_to_delete = delete_holder.scalar(
        select(ApplicationExecution)
        .where(ApplicationExecution.id == execution_id)
        .with_for_update()
    )
    delete_holder.delete(execution_to_delete)
    delete_holder.flush()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def approve_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'execution_approval_delete_worker', false)"
                )
            )
            started.set()
            try:
                approve_application_execution(
                    db, user_id=user_id, execution_id=execution_id
                )
                outcome["result"] = "approved"
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=approve_in_second_transaction, daemon=True
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Approval worker did not start."
        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE application_name = 'execution_approval_delete_worker'
                              AND wait_event_type = 'Lock'
                        )
                    """)
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Execution approval was not observed waiting for the deletion lock."
        )
    finally:
        delete_holder.commit()
        delete_holder.close()

    assert finished.wait(timeout=5), "Execution approval remained blocked."
    worker.join(timeout=1)

    assert "error" in outcome, "Approval unexpectedly succeeded."
    assert isinstance(outcome["error"], HTTPException)
    assert outcome["error"].status_code == 409

def test_handoff_issuance_waits_for_execution_deletion_and_returns_conflict(
    postgres_schema,
):
    session_factory = postgres_schema
    user_id = "postgres_handoff_issuance_delete_race_user"
    target_url = "https://boards.greenhouse.io/example/jobs/456"

    with session_factory() as db:
        job = Job(
            title="Concurrent handoff issuance-delete test",
            company="Integration Test",
            location="Remote",
            source_url=target_url,
        )
        db.add(job)
        db.flush()
        application = Application(
            job_id=job.id, user_id=user_id, status="saved"
        )
        db.add(application)
        db.flush()
        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="a" * 64,
            job_snapshot={"title": "Concurrent handoff issuance-delete test"},
            application_payload={},
            target_url=target_url,
            ats_platform="greenhouse",
            idempotency_key="postgres-handoff-issuance-delete-race",
            status="approved",
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

    delete_holder = session_factory()
    execution_to_delete = delete_holder.scalar(
        select(ApplicationExecution)
        .where(ApplicationExecution.id == execution_id)
        .with_for_update()
    )
    delete_holder.delete(execution_to_delete)
    delete_holder.flush()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def issue_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'handoff_issuance_delete_worker', false)"
                )
            )
            started.set()
            try:
                create_extension_handoff(
                    db, user_id=user_id, execution_id=execution_id
                )
                outcome["result"] = "issued"
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=issue_in_second_transaction, daemon=True
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Handoff issuance worker did not start."
        blocked_on_lock = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with session_factory() as observer:
                blocked_on_lock = observer.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE application_name = 'handoff_issuance_delete_worker'
                              AND wait_event_type = 'Lock'
                        )
                    """)
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Handoff issuance was not observed waiting for the deletion lock."
        )
    finally:
        delete_holder.commit()
        delete_holder.close()

    assert finished.wait(timeout=5), "Handoff issuance remained blocked."
    worker.join(timeout=1)

    assert "error" in outcome, "Handoff issuance unexpectedly succeeded."
    assert isinstance(outcome["error"], HTTPException)
    assert outcome["error"].status_code == 409

    with session_factory() as db:
        assert db.get(ApplicationExecution, execution_id) is None

def test_concurrent_application_creation_returns_existing_application(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_application_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent application test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-application-test",
        )
        db.add(job)
        db.commit()
        job_id = job.id

    lock_holder = session_factory()
    application = Application(user_id=user_id, job_id=job_id)
    lock_holder.add(application)
    lock_holder.flush()
    lock_holder.add(
        ApplicationStatusHistory(
            application_id=application.id,
            user_id=user_id,
            from_status=None,
            to_status="saved",
        )
    )
    lock_holder.flush()
    application_id = application.id

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def create_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'application_create_race_worker', false)"
                )
            )
            started.set()
            try:
                response = Response()
                created = create_application(
                    ApplicationCreate(job_id=job_id),
                    user_id,
                    response,
                    db,
                )
                outcome["application_id"] = created.id
                outcome["status_code"] = response.status_code
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=create_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Creation worker did not start."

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
                            WHERE application_name = 'application_create_race_worker'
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
            "Concurrent application creation was not observed waiting "
            "on the PostgreSQL unique constraint."
        )
    finally:
        lock_holder.commit()
        lock_holder.close()

    assert finished.wait(timeout=5), "Creation worker remained blocked."
    worker.join(timeout=1)

    if "error" in outcome:
        raise outcome["error"]

    assert outcome["application_id"] == application_id
    assert outcome["status_code"] == 200

    with session_factory() as db:
        applications = db.scalars(
            select(Application).where(
                Application.user_id == user_id,
                Application.job_id == job_id,
            )
        ).all()
        history = db.scalars(
            select(ApplicationStatusHistory).where(
                ApplicationStatusHistory.application_id == application_id,
                ApplicationStatusHistory.user_id == user_id,
            )
        ).all()

    assert len(applications) == 1
    assert len(history) == 1
    assert history[0].from_status is None
    assert history[0].to_status == "saved"

def test_concurrent_submission_start_allows_only_one_attempt(postgres_schema):
    session_factory = postgres_schema
    user_id = "postgres_submission_start_race_user"

    with session_factory() as db:
        job = Job(
            title="Concurrent submission start test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/concurrent-submission-start",
        )
        db.add(job)
        db.flush()

        application = Application(user_id=user_id, job_id=job.id)
        db.add(application)
        db.flush()

        execution = ApplicationExecution(
            user_id=user_id,
            application_id=application.id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="a" * 64,
            job_snapshot={"title": job.title},
            application_payload={},
            target_url="https://boards.greenhouse.io/example/jobs/123",
            ats_platform="greenhouse",
            status="approved",
            idempotency_key="concurrent-submission-start",
            reviewed_at=datetime.now(timezone.utc),
            approved_at=datetime.now(timezone.utc),
        )
        db.add(execution)
        db.commit()
        execution_id = execution.id

    first_attempt_id = str(uuid.uuid4())
    lock_holder = session_factory()
    result = lock_holder.execute(
        update(ApplicationExecution)
        .where(
            ApplicationExecution.id == execution_id,
            ApplicationExecution.user_id == user_id,
            ApplicationExecution.status == "approved",
            ApplicationExecution.submission_attempt_id.is_(None),
        )
        .values(
            status="submitting",
            submission_attempt_id=first_attempt_id,
            submission_started_at=datetime.now(timezone.utc),
        )
    )
    assert result.rowcount == 1

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def start_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'submission_start_race_worker', false)"
                )
            )
            started.set()
            try:
                start_application_submission(
                    db,
                    user_id=user_id,
                    execution_id=execution_id,
                )
                outcome["status_code"] = 200
            except HTTPException as exc:
                outcome["status_code"] = exc.status_code
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=start_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Submission worker did not start."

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
                            WHERE application_name = 'submission_start_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Concurrent submission start was not observed waiting "
            "on the execution row update."
        )
    finally:
        lock_holder.commit()
        lock_holder.close()

    assert finished.wait(timeout=5), "Submission worker remained blocked."
    worker.join(timeout=1)

    if "error" in outcome:
        raise outcome["error"]

    assert outcome["status_code"] == 409

    with session_factory() as db:
        persisted = db.get(ApplicationExecution, execution_id)

    assert persisted is not None
    assert persisted.status == "submitting"
    assert persisted.submission_attempt_id == first_attempt_id
    assert persisted.submission_started_at is not None

def test_concurrent_himalayas_batches_advance_cursor_in_order(
    postgres_schema, monkeypatch
):
    from app.models.himalayas_ingestion_state import HimalayasIngestionState
    from app.services import job_ingestion

    session_factory = postgres_schema
    with session_factory() as db:
        db.add(
            HimalayasIngestionState(
                id=1,
                cursor="cursor-1",
                status="running",
                processed_batches={},
            )
        )
        db.commit()

    first_fetch_started = threading.Event()
    release_first_fetch = threading.Event()
    second_started = threading.Event()
    second_finished = threading.Event()
    calls = []
    calls_lock = threading.Lock()
    outcomes = {}

    def fake_fetch(*, cursor=None, max_pages=5):
        with calls_lock:
            calls.append(cursor)
            call_number = len(calls)

        if call_number == 1:
            first_fetch_started.set()
            if not release_first_fetch.wait(timeout=10):
                raise TimeoutError("First Himalayas fetch was not released.")
            return {
                "jobs": [],
                "next_cursor": "cursor-2",
                "pages_fetched": 2,
                "complete": False,
            }

        return {
            "jobs": [],
            "next_cursor": "cursor-3",
            "pages_fetched": 3,
            "complete": False,
        }

    monkeypatch.setattr(job_ingestion, "fetch_himalayas_batch", fake_fetch)

    def run_first_batch():
        with session_factory() as db:
            try:
                outcomes["first"] = job_ingestion.ingest_himalayas_batch(
                    db, max_pages=5
                )
            except BaseException as exc:
                outcomes["first_error"] = exc

    def run_second_batch():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', 'himalayas_cursor_race_worker', false)"
                )
            )
            second_started.set()
            try:
                outcomes["second"] = job_ingestion.ingest_himalayas_batch(
                    db, max_pages=5
                )
            except BaseException as exc:
                outcomes["second_error"] = exc
            finally:
                second_finished.set()

    first_worker = threading.Thread(target=run_first_batch, daemon=True)
    second_worker = threading.Thread(target=run_second_batch, daemon=True)
    first_worker.start()

    try:
        assert first_fetch_started.wait(timeout=5), (
            "First Himalayas batch did not reach its fetch."
        )
        second_worker.start()
        assert second_started.wait(timeout=2), (
            "Second Himalayas batch worker did not start."
        )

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
                            WHERE application_name = 'himalayas_cursor_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or second_finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Second Himalayas batch was not observed waiting on the state-row lock."
        )
    finally:
        release_first_fetch.set()

    first_worker.join(timeout=10)
    second_worker.join(timeout=10)
    assert not first_worker.is_alive(), "First Himalayas batch remained blocked."
    assert not second_worker.is_alive(), "Second Himalayas batch remained blocked."

    if "first_error" in outcomes:
        raise outcomes["first_error"]
    if "second_error" in outcomes:
        raise outcomes["second_error"]

    with session_factory() as db:
        state = db.get(HimalayasIngestionState, 1)

    assert calls == ["cursor-1", "cursor-2"]
    assert outcomes["first"]["pages_fetched"] == 2
    assert outcomes["second"]["pages_fetched"] == 5
    assert state.cursor == "cursor-3"
    assert state.pages_fetched == 5
    assert state.status == "running"

def test_preparation_waits_for_candidate_answer_edit_and_rejects_unapproved_answer(
    postgres_schema, tmp_path, monkeypatch
):
    session_factory = postgres_schema
    user_id = "postgres_candidate_answer_preparation_race_user"
    resume_bytes = b"PostgreSQL candidate answer preparation lock test."
    (tmp_path / "resume.pdf").write_bytes(resume_bytes)

    import app.services.application_preparation as preparation

    monkeypatch.setattr(preparation, "_resume_storage_dir", lambda: tmp_path)
    monkeypatch.setattr(
        preparation,
        "extract_resume_text",
        lambda content, filename: "Valid extracted resume text.",
    )

    with session_factory() as db:
        job = Job(
            title="Candidate answer preparation race test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/candidate-answer-preparation-race",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        resume = Resume(
            user_id=user_id,
            original_filename="resume.pdf",
            storage_key="resume.pdf",
            content_type="application/pdf",
            size_bytes=len(resume_bytes),
            deletion_pending=False,
        )
        answer = CandidateAnswer(
            user_id=user_id,
            question_key="python_experience",
            question_label="Python experience",
            question_aliases=[],
            answer="I have built Python applications.",
            is_user_authored=True,
            is_approved=True,
        )
        db.add_all([application, resume, answer])
        db.commit()
        application_id = application.id
        resume_id = resume.id
        answer_id = answer.id

    lock_holder = session_factory()
    answer_to_edit = lock_holder.execute(
        select(CandidateAnswer)
        .where(CandidateAnswer.id == answer_id)
        .with_for_update()
    ).scalar_one()
    answer_to_edit.is_approved = False

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def prepare_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'candidate_answer_preparation_lock_worker', false)"
                )
            )
            started.set()
            try:
                outcome["execution"] = prepare_application_execution(
                    db,
                    user_id=user_id,
                    application_id=application_id,
                    resume_id=resume_id,
                    idempotency_key="postgres-candidate-answer-preparation-race",
                    candidate_answer_ids=[answer_id],
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=prepare_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Preparation worker did not start."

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
                            WHERE application_name =
                                'candidate_answer_preparation_lock_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Preparation was not observed waiting for the candidate-answer row lock."
        )
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Preparation remained blocked."
    worker.join(timeout=1)

    assert "execution" not in outcome
    assert isinstance(outcome.get("error"), HTTPException)
    assert outcome["error"].status_code == 422

    with session_factory() as db:
        saved_answer = db.get(CandidateAnswer, answer_id)
        assert saved_answer.is_approved is False
        executions = db.scalars(
            select(ApplicationExecution).where(
                ApplicationExecution.user_id == user_id,
                ApplicationExecution.idempotency_key
                == "postgres-candidate-answer-preparation-race",
            )
        ).all()
        assert executions == []



def test_concurrent_campaign_updates_preserve_both_changes(postgres_schema):
    from datetime import date, timedelta

    from app.api.application_campaigns import update_application_campaign
    from app.models.application_campaign import ApplicationCampaign
    from app.schemas.application_campaign import ApplicationCampaignUpdate

    session_factory = postgres_schema
    user_id = "postgres_campaign_update_user"

    with session_factory() as db:
        campaign = ApplicationCampaign(
            user_id=user_id,
            name="Original campaign",
            target_applications=500,
            starts_on=date.today(),
            deadline_on=date.today() + timedelta(days=56),
        )
        db.add(campaign)
        db.commit()
        campaign_id = campaign.id

    lock_holder = session_factory()
    campaign_to_edit = lock_holder.execute(
        select(ApplicationCampaign)
        .where(ApplicationCampaign.id == campaign_id)
        .with_for_update()
    ).scalar_one()
    campaign_to_edit.name = "Updated campaign name"

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def update_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'campaign_update_race_worker', false)"
                )
            )
            started.set()
            try:
                outcome["campaign"] = update_application_campaign(
                    campaign_id,
                    ApplicationCampaignUpdate(target_applications=250),
                    user_id,
                    db,
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=update_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Campaign update worker did not start."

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
                            WHERE application_name = 'campaign_update_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Campaign PATCH was not observed waiting for the campaign row lock."
        )
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Campaign PATCH remained blocked."
    worker.join(timeout=1)
    assert "error" not in outcome, repr(outcome.get("error"))

    with session_factory() as db:
        saved_campaign = db.get(ApplicationCampaign, campaign_id)
        assert saved_campaign.name == "Updated campaign name"
        assert saved_campaign.target_applications == 250


def test_concurrent_cover_letter_updates_preserve_both_changes(postgres_schema):
    from app.api.cover_letter_drafts import update_cover_letter_draft
    from app.schemas.cover_letter_draft import CoverLetterDraftUpdate

    session_factory = postgres_schema
    user_id = "postgres_cover_letter_update_user"

    with session_factory() as db:
        job = Job(
            title="Cover letter update race test",
            company="Integration Test",
            location="Remote",
            source_url="https://example.com/cover-letter-update-race",
        )
        db.add(job)
        db.flush()

        application = Application(
            job_id=job.id,
            user_id=user_id,
            status="saved",
        )
        db.add(application)
        db.flush()

        draft = CoverLetterDraft(
            application_id=application.id,
            user_id=user_id,
            title="Original title",
            content="Original content.",
        )
        db.add(draft)
        db.commit()
        draft_id = draft.id

    lock_holder = session_factory()
    draft_to_edit = lock_holder.execute(
        select(CoverLetterDraft)
        .where(CoverLetterDraft.id == draft_id)
        .with_for_update()
    ).scalar_one()
    draft_to_edit.content = "Updated content from first transaction."

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def update_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'cover_letter_update_race_worker', false)"
                )
            )
            started.set()
            try:
                outcome["draft"] = update_cover_letter_draft(
                    draft_id,
                    CoverLetterDraftUpdate(title="Updated title"),
                    user_id,
                    db,
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=update_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Cover-letter update worker did not start."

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
                            WHERE application_name = 'cover_letter_update_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Cover-letter PATCH was not observed waiting for the draft row lock."
        )
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Cover-letter PATCH remained blocked."
    worker.join(timeout=1)
    assert "error" not in outcome, repr(outcome.get("error"))

    with session_factory() as db:
        saved_draft = db.get(CoverLetterDraft, draft_id)
        assert saved_draft.title == "Updated title"
        assert saved_draft.content == "Updated content from first transaction."


def test_concurrent_candidate_profile_updates_serialize(postgres_schema):
    from app.api.candidate_profile import upsert_candidate_profile
    from app.schemas.candidate_profile import CandidateProfileUpsert

    session_factory = postgres_schema
    user_id = "postgres_candidate_profile_update_user"

    with session_factory() as db:
        profile = CandidateProfile(
            user_id=user_id,
            full_name="Original name",
            skills=["Python"],
        )
        db.add(profile)
        db.commit()
        profile_id = profile.id

    lock_holder = session_factory()
    profile_to_edit = lock_holder.execute(
        select(CandidateProfile)
        .where(CandidateProfile.id == profile_id)
        .with_for_update()
    ).scalar_one()
    profile_to_edit.full_name = "First transaction name"

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def update_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'candidate_profile_update_worker', false)"
                )
            )
            started.set()
            try:
                outcome["profile"] = upsert_candidate_profile(
                    CandidateProfileUpsert(
                        full_name="Second transaction name",
                        skills=["FastAPI"],
                    ),
                    user_id,
                    db,
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=update_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), "Candidate-profile worker did not start."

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
                            WHERE application_name = 'candidate_profile_update_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Candidate-profile PUT was not observed waiting for the profile row lock."
        )
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), "Candidate-profile PUT remained blocked."
    worker.join(timeout=1)
    assert "error" not in outcome, repr(outcome.get("error"))

    with session_factory() as db:
        saved_profile = db.get(CandidateProfile, profile_id)
        assert saved_profile.full_name == "Second transaction name"
        assert saved_profile.skills == ["FastAPI"]


def test_concurrent_candidate_profile_creation_recovers_unique_conflict(
    postgres_schema,
):
    from app.api.candidate_profile import upsert_candidate_profile
    from app.schemas.candidate_profile import CandidateProfileUpsert

    session_factory = postgres_schema
    user_id = "postgres_candidate_profile_create_race_user"

    lock_holder = session_factory()
    lock_holder.add(
        CandidateProfile(
            user_id=user_id,
            full_name="First transaction name",
            skills=["Python"],
        )
    )
    lock_holder.flush()

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def create_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'candidate_profile_create_race_worker', false)"
                )
            )
            started.set()
            try:
                outcome["profile"] = upsert_candidate_profile(
                    CandidateProfileUpsert(
                        full_name="Second transaction name",
                        skills=["FastAPI"],
                    ),
                    user_id,
                    db,
                )
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=create_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), (
            "Candidate-profile creation worker did not start."
        )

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
                            WHERE application_name =
                                'candidate_profile_create_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()
            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Candidate-profile creation was not observed waiting "
            "on the concurrent unique insert."
        )
        lock_holder.commit()
    finally:
        if lock_holder.in_transaction():
            lock_holder.rollback()
        lock_holder.close()

    assert finished.wait(timeout=5), (
        "Candidate-profile creation remained blocked."
    )
    worker.join(timeout=1)
    assert "error" not in outcome, repr(outcome.get("error"))

    with session_factory() as db:
        profiles = db.scalars(
            select(CandidateProfile).where(
                CandidateProfile.user_id == user_id,
            )
        ).all()

        assert len(profiles) == 1
        assert profiles[0].full_name == "Second transaction name"
        assert profiles[0].skills == ["FastAPI"]


def test_resume_deletion_waits_for_active_file_read_lock(
    postgres_schema,
    monkeypatch,
):
    from app.api import resumes as resumes_api

    session_factory = postgres_schema
    user_id = "postgres_resume_read_delete_race_user"
    storage_deleted = threading.Event()

    with session_factory() as db:
        resume = Resume(
            user_id=user_id,
            original_filename="resume.pdf",
            storage_key="postgres-resume-read-delete-race.pdf",
            content_type="application/pdf",
            size_bytes=100,
        )
        db.add(resume)
        db.commit()
        resume_id = resume.id

    def record_storage_deletion(*args, **kwargs):
        storage_deleted.set()

    monkeypatch.setattr(
        resumes_api.resume_storage,
        "delete_resume",
        record_storage_deletion,
    )

    from app.api.resumes import get_owned_resume

    reader = session_factory()
    get_owned_resume(
        resume_id,
        user_id,
        reader,
        for_update=True,
    )

    started = threading.Event()
    finished = threading.Event()
    outcome = {}

    def delete_in_second_transaction():
        with session_factory() as db:
            db.execute(
                text(
                    "SELECT set_config("
                    "'application_name', "
                    "'resume_read_delete_race_worker', false)"
                )
            )
            started.set()
            try:
                resumes_api.delete_resume(resume_id, user_id, db)
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                finished.set()

    worker = threading.Thread(
        target=delete_in_second_transaction,
        daemon=True,
    )
    worker.start()

    try:
        assert started.wait(timeout=2), (
            "Resume deletion worker did not start."
        )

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
                            WHERE application_name =
                                'resume_read_delete_race_worker'
                              AND wait_event_type = 'Lock'
                        )
                        """
                    )
                ).scalar_one()

            if blocked_on_lock or finished.is_set():
                break
            time.sleep(0.05)

        assert blocked_on_lock, (
            "Resume deletion was not observed waiting for the active read lock."
        )
        assert not storage_deleted.is_set(), (
            "Resume storage was deleted before the active read released its lock."
        )
        reader.commit()
    finally:
        if reader.in_transaction():
            reader.rollback()
        reader.close()

    assert finished.wait(timeout=5), "Resume deletion remained blocked."
    worker.join(timeout=1)
    assert "error" not in outcome, repr(outcome.get("error"))
    assert storage_deleted.is_set(), "Resume storage cleanup did not run."

    with session_factory() as db:
        assert db.get(Resume, resume_id) is None

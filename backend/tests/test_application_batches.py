from collections.abc import Generator
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.auth import require_user
from app.db.dependencies import get_db
from app.db.session import Base
from app.main import app
from app.models.application import Application
from app.models.application_batch import ApplicationBatch, ApplicationBatchItem
from app.models.application_execution import ApplicationExecution
from app.models.job import Job
from app.models.resume import Resume
import app.services.application_preparation as preparation


@pytest.fixture
def test_context(tmp_path, monkeypatch) -> Generator[dict, None, None]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    testing_session_local = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
    )

    Base.metadata.create_all(bind=engine)

    storage = tmp_path / "private_uploads"
    storage.mkdir()
    resume_bytes = b"test resume contents"
    (storage / "resume-test.pdf").write_bytes(resume_bytes)

    monkeypatch.setattr(
        preparation,
        "_resume_storage_dir",
        lambda: storage,
    )
    monkeypatch.setattr(
        preparation,
        "extract_resume_text",
        lambda path, filename: "A sufficiently long extracted resume text.",
    )

    with testing_session_local() as db:
        resume = Resume(
            user_id="user_test_1",
            original_filename="resume-test.pdf",
            storage_key="resume-test.pdf",
            content_type="application/pdf",
            size_bytes=len(resume_bytes),
        )
        db.add(resume)
        db.commit()
        db.refresh(resume)
        resume_id = resume.id

    current_user = {"id": "user_test_1"}

    def override_get_db():
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[require_user] = lambda: current_user["id"]

    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "db_factory": testing_session_local,
                "current_user": current_user,
                "resume_id": resume_id,
            }
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def create_job(db_factory: sessionmaker[Session]) -> int:
    with db_factory() as db:
        job = Job(
            title="Junior Python Developer",
            company="Example Company",
            location="Remote",
            source_url="https://example.com/jobs/junior-python-developer",
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job.id


def save_job(client: TestClient, job_id: int) -> None:
    response = client.post(
        "/api/applications",
        json={"job_id": job_id},
    )
    assert response.status_code in (200, 201)


def create_saved_job(test_context: dict) -> int:
    job_id = create_job(test_context["db_factory"])
    save_job(test_context["client"], job_id)
    return job_id


def create_batch(
    client: TestClient,
    job_ids: list[int],
    campaign_id: int | None = None,
):
    return client.post(
        "/api/application-batches",
        json={
            "name": "Review batch",
            "job_ids": job_ids,
            "campaign_id": campaign_id,
        },
    )


def test_create_batch_contains_saved_jobs_unselected_by_default(test_context):
    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)

    response = create_batch(client, [first_job, second_job])

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Review batch"
    assert body["status"] == "draft"
    assert {item["job_id"] for item in body["items"]} == {
        first_job,
        second_job,
    }
    assert all(item["selected"] is False for item in body["items"])
    assert all(item["approved_at"] is None for item in body["items"])

    nested_job = body["items"][0]["job"]
    assert set(nested_job) == {
        "id",
        "title",
        "company",
        "location",
        "application_url",
        "remote_type",
        "eligible_countries",
        "eligibility_status",
        "eligibility_evidence_url",
        "listing_status",
        "created_at",
    }
    assert nested_job["title"] == "Junior Python Developer"


def test_batch_rejects_duplicate_job_ids(test_context):
    job_id = create_saved_job(test_context)

    response = create_batch(test_context["client"], [job_id, job_id])

    assert response.status_code == 422


def test_batch_rejects_jobs_not_saved_by_current_user(test_context):
    client = test_context["client"]
    saved_job_id = create_saved_job(test_context)
    unsaved_job_id = create_job(test_context["db_factory"])

    response = create_batch(client, [saved_job_id, unsaved_job_id])

    assert response.status_code == 422
    assert response.json()["detail"]["job_ids"] == [unsaved_job_id]


def test_batch_rejects_blank_name(test_context):
    job_id = create_saved_job(test_context)

    response = test_context["client"].post(
        "/api/application-batches",
        json={"name": "   ", "job_ids": [job_id]},
    )

    assert response.status_code == 422


def test_cannot_approve_batch_without_selected_jobs(test_context):
    job_id = create_saved_job(test_context)
    created = create_batch(test_context["client"], [job_id])
    batch_id = created.json()["id"]

    response = test_context["client"].post(
        f"/api/application-batches/{batch_id}/approve"
    )

    assert response.status_code == 422
    assert "Select at least one job" in response.json()["detail"]


def test_select_and_deselect_batch_item(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    created = create_batch(client, [job_id])
    batch = created.json()
    item_id = batch["items"][0]["id"]

    selected = client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": True},
    )
    assert selected.status_code == 200
    assert selected.json()["items"][0]["selected"] is True

    deselected = client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": False},
    )
    assert deselected.status_code == 200
    assert deselected.json()["items"][0]["selected"] is False


def test_approval_records_selection_without_submitting_applications(
    test_context,
):
    client = test_context["client"]
    db_factory = test_context["db_factory"]

    selected_job_id = create_saved_job(test_context)
    unselected_job_id = create_saved_job(test_context)
    created = create_batch(
        client,
        [selected_job_id, unselected_job_id],
    )
    batch = created.json()

    selected_item = next(
        item for item in batch["items"]
        if item["job_id"] == selected_job_id
    )
    select_response = client.patch(
        f"/api/application-batches/{batch['id']}/items/"
        f"{selected_item['id']}",
        json={"selected": True},
    )
    assert select_response.status_code == 200

    approved = client.post(
        f"/api/application-batches/{batch['id']}/approve"
    )

    assert approved.status_code == 200
    result = approved.json()
    assert result["status"] == "approved"
    assert result["approved_at"] is not None

    items_by_job = {item["job_id"]: item for item in result["items"]}
    assert items_by_job[selected_job_id]["approved_at"] is not None
    assert items_by_job[unselected_job_id]["approved_at"] is None

    with db_factory() as db:
        applications = db.scalars(
            select(Application).where(
                Application.job_id.in_(
                    [selected_job_id, unselected_job_id]
                ),
                Application.user_id == "user_test_1",
            )
        ).all()

        assert len(applications) == 2
        assert all(application.status == "saved" for application in applications)
        assert all(application.applied_at is None for application in applications)


def test_approved_batch_cannot_be_modified_or_approved_again(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    created = create_batch(client, [job_id])
    batch = created.json()
    item_id = batch["items"][0]["id"]

    selected = client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": True},
    )
    assert selected.status_code == 200

    approved = client.post(
        f"/api/application-batches/{batch['id']}/approve"
    )
    assert approved.status_code == 200

    update_after_approval = client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": False},
    )
    approve_again = client.post(
        f"/api/application-batches/{batch['id']}/approve"
    )

    assert update_after_approval.status_code == 409
    assert approve_again.status_code == 409


def test_user_cannot_read_or_modify_another_users_batch(test_context):
    client = test_context["client"]
    current_user = test_context["current_user"]
    job_id = create_saved_job(test_context)
    created = create_batch(client, [job_id])
    batch = created.json()
    item_id = batch["items"][0]["id"]

    current_user["id"] = "user_test_2"

    assert client.get(
        f"/api/application-batches/{batch['id']}"
    ).status_code == 404

    assert client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": True},
    ).status_code == 404

    assert client.delete(
        f"/api/application-batches/{batch['id']}/items/{item_id}"
    ).status_code == 404

    assert client.post(
        f"/api/application-batches/{batch['id']}/approve"
    ).status_code == 404


def test_batch_list_only_returns_current_users_batches(test_context):
    client = test_context["client"]
    current_user = test_context["current_user"]

    first_job = create_saved_job(test_context)
    first_batch = create_batch(client, [first_job])
    assert first_batch.status_code == 201

    current_user["id"] = "user_test_2"
    second_job = create_saved_job(test_context)
    second_batch = create_batch(client, [second_job])
    assert second_batch.status_code == 201

    response = client.get("/api/application-batches")

    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["id"] == second_batch.json()["id"]


def test_batch_item_must_belong_to_requested_batch(test_context):
    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)

    first_batch = create_batch(client, [first_job]).json()
    second_batch = create_batch(client, [second_job]).json()
    first_item_id = first_batch["items"][0]["id"]

    response = client.patch(
        f"/api/application-batches/{second_batch['id']}/items/"
        f"{first_item_id}",
        json={"selected": True},
    )

    assert response.status_code == 404

def test_batch_can_be_attached_to_users_campaign(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)

    campaign_response = client.post(
        "/api/application-campaigns",
        json={"name": "Backend developer search"},
    )
    assert campaign_response.status_code == 201
    campaign_id = campaign_response.json()["id"]

    response = create_batch(
        client,
        [job_id],
        campaign_id=campaign_id,
    )

    assert response.status_code == 201
    assert response.json()["campaign_id"] == campaign_id


def test_batch_without_campaign_has_null_campaign_id(test_context):
    job_id = create_saved_job(test_context)

    response = create_batch(test_context["client"], [job_id])

    assert response.status_code == 201
    assert response.json()["campaign_id"] is None


def test_batch_rejects_another_users_campaign(test_context):
    client = test_context["client"]
    current_user = test_context["current_user"]

    campaign_response = client.post(
        "/api/application-campaigns",
        json={"name": "Private campaign"},
    )
    assert campaign_response.status_code == 201
    campaign_id = campaign_response.json()["id"]

    current_user["id"] = "user_test_2"
    job_id = create_saved_job(test_context)

    response = create_batch(
        client,
        [job_id],
        campaign_id=campaign_id,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Application campaign not found"


def test_draft_batch_can_be_renamed(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    response = client.patch(
        f"/api/application-batches/{batch['id']}",
        json={"name": "Monday application session"},
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Monday application session"


def test_batch_rejects_empty_rename_request(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    response = client.patch(
        f"/api/application-batches/{batch['id']}",
        json={},
    )

    assert response.status_code == 422


def test_approved_batch_cannot_be_renamed(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    item_id = batch["items"][0]["id"]
    assert client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": True},
    ).status_code == 200

    assert client.post(
        f"/api/application-batches/{batch['id']}/approve"
    ).status_code == 200

    response = client.patch(
        f"/api/application-batches/{batch['id']}",
        json={"name": "Renamed"},
    )

    assert response.status_code == 409


def test_user_cannot_rename_another_users_batch(test_context):
    client = test_context["client"]
    current_user = test_context["current_user"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    current_user["id"] = "user_test_2"

    response = client.patch(
        f"/api/application-batches/{batch['id']}",
        json={"name": "Unauthorized rename"},
    )

    assert response.status_code == 404


def test_draft_batch_can_add_saved_jobs(test_context):
    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)
    batch = create_batch(client, [first_job]).json()

    response = client.post(
        f"/api/application-batches/{batch['id']}/items",
        json={"job_ids": [second_job]},
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert {item["job_id"] for item in items} == {first_job, second_job}
    assert all(item["selected"] is False for item in items)


def test_batch_cannot_add_a_job_that_is_already_in_the_session(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    response = client.post(
        f"/api/application-batches/{batch['id']}/items",
        json={"job_ids": [job_id]},
    )

    assert response.status_code == 409


def test_batch_cannot_add_jobs_not_saved_by_current_user(test_context):
    client = test_context["client"]
    job_id = create_job(test_context["db_factory"])
    batch = create_batch(client, [create_saved_job(test_context)]).json()

    response = client.post(
        f"/api/application-batches/{batch['id']}/items",
        json={"job_ids": [job_id]},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["job_ids"] == [job_id]


def test_approved_batch_cannot_add_jobs(test_context):
    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)
    batch = create_batch(client, [first_job]).json()

    item_id = batch["items"][0]["id"]
    client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": True},
    )
    client.post(f"/api/application-batches/{batch['id']}/approve")

    response = client.post(
        f"/api/application-batches/{batch['id']}/items",
        json={"job_ids": [second_job]},
    )

    assert response.status_code == 409


def test_draft_batch_can_remove_item_without_execution_history(test_context):
    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)
    batch = create_batch(client, [first_job, second_job]).json()
    item_to_remove = next(
        item for item in batch["items"]
        if item["job_id"] == first_job
    )

    response = client.delete(
        f"/api/application-batches/{batch['id']}/items/"
        f"{item_to_remove['id']}"
    )

    assert response.status_code == 200
    assert [item["job_id"] for item in response.json()["items"]] == [
        second_job
    ]


def test_batch_item_with_execution_history_cannot_be_removed(test_context):
    client = test_context["client"]
    db_factory = test_context["db_factory"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()
    item_id = batch["items"][0]["id"]

    with db_factory() as db:
        application = db.scalar(
            select(Application).where(
                Application.user_id == "user_test_1",
                Application.job_id == job_id,
            )
        )
        assert application is not None

        execution = ApplicationExecution(
            user_id="user_test_1",
            application_id=application.id,
            batch_item_id=item_id,
            resume_filename_snapshot="resume.pdf",
            resume_sha256="a" * 64,
            cover_letter_snapshot=None,
            job_snapshot={"title": "Junior Python Developer"},
            application_payload={},
            target_url="https://example.com/apply",
            idempotency_key="test-batch-item-history",
        )
        db.add(execution)
        db.commit()

    response = client.delete(
        f"/api/application-batches/{batch['id']}/items/{item_id}"
    )

    assert response.status_code == 409
    assert "execution history" in response.json()["detail"]

    with db_factory() as db:
        item = db.get(ApplicationBatchItem, item_id)
        execution = db.scalar(
            select(ApplicationExecution).where(
                ApplicationExecution.batch_item_id == item_id
            )
        )
        assert item is not None
        assert execution is not None


def test_draft_batch_can_be_archived_only_after_approval(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    response = client.post(
        f"/api/application-batches/{batch['id']}/archive"
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Only approved sessions can be archived"
    )


def test_approved_batch_can_be_archived_without_losing_items(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()
    item_id = batch["items"][0]["id"]

    selected = client.patch(
        f"/api/application-batches/{batch['id']}/items/{item_id}",
        json={"selected": True},
    )
    assert selected.status_code == 200

    approved = client.post(
        f"/api/application-batches/{batch['id']}/approve"
    )
    assert approved.status_code == 200

    archived = client.post(
        f"/api/application-batches/{batch['id']}/archive"
    )

    assert archived.status_code == 200
    result = archived.json()
    assert result["status"] == "archived"
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == item_id
    assert result["items"][0]["approved_at"] is not None


def test_user_cannot_archive_another_users_batch(test_context):
    client = test_context["client"]
    current_user = test_context["current_user"]
    job_id = create_saved_job(test_context)
    batch = create_batch(client, [job_id]).json()

    current_user["id"] = "user_test_2"

    response = client.post(
        f"/api/application-batches/{batch['id']}/archive"
    )

    assert response.status_code == 404


def approve_selected_items(client, batch):
    for item in batch["items"]:
        response = client.patch(
            f"/api/application-batches/{batch['id']}/items/{item['id']}",
            json={"selected": True},
        )
        assert response.status_code == 200

    response = client.post(
        f"/api/application-batches/{batch['id']}/approve"
    )
    assert response.status_code == 200
    return response.json()


def test_prepare_batch_creates_reviewable_executions(test_context):
    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)

    created = create_batch(client, [first_job, second_job])
    assert created.status_code == 201

    approved = approve_selected_items(client, created.json())

    response = client.post(
        f"/api/application-batches/{approved['id']}/prepare",
        json={"resume_id": test_context["resume_id"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["batch_id"] == approved["id"]
    assert body["prepared_count"] == 2
    assert body["already_prepared_count"] == 0
    assert body["failed_count"] == 0
    assert len(body["items"]) == 2
    assert all(item["status"] == "prepared" for item in body["items"])

    with test_context["db_factory"]() as db:
        executions = db.scalars(
            select(ApplicationExecution).order_by(ApplicationExecution.id)
        ).all()

        assert len(executions) == 2
        assert all(execution.status == "prepared" for execution in executions)
        assert all(execution.approved_at is None for execution in executions)
        assert all(execution.submitted_at is None for execution in executions)
        assert {
            execution.batch_item_id for execution in executions
        } == {
            item["id"] for item in approved["items"]
        }



def test_prepare_batch_continues_after_an_item_fails(test_context, monkeypatch):
    from fastapi import HTTPException
    import app.api.application_batches as batches_api

    client = test_context["client"]
    first_job = create_saved_job(test_context)
    second_job = create_saved_job(test_context)

    created = create_batch(client, [first_job, second_job])
    assert created.status_code == 201
    approved = approve_selected_items(client, created.json())

    original_prepare = batches_api.prepare_application_execution
    calls = 0

    def fail_first_item(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HTTPException(
                status_code=422,
                detail="Simulated preparation failure",
            )
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(
        batches_api,
        "prepare_application_execution",
        fail_first_item,
    )

    response = client.post(
        f"/api/application-batches/{approved['id']}/prepare",
        json={"resume_id": test_context["resume_id"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["prepared_count"] == 1
    assert body["already_prepared_count"] == 0
    assert body["failed_count"] == 1
    assert [item["status"] for item in body["items"]] == [
        "failed",
        "prepared",
    ]
    assert body["items"][0]["reason"] == "Simulated preparation failure"

    with test_context["db_factory"]() as db:
        executions = db.scalars(select(ApplicationExecution)).all()
        assert len(executions) == 1
        assert executions[0].batch_item_id == approved["items"][1]["id"]

def test_prepare_batch_rejects_unapproved_batch(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)
    created = create_batch(client, [job_id])

    response = client.post(
        f"/api/application-batches/{created.json()['id']}/prepare",
        json={"resume_id": test_context["resume_id"]},
    )

    assert response.status_code == 409


def test_prepare_batch_skips_items_with_existing_execution(test_context):
    client = test_context["client"]
    job_id = create_saved_job(test_context)

    created = create_batch(client, [job_id])
    approved = approve_selected_items(client, created.json())
    endpoint = f"/api/application-batches/{approved['id']}/prepare"
    payload = {"resume_id": test_context["resume_id"]}

    first = client.post(endpoint, json=payload)
    assert first.status_code == 200
    assert first.json()["prepared_count"] == 1

    second = client.post(endpoint, json=payload)

    assert second.status_code == 200
    body = second.json()
    assert body["prepared_count"] == 0
    assert body["already_prepared_count"] == 1
    assert body["failed_count"] == 0
    assert body["items"][0]["status"] == "already_prepared"
    assert body["items"][0]["reason"] == (
        "An execution already exists; no duplicate snapshot was created."
    )
    assert body["items"][0]["execution_status"] == "prepared"

    with test_context["db_factory"]() as db:
        executions = db.scalars(select(ApplicationExecution)).all()
        assert len(executions) == 1


def test_batch_list_uses_id_as_tiebreaker_for_equal_timestamps(test_context):
    client = test_context["client"]
    first_job_id = create_saved_job(test_context)
    second_job_id = create_saved_job(test_context)
    first = create_batch(client, [first_job_id])
    second = create_batch(client, [second_job_id])
    assert first.status_code == 201
    assert second.status_code == 201

    first_id, second_id = first.json()["id"], second.json()["id"]
    shared_timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with test_context["db_factory"]() as db:
        db.execute(update(ApplicationBatch).where(ApplicationBatch.id.in_([first_id, second_id])).values(created_at=shared_timestamp))
        db.commit()

    full_page = client.get("/api/application-batches?skip=0&limit=2")
    second_page = client.get("/api/application-batches?skip=1&limit=1")
    assert [item["id"] for item in full_page.json()] == sorted([first_id, second_id], reverse=True)
    assert [item["id"] for item in second_page.json()] == [min(first_id, second_id)]


def test_application_batches_list_rejects_invalid_pagination(test_context):
    client = test_context["client"]

    invalid_limit = client.get("/api/application-batches", params={"limit": 101})
    negative_skip = client.get("/api/application-batches", params={"skip": -1})

    assert invalid_limit.status_code == 422
    assert negative_skip.status_code == 422


def test_batch_routes_require_authentication(test_context):
    def reject_user():
        raise HTTPException(status_code=401, detail="Not authenticated")

    app.dependency_overrides[require_user] = reject_user
    client = test_context["client"]

    responses = [
        client.get("/api/application-batches"),
        client.post(
            "/api/application-batches",
            json={"name": "Unauthenticated batch", "job_ids": [1]},
        ),
        client.get("/api/application-batches/1"),
        client.patch(
            "/api/application-batches/1",
            json={"name": "Updated batch"},
        ),
        client.post(
            "/api/application-batches/1/items",
            json={"job_ids": [1]},
        ),
        client.patch(
            "/api/application-batches/1/items/1",
            json={"selected": True},
        ),
        client.delete("/api/application-batches/1/items/1"),
        client.post("/api/application-batches/1/approve"),
        client.post(
            "/api/application-batches/1/prepare",
            json={"resume_id": 1},
        ),
        client.post("/api/application-batches/1/archive"),
    ]

    assert [response.status_code for response in responses] == [401] * 10

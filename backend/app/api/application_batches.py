"""API endpoints for managing application sessions (batches)."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.core.auth import CurrentUser
from app.db.dependencies import get_db
from app.models.application import Application
from app.models.application_batch import ApplicationBatch, ApplicationBatchItem
from app.models.application_campaign import ApplicationCampaign
from app.models.application_execution import ApplicationExecution
from app.schemas.application_batch import (
    ApplicationBatchAddItems,
    ApplicationBatchPrepare,
    ApplicationBatchPrepareRead,
    ApplicationBatchCreate,
    ApplicationBatchItemSelection,
    ApplicationBatchRead,
    ApplicationBatchUpdate,
)

from app.services.application_preparation import prepare_application_execution


router = APIRouter(
    prefix="/api/application-batches",
    tags=["Application Batches"],
)


def _get_owned_batch(
    db: Session,
    batch_id: int,
    user_id: str,
    *,
    for_update: bool = False,
) -> ApplicationBatch:
    statement = (
        select(ApplicationBatch)
        .options(
            selectinload(ApplicationBatch.items).selectinload(
                ApplicationBatchItem.job
            )
        )
        .where(
            ApplicationBatch.id == batch_id,
            ApplicationBatch.user_id == user_id,
        )
    )
    if for_update:
        statement = statement.with_for_update()

    batch = db.scalar(statement)

    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application batch not found",
        )

    return batch


def _ensure_draft(batch: ApplicationBatch) -> None:
    if batch.status != "draft":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only draft batches can be modified",
        )


@router.post(
    "",
    response_model=ApplicationBatchRead,
    status_code=status.HTTP_201_CREATED,
)
def create_application_batch(
    payload: ApplicationBatchCreate,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    if len(payload.job_ids) != len(set(payload.job_ids)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Duplicate job IDs are not allowed",
        )

    if payload.campaign_id is not None:
        campaign = db.scalar(
            select(ApplicationCampaign.id).where(
                ApplicationCampaign.id == payload.campaign_id,
                ApplicationCampaign.user_id == user_id,
            )
        )
        if campaign is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Application campaign not found",
            )

    statement = (
        select(Application.job_id)
        .where(
            Application.user_id == user_id,
            Application.job_id.in_(payload.job_ids),
        )
    )
    saved_job_ids = set(db.scalars(statement).all())

    missing_job_ids = sorted(set(payload.job_ids) - saved_job_ids)
    if missing_job_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Every job must already be saved by you",
                "job_ids": missing_job_ids,
            },
        )

    batch = ApplicationBatch(
        user_id=user_id,
        campaign_id=payload.campaign_id,
        name=payload.name.strip(),
    )

    if not batch.name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Batch name cannot be blank",
        )

    batch.items = [
        ApplicationBatchItem(job_id=job_id, selected=False)
        for job_id in payload.job_ids
    ]

    db.add(batch)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not create the application batch",
        )

    return _get_owned_batch(db, batch.id, user_id)


@router.get("", response_model=list[ApplicationBatchRead])
def list_application_batches(
    user_id: CurrentUser,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    statement = (
        select(ApplicationBatch)
        .options(
            selectinload(ApplicationBatch.items).selectinload(
                ApplicationBatchItem.job
            )
        )
        .where(ApplicationBatch.user_id == user_id)
        .order_by(ApplicationBatch.created_at.desc(), ApplicationBatch.id.desc())
        .offset(skip)
        .limit(limit)
    )

    return db.scalars(statement).all()


@router.get("/{batch_id}", response_model=ApplicationBatchRead)
def get_application_batch(
    batch_id: int,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    return _get_owned_batch(db, batch_id, user_id)


@router.patch(
    "/{batch_id}",
    response_model=ApplicationBatchRead,
)
def update_application_batch(
    batch_id: int,
    payload: ApplicationBatchUpdate,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    batch = _get_owned_batch(db, batch_id, user_id, for_update=True)
    _ensure_draft(batch)

    if not payload.model_fields_set:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide a session name to update",
        )

    if payload.name is not None:
        batch.name = payload.name

    db.commit()
    return _get_owned_batch(db, batch_id, user_id)


@router.post(
    "/{batch_id}/items",
    response_model=ApplicationBatchRead,
    status_code=status.HTTP_200_OK,
)
def add_application_batch_items(
    batch_id: int,
    payload: ApplicationBatchAddItems,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    batch = _get_owned_batch(db, batch_id, user_id, for_update=True)
    _ensure_draft(batch)

    existing_job_ids = {item.job_id for item in batch.items}
    duplicate_job_ids = sorted(existing_job_ids.intersection(payload.job_ids))

    if duplicate_job_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Some jobs are already in this session",
                "job_ids": duplicate_job_ids,
            },
        )

    saved_job_ids = set(
        db.scalars(
            select(Application.job_id).where(
                Application.user_id == user_id,
                Application.job_id.in_(payload.job_ids),
            )
        ).all()
    )

    missing_job_ids = sorted(set(payload.job_ids) - saved_job_ids)
    if missing_job_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Every job must already be saved by you",
                "job_ids": missing_job_ids,
            },
        )

    batch.items.extend(
        ApplicationBatchItem(job_id=job_id, selected=False)
        for job_id in payload.job_ids
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not add the jobs to this session",
        )

    return _get_owned_batch(db, batch_id, user_id)


@router.patch(
    "/{batch_id}/items/{item_id}",
    response_model=ApplicationBatchRead,
)
def update_application_batch_item(
    batch_id: int,
    item_id: int,
    payload: ApplicationBatchItemSelection,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    batch = _get_owned_batch(db, batch_id, user_id, for_update=True)
    _ensure_draft(batch)

    item = next(
        (item for item in batch.items if item.id == item_id),
        None,
    )
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Batch item not found",
        )

    item.selected = payload.selected
    db.commit()

    return _get_owned_batch(db, batch_id, user_id)


@router.delete(
    "/{batch_id}/items/{item_id}",
    response_model=ApplicationBatchRead,
)
def remove_application_batch_item(
    batch_id: int,
    item_id: int,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    batch = _get_owned_batch(db, batch_id, user_id, for_update=True)
    _ensure_draft(batch)

    item = next(
        (item for item in batch.items if item.id == item_id),
        None,
    )
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Batch item not found",
        )

    execution_id = db.scalar(
        select(ApplicationExecution.id).where(
            ApplicationExecution.batch_item_id == item.id
        ).limit(1)
    )

    if execution_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This job has execution history and cannot be removed "
                "from the session"
            ),
        )

    batch.items.remove(item)
    db.commit()

    return _get_owned_batch(db, batch_id, user_id)


@router.post(
    "/{batch_id}/approve",
    response_model=ApplicationBatchRead,
)
def approve_application_batch(
    batch_id: int,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    batch = _get_owned_batch(db, batch_id, user_id, for_update=True)
    _ensure_draft(batch)

    selected_items = [item for item in batch.items if item.selected]
    if not selected_items:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Select at least one job before approving the batch",
        )

    approved_at = datetime.now(timezone.utc)
    batch.status = "approved"
    batch.approved_at = approved_at

    for item in selected_items:
        item.approved_at = approved_at

    db.commit()

    return _get_owned_batch(db, batch_id, user_id)


@router.post(
    "/{batch_id}/prepare",
    response_model=ApplicationBatchPrepareRead,
)
def prepare_application_batch(
    batch_id: int,
    payload: ApplicationBatchPrepare,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    """Prepare selected, approved batch items for individual human review."""
    batch = _get_owned_batch(db, batch_id, user_id)

    if batch.status != "approved" or batch.approved_at is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only approved batches can be prepared",
        )

    selected_items = [
        item
        for item in batch.items
        if item.selected and item.approved_at is not None
    ]

    if not selected_items:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This batch has no selected, approved items to prepare",
        )

    selected_item_ids = {item.id for item in selected_items}
    unknown_item_ids = (
        set(payload.cover_letter_draft_ids) - selected_item_ids
    )
    if unknown_item_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Cover letter selections must belong to selected batch items"
            ),
        )

    results = []

    for item in selected_items:
        application = db.scalar(
            select(Application).where(
                Application.user_id == user_id,
                Application.job_id == item.job_id,
            )
        )

        if application is None:
            results.append({
                "batch_item_id": item.id,
                "job_id": item.job_id,
                "status": "failed",
                "reason": "No saved application exists for this job.",
            })
            continue

        existing_execution = db.scalar(
            select(ApplicationExecution)
            .where(
                ApplicationExecution.user_id == user_id,
                ApplicationExecution.batch_item_id == item.id,
            )
            .order_by(ApplicationExecution.created_at.desc())
            .limit(1)
        )

        if existing_execution is not None:
            results.append({
                "batch_item_id": item.id,
                "job_id": item.job_id,
                "status": "already_prepared",
                "execution_id": existing_execution.id,
                "execution_status": existing_execution.status,
                "reason": "An execution already exists; no duplicate snapshot was created.",
            })
            continue

        try:
            execution = prepare_application_execution(
                db,
                user_id=user_id,
                application_id=application.id,
                resume_id=payload.resume_id,
                cover_letter_draft_id=payload.cover_letter_draft_ids.get(
                    item.id
                ),
                batch_item_id=item.id,
                campaign_id=batch.campaign_id,
                candidate_answer_ids=payload.candidate_answer_ids,
                idempotency_key=f"batch-{batch.id}-item-{item.id}",
            )
        except HTTPException as exc:
            db.rollback()
            results.append({
                "batch_item_id": item.id,
                "job_id": item.job_id,
                "status": "failed",
                "reason": str(exc.detail),
            })
            continue

        results.append({
            "batch_item_id": item.id,
            "job_id": item.job_id,
            "status": "prepared",
            "execution_id": execution.id,
            "execution_status": execution.status,
        })

    prepared_count = sum(
        result["status"] == "prepared" for result in results
    )
    already_prepared_count = sum(
        result["status"] == "already_prepared" for result in results
    )
    failed_count = sum(
        result["status"] == "failed" for result in results
    )

    return {
        "batch_id": batch.id,
        "prepared_count": prepared_count,
        "already_prepared_count": already_prepared_count,
        "failed_count": failed_count,
        "items": results,
    }


@router.post(
    "/{batch_id}/archive",
    response_model=ApplicationBatchRead,
)
def archive_application_batch(
    batch_id: int,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    batch = _get_owned_batch(db, batch_id, user_id, for_update=True)

    if batch.status != "approved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only approved sessions can be archived",
        )

    batch.status = "archived"
    db.commit()

    return _get_owned_batch(db, batch_id, user_id)

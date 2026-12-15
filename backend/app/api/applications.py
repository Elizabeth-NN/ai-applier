from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth import CurrentUser
from app.db.dependencies import get_db
from app.models.application import Application
from app.models.application_status_history import ApplicationStatusHistory
from app.models.job import Job
from app.schemas.application import (
    ApplicationCreate,
    ApplicationRead,
    ApplicationStatusHistoryRead,
    ApplicationStatusUpdate,
)


router = APIRouter(
    prefix="/api/applications",
    tags=["Applications"],
)


@router.post(
    "",
    response_model=ApplicationRead,
    status_code=status.HTTP_201_CREATED,
)
def create_application(
    payload: ApplicationCreate,
    user_id: CurrentUser,
    response: Response,
    db: Session = Depends(get_db),
):
    job = db.get(Job, payload.job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    statement = select(Application).where(
        Application.user_id == user_id,
        Application.job_id == payload.job_id,
    )
    existing = db.scalar(statement)

    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return existing

    application = Application(
        user_id=user_id,
        job_id=payload.job_id,
        notes=payload.notes,
    )
    db.add(application)

    try:
        db.flush()
        db.add(
            ApplicationStatusHistory(
                application_id=application.id,
                user_id=user_id,
                from_status=None,
                to_status=application.status,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(statement)

        if existing is None:
            raise

        response.status_code = status.HTTP_200_OK
        return existing

    db.refresh(application)
    return application


@router.get("", response_model=list[ApplicationRead])
def list_applications(
    user_id: CurrentUser,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    statement = (
        select(Application)
        .where(Application.user_id == user_id)
        .order_by(Application.created_at.desc(), Application.id.desc())
        .offset(skip)
        .limit(limit)
    )

    return db.scalars(statement).all()


@router.get(
    "/{application_id}/history",
    response_model=list[ApplicationStatusHistoryRead],
)
def list_application_status_history(
    application_id: int,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    application = db.scalar(
        select(Application).where(
            Application.id == application_id,
            Application.user_id == user_id,
        )
    )

    if application is None:
        raise HTTPException(status_code=404, detail="Application not found")

    statement = (
        select(ApplicationStatusHistory)
        .where(
            ApplicationStatusHistory.application_id == application_id,
            ApplicationStatusHistory.user_id == user_id,
        )
        .order_by(
            ApplicationStatusHistory.created_at.asc(),
            ApplicationStatusHistory.id.asc(),
        )
    )
    return db.scalars(statement).all()


@router.patch("/{application_id}", response_model=ApplicationRead)
def update_application(
    application_id: int,
    payload: ApplicationStatusUpdate,
    user_id: CurrentUser,
    db: Session = Depends(get_db),
):
    statement = (
        select(Application)
        .where(
            Application.id == application_id,
            Application.user_id == user_id,
        )
        .with_for_update()
    )
    application = db.scalar(statement)

    if application is None:
        raise HTTPException(
            status_code=404,
            detail="Application not found",
        )

    if "notes" in payload.model_fields_set:
        application.notes = payload.notes

    if payload.status is not None and payload.status != application.status:
        previous_status = application.status
        application.status = payload.status

        db.add(
            ApplicationStatusHistory(
                application_id=application.id,
                user_id=user_id,
                from_status=previous_status,
                to_status=payload.status,
            )
        )

        if payload.status == "applied" and application.applied_at is None:
            application.applied_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(application)

    return application

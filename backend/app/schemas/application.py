from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


ApplicationStatus = Literal[
    "saved",
    "applied",
    "interview",
    "rejected",
    "offer",
]


class ApplicationCreate(BaseModel):
    job_id: int = Field(gt=0)
    notes: str | None = Field(default=None, max_length=10_000)


class ApplicationStatusUpdate(BaseModel):
    status: ApplicationStatus | None = None
    notes: str | None = Field(default=None, max_length=10_000)

    @model_validator(mode="after")
    def require_an_update(self):
        if "status" not in self.model_fields_set and "notes" not in self.model_fields_set:
            raise ValueError("Provide a status or notes update.")
        return self


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    status: str
    notes: str | None
    applied_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ApplicationStatusHistoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    application_id: int
    from_status: str | None
    to_status: str
    created_at: datetime

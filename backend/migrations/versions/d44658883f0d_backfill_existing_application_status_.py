"""backfill existing application status history

Revision ID: d44658883f0d
Revises: c8f41d2a9b70
Create Date: 2026-12-23 01:25:38.003356
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d44658883f0d"
down_revision: Union[str, Sequence[str], None] = "c8f41d2a9b70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            INSERT INTO application_status_history (
                application_id,
                user_id,
                from_status,
                to_status,
                created_at
            )
            SELECT
                applications.id,
                applications.user_id,
                NULL,
                applications.status,
                applications.created_at
            FROM applications
            WHERE applications.user_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM application_status_history AS history
                  WHERE history.application_id = applications.id
              )
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DELETE FROM application_status_history AS history
            USING applications
            WHERE history.application_id = applications.id
              AND history.user_id = applications.user_id
              AND history.from_status IS NULL
              AND history.to_status = applications.status
              AND history.created_at = applications.created_at
            """
        )
    )

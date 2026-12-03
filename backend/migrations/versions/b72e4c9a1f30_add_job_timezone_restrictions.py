"""add job timezone restrictions metadata

Revision ID: b72e4c9a1f30
Revises: 006fedc12510
Create Date: 2026-12-03

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b72e4c9a1f30"
down_revision: Union[str, Sequence[str], None] = "006fedc12510"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable source-provided timezone restriction metadata."""
    op.add_column(
        "jobs",
        sa.Column("timezone_restrictions", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    """Remove timezone restriction metadata."""
    op.drop_column("jobs", "timezone_restrictions")

"""add screening results ranking index

Revision ID: 006fedc12510
Revises: a91d6c4e2b70
Create Date: 2026-11-30 11:31:44.159584

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '006fedc12510'
down_revision: Union[str, Sequence[str], None] = 'a91d6c4e2b70'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        "ix_asr_run_rank",
        "automation_screening_results",
        [
            "run_id",
            "user_id",
            sa.text("ranking_score DESC"),
            sa.text("match_score DESC"),
            sa.text("job_created_at DESC"),
            sa.text("job_id DESC"),
        ],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_asr_run_rank",
        table_name="automation_screening_results",
    )

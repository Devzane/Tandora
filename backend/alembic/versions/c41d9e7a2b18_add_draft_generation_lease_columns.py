"""add_draft_generation_lease_columns

Revision ID: c41d9e7a2b18
Revises: b83e1f2c9a04
Create Date: 2026-11-28 12:38:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c41d9e7a2b18"
down_revision: Union[str, None] = "b83e1f2c9a04"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add lease tracking columns and partial inflight lease index to draft_generation_requests."""
    op.add_column("draft_generation_requests", sa.Column("started_at", sa.DateTime(), nullable=True))
    op.add_column("draft_generation_requests", sa.Column("lease_expires_at", sa.DateTime(), nullable=True))
    op.add_column("draft_generation_requests", sa.Column("lease_token", sa.String(length=36), nullable=True))
    op.create_index(
        "ix_draft_gen_req_inflight_lease",
        "draft_generation_requests",
        ["lease_expires_at"],
        unique=False,
        sqlite_where=sa.text("status = 'in_progress'"),
    )


def downgrade() -> None:
    """Remove lease tracking index and columns from draft_generation_requests."""
    op.drop_index("ix_draft_gen_req_inflight_lease", table_name="draft_generation_requests")
    op.drop_column("draft_generation_requests", "lease_token")
    op.drop_column("draft_generation_requests", "lease_expires_at")
    op.drop_column("draft_generation_requests", "started_at")

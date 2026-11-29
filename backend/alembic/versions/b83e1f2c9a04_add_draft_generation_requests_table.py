"""add_draft_generation_requests_table

Revision ID: b83e1f2c9a04
Revises: 7f420d53dd47
Create Date: 2026-11-28 11:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b83e1f2c9a04'
down_revision: Union[str, None] = '7f420d53dd47'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create draft_generation_requests table and idempotency/in-flight unique indexes."""
    op.create_table(
        "draft_generation_requests",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("outreach_thread_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("draft_type", sa.String(length=50), nullable=False),
        sa.Column("followup_number", sa.Integer(), nullable=True),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("draft_id", sa.Integer(), nullable=True),
        sa.Column("error_type", sa.String(length=100), nullable=True),
        sa.Column("error_detail", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id"], ["drafts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["outreach_thread_id"], ["outreach_threads.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("draft_generation_requests", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_draft_generation_requests_outreach_thread_id"),
            ["outreach_thread_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_draft_generation_requests_status"),
            ["status"],
            unique=False,
        )
    op.create_index(
        "uq_draft_gen_req_thread_key",
        "draft_generation_requests",
        ["outreach_thread_id", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_draft_gen_inflight_initial",
        "draft_generation_requests",
        ["outreach_thread_id", "draft_type"],
        unique=True,
        sqlite_where=sa.text("draft_type = 'initial' AND status = 'in_progress'"),
    )
    op.create_index(
        "uq_draft_gen_inflight_followup",
        "draft_generation_requests",
        ["outreach_thread_id", "draft_type", "followup_number"],
        unique=True,
        sqlite_where=sa.text("draft_type = 'followup' AND status = 'in_progress'"),
    )


def downgrade() -> None:
    """Drop draft_generation_requests indexes and table."""
    op.drop_index("uq_draft_gen_inflight_followup", table_name="draft_generation_requests")
    op.drop_index("uq_draft_gen_inflight_initial", table_name="draft_generation_requests")
    op.drop_index("uq_draft_gen_req_thread_key", table_name="draft_generation_requests")
    with op.batch_alter_table("draft_generation_requests", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_draft_generation_requests_status"))
        batch_op.drop_index(batch_op.f("ix_draft_generation_requests_outreach_thread_id"))
    op.drop_table("draft_generation_requests")

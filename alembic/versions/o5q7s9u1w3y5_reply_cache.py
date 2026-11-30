"""Saved replies: a reply reused for a byte-identical model input the same day (shared/ai/reply_cache.py).

Revision ID: o5q7s9u1w3y5
Revises: n4p6r8t0v2x4
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "o5q7s9u1w3y5"
down_revision: str = "n4p6r8t0v2x4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reply_cache",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("business_id", UUID(as_uuid=True), sa.ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reply", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0"),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_reply_cache_business_id", "reply_cache", ["business_id"])


def downgrade() -> None:
    op.drop_index("ix_reply_cache_business_id", table_name="reply_cache")
    op.drop_table("reply_cache")

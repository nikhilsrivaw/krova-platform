"""WhatsApp feedback in progress: one row per person asked (shared/care/surveys.py).

Revision ID: p6r8t0v2x4z6
Revises: o5q7s9u1w3y5
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "p6r8t0v2x4z6"
down_revision: str = "o5q7s9u1w3y5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "survey_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("business_id", UUID(as_uuid=True), sa.ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("call_script_id", UUID(as_uuid=True), sa.ForeignKey("call_scripts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("customer_id", UUID(as_uuid=True), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("campaign_id", UUID(as_uuid=True), sa.ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "response_id", UUID(as_uuid=True), sa.ForeignKey("call_script_responses.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("step", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(20), nullable=False, server_default="asked"),
        sa.Column("name", sa.String(120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_survey_sessions_customer", "survey_sessions", ["customer_id", "status"])
    op.create_index("idx_survey_sessions_script", "survey_sessions", ["call_script_id"])


def downgrade() -> None:
    op.drop_index("idx_survey_sessions_script", table_name="survey_sessions")
    op.drop_index("idx_survey_sessions_customer", table_name="survey_sessions")
    op.drop_table("survey_sessions")

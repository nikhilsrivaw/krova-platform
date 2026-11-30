"""Knowledge vectors: the meaning of each knowledge item as numbers, worked out once (shared/ai/embeddings.py).

Keyed by a hash of model + text only - no business id and no text is stored.

Revision ID: n4p6r8t0v2x4
Revises: m3o5q7s9u1w3
"""

import sqlalchemy as sa
from alembic import op

revision: str = "n4p6r8t0v2x4"
down_revision: str = "m3o5q7s9u1w3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_vectors",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("vector", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("knowledge_vectors")

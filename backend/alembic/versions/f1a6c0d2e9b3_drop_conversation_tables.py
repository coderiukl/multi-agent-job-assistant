"""drop the tables of the old /conversation chat

Revision ID: f1a6c0d2e9b3
Revises: c3e1f7a9b2d4
Create Date: 2026-12-15

The assistant (/api/v1/assistant) keeps its runs as JSON files grouped by
thread, so nothing reads these tables any more. The LangGraph checkpoint
tables were created at runtime by the old conversation graph's
AsyncPostgresSaver, not by a migration: they are dropped only if they exist,
and a downgrade does not recreate them. A downgrade recreates the two
conversation tables empty; their rows are not restored.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f1a6c0d2e9b3"
down_revision: str | Sequence[str] | None = "c3e1f7a9b2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# conversation_turns references conversation_ownerships, so it goes first.
DROPPED_TABLES = (
    "conversation_turns",
    "conversation_ownerships",
    "checkpoint_writes",
    "checkpoint_blobs",
    "checkpoints",
    "checkpoint_migrations",
)


def upgrade() -> None:
    for table in DROPPED_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")


def downgrade() -> None:
    op.create_table(
        "conversation_ownerships",
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_conversation_ownerships_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("thread_id", name=op.f("pk_conversation_ownerships")),
    )
    op.create_index(
        "ix_conversation_ownerships_user_id_created_at",
        "conversation_ownerships",
        ["user_id", "created_at"],
    )
    op.create_table(
        "conversation_turns",
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("operation", sa.String(length=20), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'processing'"),
            nullable=False,
        ),
        sa.Column("response_data", sa.JSON(), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('processing', 'completed', 'failed')",
            name=op.f("ck_conversation_turns_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"],
            ["conversation_ownerships.thread_id"],
            name=op.f("fk_conversation_turns_thread_id_conversation_ownerships"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_conversation_turns_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("turn_id", name=op.f("pk_conversation_turns")),
    )
    op.create_index(
        "ix_conversation_turns_thread_created",
        "conversation_turns",
        ["thread_id", "created_at"],
    )
    op.create_index(
        "uq_conversation_turns_active_thread",
        "conversation_turns",
        ["thread_id"],
        unique=True,
        postgresql_where=sa.text("status = 'processing'"),
    )

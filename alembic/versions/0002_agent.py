"""agent

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-18 14:11:13.895542

"""

from collections.abc import Sequence

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE SCHEMA rg_graph")
    op.create_table(
        "agent_preferences",
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("style", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("owner"),
    )
    op.create_table(
        "policy_vectors",
        sa.Column("chunk_id", sa.BigInteger(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("embedding", Vector(512), nullable=False),
        sa.ForeignKeyConstraint(["chunk_id"], ["policy_chunks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("chunk_id", "model"),
    )
    op.create_table(
        "agent_threads",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("phase", sa.String(), server_default="chat", nullable=False),
        sa.Column("graph_id", sa.String(), nullable=True),
        sa.Column("ticket_id", sa.String(), nullable=True),
        sa.Column(
            "context",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["after_sales_tickets.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ticket_id"),
    )
    op.create_index(op.f("ix_agent_threads_owner"), "agent_threads", ["owner"], unique=False)
    op.create_table(
        "agent_turns",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("thread_id", sa.String(), nullable=False),
        sa.Column("message_id", sa.String(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"],
            ["agent_threads.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("thread_id", "message_id", name="agent_once"),
    )
    op.create_index(op.f("ix_agent_turns_status"), "agent_turns", ["status"], unique=False)
    op.create_table(
        "agent_events",
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("thread_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent_turns.id"],
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"],
            ["agent_threads.id"],
        ),
        sa.PrimaryKeyConstraint("seq"),
    )
    op.create_index(op.f("ix_agent_events_thread_id"), "agent_events", ["thread_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP SCHEMA rg_graph CASCADE")
    op.drop_index(op.f("ix_agent_events_thread_id"), table_name="agent_events")
    op.drop_table("agent_events")
    op.drop_index(op.f("ix_agent_turns_status"), table_name="agent_turns")
    op.drop_table("agent_turns")
    op.drop_index(op.f("ix_agent_threads_owner"), table_name="agent_threads")
    op.drop_table("agent_threads")
    op.drop_table("policy_vectors")
    op.drop_table("agent_preferences")

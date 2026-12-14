"""phase1

Revision ID: 0001
Revises:
Create Date: 2026-12-14 15:03:16.676527

"""

from collections.abc import Sequence

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "orders",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("paid_amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("refunded_amount_cents", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "status IN ('PAID','SHIPPED','DELIVERED','CANCELLED')", name="order_status"
        ),
        sa.CheckConstraint("paid_amount_cents >= 0", name="paid_nonnegative"),
        sa.CheckConstraint(
            "refunded_amount_cents BETWEEN 0 AND paid_amount_cents", name="refund_within_paid"
        ),
        sa.CheckConstraint("version >= 0", name="version_nonnegative"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_orders_user_id"), "orders", ["user_id"], unique=False)
    op.create_table(
        "policy_chunks",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("policy_code", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column(
            "tokens_tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple', title || ' ' || content)", persisted=True),
            nullable=False,
        ),
        sa.Column("embedding", Vector(384), nullable=True),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to > effective_from", name="policy_window"
        ),
        sa.CheckConstraint("version > 0", name="policy_positive_version"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("policy_code", "version", name="policy_revision"),
    )
    op.create_index(
        "ix_policy_tokens", "policy_chunks", ["tokens_tsv"], unique=False, postgresql_using="gin"
    )
    op.create_table(
        "after_sales_tickets",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(), server_default="PENDING", nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("request_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("pending_resume", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(
            "NOT pending_resume OR status = 'APPROVED'", name="resume_only_approved"
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','REFUNDED')", name="ticket_status"
        ),
        sa.CheckConstraint("amount_cents > 0", name="ticket_positive"),
        sa.CheckConstraint("request_version > 0", name="positive_request_version"),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "order_id", name="ticket_order_pair"),
        sa.UniqueConstraint("idempotency_key"),
    )
    op.create_index(
        op.f("ix_after_sales_tickets_order_id"), "after_sales_tickets", ["order_id"], unique=False
    )
    op.create_index(
        "ix_pending_resume",
        "after_sales_tickets",
        ["id"],
        unique=False,
        postgresql_where=sa.text("pending_resume"),
    )
    op.create_table(
        "shipments",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column("carrier", sa.String(), nullable=False),
        sa.Column("tracking_no", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("shipped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING','IN_TRANSIT','DELIVERED','EXCEPTION','CANCELLED')",
            name="shipment_status",
        ),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tracking_no"),
    )
    op.create_index(op.f("ix_shipments_order_id"), "shipments", ["order_id"], unique=False)
    op.create_table(
        "approval_tasks",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("ticket_id", sa.String(), nullable=False),
        sa.Column("thread_id", sa.String(), nullable=False),
        sa.Column("request_version", sa.Integer(), nullable=False),
        sa.Column("risk_reason", sa.String(), nullable=False),
        sa.Column("evidence_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(), server_default="PENDING", nullable=False),
        sa.Column("decision_by", sa.String(), nullable=True),
        sa.Column("decision_role", sa.String(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(status = 'PENDING' AND decision_by IS NULL AND decision_role IS NULL AND decided_at IS NULL) OR (status <> 'PENDING' AND decision_by IS NOT NULL AND decision_role IS NOT NULL AND decided_at IS NOT NULL)",
            name="decision_fields",
        ),
        sa.CheckConstraint("status IN ('PENDING','APPROVED','REJECTED')", name="approval_status"),
        sa.CheckConstraint("request_version > 0", name="approval_positive_version"),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["after_sales_tickets.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ticket_id", "request_version", name="approval_per_revision"),
    )
    op.create_index(
        op.f("ix_approval_tasks_thread_id"), "approval_tasks", ["thread_id"], unique=False
    )
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("ticket_id", sa.String(), nullable=False),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["after_sales_tickets.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_audit_logs_ticket_id"), "audit_logs", ["ticket_id"], unique=False)
    op.create_table(
        "refund_ledger",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("ticket_id", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("request_fingerprint", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount_cents > 0", name="refund_positive"),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id", "order_id"],
            ["after_sales_tickets.id", "after_sales_tickets.order_id"],
            name="ledger_matches_ticket_order",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
        sa.UniqueConstraint("ticket_id"),
    )
    op.create_index(op.f("ix_refund_ledger_order_id"), "refund_ledger", ["order_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_refund_ledger_order_id"), table_name="refund_ledger")
    op.drop_table("refund_ledger")
    op.drop_index(op.f("ix_audit_logs_ticket_id"), table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_index(op.f("ix_approval_tasks_thread_id"), table_name="approval_tasks")
    op.drop_table("approval_tasks")
    op.drop_index(op.f("ix_shipments_order_id"), table_name="shipments")
    op.drop_table("shipments")
    op.drop_index(
        "ix_pending_resume",
        table_name="after_sales_tickets",
        postgresql_where=sa.text("pending_resume"),
    )
    op.drop_index(op.f("ix_after_sales_tickets_order_id"), table_name="after_sales_tickets")
    op.drop_table("after_sales_tickets")
    op.drop_index("ix_policy_tokens", table_name="policy_chunks", postgresql_using="gin")
    op.drop_table("policy_chunks")
    op.drop_index(op.f("ix_orders_user_id"), table_name="orders")
    op.drop_table("orders")

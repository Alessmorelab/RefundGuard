"""模拟售后数据。全部金额为整数分，全部时间为带时区的时间戳。"""

from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), dict[str, object]: JSONB}


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("paid_amount_cents >= 0", name="paid_nonnegative"),
        CheckConstraint(
            "refunded_amount_cents BETWEEN 0 AND paid_amount_cents", name="refund_within_paid"
        ),
        CheckConstraint("version >= 0", name="version_nonnegative"),
        CheckConstraint(
            "status IN ('PAID','SHIPPED','DELIVERED','CANCELLED')", name="order_status"
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(index=True)
    paid_amount_cents: Mapped[int] = mapped_column(BigInteger)
    refunded_amount_cents: Mapped[int] = mapped_column(BigInteger, server_default="0")
    delivered_at: Mapped[datetime | None]
    category: Mapped[str]
    status: Mapped[str]
    version: Mapped[int] = mapped_column(server_default="0")


class Shipment(Base):
    __tablename__ = "shipments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','IN_TRANSIT','DELIVERED','EXCEPTION','CANCELLED')",
            name="shipment_status",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    carrier: Mapped[str]
    tracking_no: Mapped[str | None] = mapped_column(unique=True)
    status: Mapped[str]
    shipped_at: Mapped[datetime | None]
    delivered_at: Mapped[datetime | None]


class Ticket(Base):
    __tablename__ = "after_sales_tickets"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ticket_positive"),
        CheckConstraint("request_version > 0", name="positive_request_version"),
        CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','REFUNDED')", name="ticket_status"
        ),
        CheckConstraint("NOT pending_resume OR status = 'APPROVED'", name="resume_only_approved"),
        UniqueConstraint("id", "order_id", name="ticket_order_pair"),
        Index("ix_pending_resume", "id", postgresql_where=text("pending_resume")),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(server_default="PENDING")
    idempotency_key: Mapped[str] = mapped_column(unique=True)
    request_version: Mapped[int] = mapped_column(server_default="1")
    pending_resume: Mapped[bool] = mapped_column(server_default=text("false"))


class ApprovalTask(Base):
    __tablename__ = "approval_tasks"
    __table_args__ = (
        UniqueConstraint("ticket_id", "request_version", name="approval_per_revision"),
        CheckConstraint("request_version > 0", name="approval_positive_version"),
        CheckConstraint("status IN ('PENDING','APPROVED','REJECTED')", name="approval_status"),
        CheckConstraint(
            "(status = 'PENDING' AND decision_by IS NULL AND decision_role IS NULL AND decided_at IS NULL)"
            " OR (status <> 'PENDING' AND decision_by IS NOT NULL AND decision_role IS NOT NULL AND decided_at IS NOT NULL)",
            name="decision_fields",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("after_sales_tickets.id"))
    thread_id: Mapped[str] = mapped_column(index=True)
    request_version: Mapped[int]
    risk_reason: Mapped[str]
    evidence_snapshot: Mapped[dict[str, object]]
    status: Mapped[str] = mapped_column(server_default="PENDING")
    decision_by: Mapped[str | None]
    decision_role: Mapped[str | None]
    decided_at: Mapped[datetime | None]


class RefundLedger(Base):
    __tablename__ = "refund_ledger"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="refund_positive"),
        ForeignKeyConstraint(
            ["ticket_id", "order_id"],
            ["after_sales_tickets.id", "after_sales_tickets.order_id"],
            name="ledger_matches_ticket_order",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ticket_id: Mapped[str] = mapped_column(unique=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    idempotency_key: Mapped[str] = mapped_column(unique=True)
    request_fingerprint: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PolicyChunk(Base):
    __tablename__ = "policy_chunks"
    __table_args__ = (
        UniqueConstraint("policy_code", "version", name="policy_revision"),
        CheckConstraint("version > 0", name="policy_positive_version"),
        CheckConstraint(
            "effective_to IS NULL OR effective_to > effective_from", name="policy_window"
        ),
        Index("ix_policy_tokens", "tokens_tsv", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    policy_code: Mapped[str]
    version: Mapped[int]
    category: Mapped[str]
    effective_from: Mapped[datetime]
    effective_to: Mapped[datetime | None]
    is_active: Mapped[bool]
    title: Mapped[str]
    content: Mapped[str]
    tokens_tsv: Mapped[object] = mapped_column(
        TSVECTOR, Computed("to_tsvector('simple', title || ' ' || content)", persisted=True)
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(384))


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("after_sales_tickets.id"), index=True)
    event: Mapped[str]
    actor: Mapped[str]
    details: Mapped[dict[str, object]] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from module44_backend.database import Base


class Refund(Base):
    __tablename__ = "vgf_refunds"
    __table_args__ = {"schema": "public"}

    refund_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )

    amount = Column(Numeric, nullable=False)
    status = Column(String, nullable=False, server_default="PENDING")
    reason = Column(String, nullable=True)

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    completed_at = Column(DateTime(timezone=True), nullable=True)

    complaint_id = Column(BigInteger, nullable=True)
    initiated_by_owner_id = Column(UUID(as_uuid=False), nullable=True)

    destination_method = Column(String, nullable=True)
    execution_reference = Column(String, nullable=True)
    failure_reason = Column(Text, nullable=True)

    idempotency_key = Column(UUID(as_uuid=True), nullable=True)

    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    payment_id = Column(
        BigInteger,
        ForeignKey("public.vgf_payments.payment_id"),
        nullable=True,
    )

    restaurant_id = Column(UUID(as_uuid=False), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    status_updated_at = Column(DateTime(timezone=True), nullable=True)

    order_id = Column(UUID(as_uuid=True), nullable=True)

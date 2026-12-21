
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from razorpay.errors import BadRequestError
from sqlalchemy import select
from sqlalchemy.orm import Session

from module44_backend.models.payment import Payment
from module44_backend.models.refund import Refund
from module44_backend.integrations.razorpay_client import get_razorpay_client


def _now():
    return datetime.now(timezone.utc)


def _to_paise(amount):
    """Convert rupees to integer paise."""
    return int(
        (Decimal(str(amount)) * 100).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )


def _serialize_refund(refund: Refund):
    return {
        "refund_id": refund.refund_id,
        "payment_id": refund.payment_id,
        "order_id": str(refund.order_id) if refund.order_id else None,
        "amount": float(refund.amount),
        "status": refund.status,
        "reason": refund.reason,
        "execution_reference": refund.execution_reference,
        "failure_reason": refund.failure_reason,
        "created_at": (
            refund.created_at.isoformat()
            if refund.created_at else None
        ),
        "completed_at": (
            refund.completed_at.isoformat()
            if refund.completed_at else None
        ),
    }


def create_refund(
    db: Session,
    payment_id: int,
    amount,
    reason: str,
    idempotency_key: UUID,
):
    # --------------------------------------------------
    # 1. Validate refund amount
    # --------------------------------------------------

    try:
        refund_amount = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Invalid refund amount.")

    if not refund_amount.is_finite():
        raise ValueError("Refund amount must be a valid number.")

    if refund_amount < Decimal("1.00"):
        raise ValueError("Refund amount must be at least ₹1.00.")

    if refund_amount != refund_amount.quantize(Decimal("0.01")):
        raise ValueError(
            "Refund amount can have at most two decimal places."
        )

    if not reason or not reason.strip():
        raise ValueError("Refund reason is required.")

    reason = reason.strip()

    if len(reason) > 250:
        raise ValueError("Refund reason cannot exceed 250 characters.")

    # --------------------------------------------------
    # 2. Lock payment row
    # --------------------------------------------------

    payment = db.scalar(
        select(Payment)
        .where(
            Payment.payment_id == payment_id,
            Payment.is_active.is_(True),
            Payment.is_deleted.is_(False),
        )
        .with_for_update()
    )

    if not payment:
        raise ValueError("Payment not found.")

    if (payment.gateway_name or "").strip().upper() != "RAZORPAY":
        raise ValueError(
            "Refunds are supported only for Razorpay payments."
        )

    if not payment.gateway_payment_ref:
        raise ValueError("Razorpay payment reference is missing.")

    # --------------------------------------------------
    # 3. Check idempotency key
    # --------------------------------------------------

    existing = db.scalar(
        select(Refund)
        .where(
            Refund.idempotency_key == idempotency_key
        )
        .with_for_update()
    )

    if existing:
        if existing.payment_id != payment_id:
            raise ValueError(
                "Idempotency key belongs to another payment."
            )

        if Decimal(str(existing.amount)) != refund_amount:
            raise ValueError(
                "The same idempotency key cannot be reused "
                "with a different amount."
            )

        if existing.reason != reason:
            raise ValueError(
                "The same idempotency key cannot be reused "
                "with a different reason."
            )

        # A refund with a gateway reference has already been
        # submitted. Return its existing record.
        if existing.execution_reference:
            return _serialize_refund(existing)

        # A definite failure should not be resubmitted using
        # the same idempotency key.
        if existing.status == "FAILED":
            return _serialize_refund(existing)

        # A PENDING record without a gateway reference represents
        # an uncertain request. It can be retried using the
        # original idempotency key.
        refund = existing

    else:
        refund = None

    # --------------------------------------------------
    # 4. Verify payment with Razorpay
    # --------------------------------------------------

    client = get_razorpay_client()

    try:
        gateway_payment = client.payment.fetch(
            payment.gateway_payment_ref
        )
    except Exception as exc:
        raise RuntimeError(
            "Unable to verify the Razorpay payment."
        ) from exc

    if str(gateway_payment.get("status", "")).lower() != "captured":
        raise ValueError(
            "Only captured Razorpay payments can be refunded."
        )

    # --------------------------------------------------
    # 5. Verify gateway amount
    # --------------------------------------------------

    gateway_amount_paise = int(
        gateway_payment.get("amount", 0)
    )

    gateway_refunded_paise = int(
        gateway_payment.get("amount_refunded", 0)
    )

    database_amount_paise = _to_paise(payment.amount)

    if gateway_amount_paise != database_amount_paise:
        raise ValueError(
            "Payment amount does not match the Razorpay payment."
        )

    requested_paise = _to_paise(refund_amount)

    # --------------------------------------------------
    # 6. Check locally pending refund reservations
    # --------------------------------------------------

    local_pending_refunds = db.scalars(
        select(Refund.amount)
        .where(
            Refund.payment_id == payment.payment_id,
            Refund.status.in_(["PENDING", "PROCESSING"]),
            Refund.idempotency_key != idempotency_key,
        )
    ).all()

    local_reserved_paise = sum(
        _to_paise(item)
        for item in local_pending_refunds
    )

    remaining_paise = (
        gateway_amount_paise
        - gateway_refunded_paise
        - local_reserved_paise
    )

    if remaining_paise < 0 or requested_paise > remaining_paise:
        available_rupees = (
            Decimal(max(remaining_paise, 0)) / Decimal("100")
        )

        raise ValueError(
            "Refund exceeds the remaining refundable amount "
            f"of ₹{available_rupees:.2f}."
        )

    # --------------------------------------------------
    # 7. Create and persist refund reservation
    # --------------------------------------------------

    if refund is None:
        refund = Refund(
            payment_id=payment.payment_id,
            order_id=payment.order_id,
            amount=refund_amount,
            reason=reason,
            status="PENDING",
            idempotency_key=idempotency_key,
            status_updated_at=_now(),
        )

        db.add(refund)
        db.flush()

        refund_id = refund.refund_id

        # Persist the reservation BEFORE calling Razorpay.
        # This protects against losing the local refund record
        # if the external request times out or the process stops.
        db.commit()

        # Reacquire the refund row lock before submitting.
        refund = db.scalar(
            select(Refund)
            .where(Refund.refund_id == refund_id)
            .with_for_update()
        )

        if not refund:
            raise RuntimeError(
                "Unable to retrieve the saved refund reservation."
            )

    # --------------------------------------------------
    # 8. Prepare Razorpay refund request
    # --------------------------------------------------

    payload = {
        "amount": requested_paise,
        "speed": "normal",
        "notes": {
            "internal_payment_id": str(payment.payment_id),
            "order_id": str(payment.order_id),
            "reason": reason[:200],
        },
    }

    # --------------------------------------------------
    # 9. Submit refund to Razorpay
    # --------------------------------------------------

    try:
        response = client.payment.refund(
            payment.gateway_payment_ref,
            payload,
            headers={
                "X-Refund-Idempotency": str(idempotency_key)
            },
        )

    except BadRequestError as exc:
        # Razorpay explicitly rejected the request.
        refund.status = "FAILED"
        refund.failure_reason = str(exc)[:2000]
        refund.status_updated_at = _now()

        db.commit()

        raise ValueError(
            "Razorpay rejected the refund request."
        ) from exc

    except Exception as exc:
        # Timeout, connection failure, server error, conflict,
        # or another uncertain outcome.
        #
        # Do not mark this FAILED because Razorpay may have
        # processed the refund without returning a response.
        refund.status = "PENDING"
        refund.failure_reason = str(exc)[:2000]
        refund.status_updated_at = _now()

        db.commit()

        raise RuntimeError(
            "Refund outcome is uncertain. Check the refund status "
            "and retry only with the same idempotency key."
        ) from exc

    # --------------------------------------------------
    # 10. Process Razorpay response
    # --------------------------------------------------

    if not isinstance(response, dict):
        refund.status = "PENDING"
        refund.failure_reason = (
            "Razorpay returned an unexpected response."
        )
        refund.status_updated_at = _now()

        db.commit()

        raise RuntimeError(
            "Unexpected Razorpay response. Refund status requires verification."
        )

    gateway_status = str(
        response.get("status", "pending")
    ).upper()

    status_mapping = {
        "PENDING": "PROCESSING",
        "PROCESSED": "COMPLETED",
        "FAILED": "FAILED",
    }

    refund.status = status_mapping.get(
        gateway_status,
        "PROCESSING",
    )

    refund.execution_reference = response.get("id")

    refund.destination_method = None
   

    refund.failure_reason = response.get(
        "error_description"
    )

    refund.status_updated_at = _now()

    if refund.status == "COMPLETED":
        refund.completed_at = _now()

    elif refund.status == "FAILED":
        refund.completed_at = None

    db.commit()
    db.refresh(refund)

    return _serialize_refund(refund)


# ------------------------------------------------------
# Retrieve refunds belonging to a payment
# ------------------------------------------------------

def get_payment_refunds(
    db: Session,
    payment_id: int,
):
    refunds = db.scalars(
        select(Refund)
        .where(
            Refund.payment_id == payment_id
        )
        .order_by(
            Refund.created_at.desc(),
            Refund.refund_id.desc(),
        )
    ).all()

    return [
        _serialize_refund(refund)
        for refund in refunds
    ]

def reconcile_payment_refunds(
    db: Session,
    payment_id: int,
):
    """
    Read existing refunds from Razorpay and synchronize
    matching local refund records. Never creates refunds.
    """

    payment = db.scalar(
        select(Payment).where(
            Payment.payment_id == payment_id,
            Payment.is_active.is_(True),
            Payment.is_deleted.is_(False),
        )
    )

    if not payment:
        raise ValueError("Payment not found.")

    if (payment.gateway_name or "").strip().upper() != "RAZORPAY":
        raise ValueError("Payment is not a Razorpay payment.")

    if not payment.gateway_payment_ref:
        raise ValueError("Razorpay payment reference is missing.")

    client = get_razorpay_client()

    try:
        gateway_result = client.payment.fetch_multiple_refund(
            payment.gateway_payment_ref
        )
    except Exception as exc:
        raise RuntimeError(
            "Unable to retrieve Razorpay refund history."
        ) from exc

    if not isinstance(gateway_result, dict):
        raise RuntimeError("Unexpected Razorpay refund response.")

    gateway_refunds = gateway_result.get("items", [])

    local_refunds = db.scalars(
        select(Refund)
        .where(Refund.payment_id == payment_id)
        .with_for_update()
    ).all()

    gateway_by_id = {
        item.get("id"): item
        for item in gateway_refunds
        if item.get("id")
    }

    updated = []
    unmatched_local = []
    unmatched_gateway = []
    skipped = []

    status_mapping = {
        "pending": "PROCESSING",
        "processed": "COMPLETED",
        "failed": "FAILED",
    }

    for refund in local_refunds:
        gateway_id = refund.execution_reference

        if not gateway_id:
            unmatched_local.append(refund.refund_id)
            continue

        gateway_refund = gateway_by_id.get(gateway_id)

        if not gateway_refund:
            unmatched_local.append(refund.refund_id)
            continue

        if gateway_refund.get("payment_id") != payment.gateway_payment_ref:
            skipped.append({
                "refund_id": refund.refund_id,
                "reason": "Gateway payment reference mismatch",
            })
            continue

        gateway_amount = int(gateway_refund.get("amount", 0))
        local_amount = _to_paise(refund.amount)

        if gateway_amount != local_amount:
            skipped.append({
                "refund_id": refund.refund_id,
                "reason": "Refund amount mismatch",
            })
            continue

        gateway_status = str(
            gateway_refund.get("status", "")
        ).lower()

        new_status = status_mapping.get(gateway_status)

        if not new_status:
            skipped.append({
                "refund_id": refund.refund_id,
                "reason": "Unknown Razorpay refund status",
            })
            continue

        old_status = refund.status

        refund.status = new_status
        refund.status_updated_at = _now()

        if new_status == "COMPLETED":
            refund.completed_at = (
                refund.completed_at or _now()
            )
            refund.failure_reason = None

        elif new_status == "FAILED":
            refund.completed_at = None
            refund.failure_reason = (
                gateway_refund.get("error_description")
                or gateway_refund.get("error_reason")
            )

        else:
            refund.completed_at = None
            refund.failure_reason = None

        updated.append({
            "refund_id": refund.refund_id,
            "gateway_refund_id": gateway_id,
            "previous_status": old_status,
            "current_status": new_status,
        })

    matched_gateway_ids = {
        refund.execution_reference
        for refund in local_refunds
        if refund.execution_reference in gateway_by_id
    }

    unmatched_gateway = [
        item.get("id")
        for item in gateway_refunds
        if item.get("id") not in matched_gateway_ids
    ]

    db.commit()

    return {
        "payment_id": payment_id,
        "gateway_refund_count": len(gateway_refunds),
        "updated_refunds": updated,
        "unmatched_local_refund_ids": unmatched_local,
        "unmatched_gateway_refund_ids": unmatched_gateway,
        "skipped_refunds": skipped,
    }


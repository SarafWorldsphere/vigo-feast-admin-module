
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.dependencies import require_admin_auth
from module44_backend.database import get_db
from module44_backend.models.payment import Payment
from module44_backend.services.payment import get_payments
from module44_backend.services.refund import (
    create_refund,
    get_payment_refunds,
    reconcile_payment_refunds,
)


router = APIRouter(
    prefix="/api/admin/payments",
    tags=["Payment Management"],
    dependencies=[Depends(require_admin_auth)],
)


class RefundRequest(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    reason: str = Field(min_length=3, max_length=250)


@router.get("/")
def list_payments(
    search: str | None = Query(default=None, max_length=100),
    status: str | None = Query(default=None, max_length=30),
    method: str | None = Query(default=None, max_length=30),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    try:
        return get_payments(
            db=db,
            search=search,
            status=status,
            method=method,
            page=page,
            page_size=page_size,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Payment data is temporarily unavailable.",
        ) from exc


@router.post("/{payment_id}/refunds", status_code=status.HTTP_201_CREATED)
def initiate_refund(
    payment_id: int,
    request: RefundRequest,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    try:
        return create_refund(
            db=db,
            payment_id=payment_id,
            amount=request.amount,
            reason=request.reason,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Refund data is temporarily unavailable.",
        ) from exc


@router.get("/{payment_id}/refunds")
def list_payment_refunds(
    payment_id: int,
    db: Session = Depends(get_db),
):
    payment = db.get(Payment, payment_id)

    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found.")

    try:
        return {
            "payment_id": payment_id,
            "refunds": get_payment_refunds(db, payment_id),
        }
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Refund history is temporarily unavailable.",
        ) from exc
@router.post("/{payment_id}/refunds/reconcile")
def reconcile_refunds(
    payment_id: int,
    db: Session = Depends(get_db),
):
    try:
        return reconcile_payment_refunds(
            db=db,
            payment_id=payment_id,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        db.rollback()
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Refund reconciliation is temporarily unavailable.",
        ) from exc
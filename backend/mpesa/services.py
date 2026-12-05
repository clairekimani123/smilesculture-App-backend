import logging

from django.db import transaction

from orders.services import (
    handle_paid_order,
    handle_deposit_paid,
    handle_balance_paid,
)
from .models import MpesaTransaction

logger = logging.getLogger(__name__)


def on_payment_success(txn):
    """Apply a confirmed payment to its order."""
    order = txn.order
    if txn.purpose == "deposit":
        handle_deposit_paid(order, txn.amount)
    elif txn.purpose == "balance":
        handle_balance_paid(order, txn.amount)
    else:
        handle_paid_order(order)


def on_payment_failed(txn, reason: str):
    """Order status is untouched — the customer can retry."""
    logger.info(
        "Payment failed for order %s (%s): %s",
        txn.order_id, txn.checkout_request_id, reason,
    )


def _to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def finalize_transaction(checkout_request_id, *, result_code, result_desc="",
                         raw=None, receipt=""):
    """
    The ONE place a transaction moves out of INITIATED.
    Used by the Daraja callback AND the status-query fallback; the row lock
    plus the status check mean whichever arrives second is a harmless no-op.
    """
    code = _to_int(result_code)

    # Stage 1 — record the fact. Committed on its own, whatever happens next.
    with transaction.atomic():
        txn = (
            MpesaTransaction.objects
            .select_for_update()
            .select_related("order")
            .get(checkout_request_id=checkout_request_id)
        )
        if txn.status != MpesaTransaction.Status.INITIATED:
            return txn  # already handled by the other path

        txn.result_code = code
        txn.result_desc = result_desc
        if raw is not None:
            txn.raw_callback = raw

        if code == 0:
            txn.status = MpesaTransaction.Status.SUCCESS
            txn.mpesa_receipt = receipt or ""
        elif code == 1037:
            txn.status = MpesaTransaction.Status.TIMEOUT
        else:
            txn.status = MpesaTransaction.Status.FAILED
        txn.save()

    # Stage 2 — act on it. A bug here must never un-record a payment.
    try:
        with transaction.atomic():
            if code == 0:
                on_payment_success(txn)
            else:
                on_payment_failed(txn, result_desc or "failed")
    except Exception:
        logger.exception(
            "Transaction %s recorded as %s but the order update failed",
            txn.checkout_request_id, txn.status,
        )
    return txn
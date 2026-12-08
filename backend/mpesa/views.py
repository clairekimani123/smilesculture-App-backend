import logging
import re
from decimal import Decimal

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from orders.models import Order
from orders.services import ensure_payment_terms
from orders.tokens import get_order_by_token
from .models import MpesaTransaction
from .daraja import stk_push, query_status
from .services import finalize_transaction

logger = logging.getLogger(__name__)

# The callback normally lands within ~10s. Give it a head start before we
# ever bother Safaricom, then ask at most once per window.
QUERY_AFTER_SECONDS = 25
QUERY_EVERY_SECONDS = 15

QUERY_MESSAGES = {
    1: "Insufficient funds in M-Pesa account",
    1032: "Request cancelled by user",
    1037: "No response from user (timeout)",
}

# The ORDER decides what is being paid. The browser's "purpose" is ignored.
PURPOSE_BY_STATUS = {
    Order.Status.PENDING: "order",               # in-stock: pay in full
    Order.Status.AWAITING_DEPOSIT: "deposit",    # made-to-order: pay the deposit
    Order.Status.AWAITING_BALANCE: "balance",    # made-to-order: pay the balance
}


def normalize_phone(raw):
    """Return 2547XXXXXXXX / 2541XXXXXXXX, or None if the number isn't valid."""
    d = re.sub(r"\D", "", str(raw or ""))
    if len(d) == 10 and d[0] == "0":
        d = "254" + d[1:]
    elif len(d) == 9 and d[0] in "71":
        d = "254" + d
    return d if re.fullmatch(r"254[17]\d{8}", d) else None


def _clean(value):
    return (value or "").strip()


@api_view(["POST"])
@permission_classes([AllowAny])
def initiate_payment(request, token):
    """Fires STK push. Returns 202; the frontend polls /status/<id>/ for the result."""
    order = get_order_by_token(token)
    if order is None:
        return Response({"detail": "Order not found."}, status=status.HTTP_404_NOT_FOUND)

    purpose = PURPOSE_BY_STATUS.get(order.status)
    if purpose is None:
        return Response(
            {"detail": f"Order {order.id} isn't awaiting payment (status={order.status})."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Contact details: use what the form sent, fall back to what's on the order ---
    existing_phone = order.phone if order.phone != "PENDING" else ""
    phone = normalize_phone(request.data.get("phone") or existing_phone)
    if phone is None:
        return Response(
            {"detail": "Enter a valid M-Pesa number, e.g. 0712345678."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = _clean(request.data.get("email")) or _clean(order.email)
    name = _clean(request.data.get("name")) or _clean(order.name)
    area = _clean(request.data.get("area")) or _clean(order.area)

    if not email:
        return Response(
            {"detail": "Enter your email so we can send you updates."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        validate_email(email)
    except ValidationError:
        return Response(
            {"detail": "Enter a valid email address."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not area:
        return Response(
            {"detail": "Enter where we should deliver your order."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Save them on the order so every later email (timeframe, production,
    # balance due, shipped) has what it needs.
    updates = []
    for field, value in (("phone", phone), ("email", email), ("name", name), ("area", area)):
        if value and getattr(order, field) != value:
            setattr(order, field, value)
            updates.append(field)
    if updates:
        order.save(update_fields=updates + ["updated_at"])

    # Calculates AND saves deposit/balance the first time they're needed
    amount = ensure_payment_terms(order, purpose)

    try:
        daraja = stk_push(
            phone=phone,
            amount=int(amount),
            account_ref=f"ORDER{order.id}",
            description=f"Smiles Culture order #{order.id} ({purpose})",
        )
    except Exception as e:
        logger.exception("STK push failed for order %s", order.id)
        return Response(
            {"detail": "Failed to reach MPesa. Try again in a moment.", "error": str(e)},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    if daraja.get("ResponseCode") != "0":
        return Response(
            {"detail": "MPesa rejected the request.",
             "safaricom": daraja.get("errorMessage") or daraja},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    txn = MpesaTransaction.objects.create(
        order=order,
        checkout_request_id=daraja["CheckoutRequestID"],
        merchant_request_id=daraja.get("MerchantRequestID", ""),
        phone=phone,
        amount=Decimal(amount),
        purpose=purpose,
        status=MpesaTransaction.Status.INITIATED,
    )

    return Response(
        {
            "transaction_id": str(txn.id),
            "checkout_request_id": txn.checkout_request_id,
            "status": txn.status,
            "message": "STK push sent. Enter your PIN on your phone.",
        },
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def mpesa_callback(request):
    """Daraja POSTs here. Do the minimum, ALWAYS answer 200."""
    body = request.data
    logger.info("MPesa callback: %s", body)

    stk = body.get("Body", {}).get("stkCallback", {})
    checkout_id = stk.get("CheckoutRequestID")
    if not checkout_id:
        return Response({"ResultCode": 0, "ResultDesc": "Accepted"})

    metadata = {
        i["Name"]: i.get("Value")
        for i in stk.get("CallbackMetadata", {}).get("Item", [])
    }

    try:
        finalize_transaction(
            checkout_id,
            result_code=stk.get("ResultCode"),
            result_desc=stk.get("ResultDesc", ""),
            raw=body,
            receipt=metadata.get("MpesaReceiptNumber", ""),
        )
    except MpesaTransaction.DoesNotExist:
        logger.warning("Callback for unknown CheckoutRequestID: %s", checkout_id)
    except Exception:
        logger.exception("Callback processing failed for %s", checkout_id)

    return Response({"ResultCode": 0, "ResultDesc": "Accepted"})


def _may_query_safaricom(txn) -> bool:
    age = (timezone.now() - txn.created_at).total_seconds()
    if age < QUERY_AFTER_SECONDS:
        return False
    # cache.add is atomic: only ONE request per window wins the right to call Safaricom
    return cache.add(f"mpesa-query:{txn.checkout_request_id}", 1, QUERY_EVERY_SECONDS)


@api_view(["GET"])
@permission_classes([AllowAny])
def payment_status(request, checkout_request_id):
    try:
        txn = MpesaTransaction.objects.select_related("order").get(
            checkout_request_id=checkout_request_id
        )
    except MpesaTransaction.DoesNotExist:
        return Response({"status": "unknown"}, status=status.HTTP_404_NOT_FOUND)

    # Your database is the normal source of truth. Safaricom is the backup.
    if txn.status == MpesaTransaction.Status.INITIATED and _may_query_safaricom(txn):
        try:
            q = query_status(txn.checkout_request_id)
        except Exception as e:
            logger.warning("STK query failed for %s: %s", txn.checkout_request_id, e)
        else:
            code = q.get("ResultCode")
            # Still processing = an errorCode and no ResultCode. Leave it alone.
            if code is not None and str(code).isdigit():
                code = int(code)
                desc = (
                    "Confirmed via status query" if code == 0
                    else QUERY_MESSAGES.get(code, q.get("ResultDesc", "Payment failed"))
                )
                txn = finalize_transaction(
                    txn.checkout_request_id, result_code=code, result_desc=desc
                )

    txn.order.refresh_from_db(fields=["status"])
    return Response({
        "status": txn.status,
        "result_code": txn.result_code,
        "result_desc": txn.result_desc,
        "mpesa_receipt": txn.mpesa_receipt,
        "purpose": txn.purpose,
        "order_id": txn.order_id,
        "order_status": txn.order.status,
    })
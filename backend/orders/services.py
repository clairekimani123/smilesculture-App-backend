import logging
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from .tokens import make_order_token
from django.utils.html import linebreaks, urlize


from .models import Order

logger = logging.getLogger(__name__)


# 2) replace _send (adds an HTML copy with clickable links; Brevo's API docs list an HTML body as a requirement, so send both)
def _send(subject, message, to):
    try:
        html = linebreaks(urlize(message, autoescape=True), autoescape=False)
        send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to] if isinstance(to, str) else to,
            html_message=html,
            fail_silently=False,
        )
    except Exception:
        logger.exception("Failed to send email '%s' to %s", subject, to)


# ═══════════════════════════════════════════════════════════════════
# Formatting helpers: safe on None, so an email can never crash a payment
# ═══════════════════════════════════════════════════════════════════

def _kes(value) -> str:
    return f"{value:,.0f}" if value is not None else "—"


def _date(value) -> str:
    return f"{value:%d %b %Y}" if value else "to be confirmed"


# ═══════════════════════════════════════════════════════════════════
# Payment terms: calculate AND save deposit/balance the first time needed
# ═══════════════════════════════════════════════════════════════════

def ensure_payment_terms(order: Order, purpose: str) -> Decimal:
    """
    Return the amount to charge for `purpose` ("order" | "deposit" | "balance").
    Deposit/balance are saved on the order the first time they're needed.
    If the owner already set them (set_production_timeframe), we keep them.
    Whole shillings only: STK Push can't take cents, so what we store is
    exactly what we charge.
    """
    if purpose == "order":
        return order.total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    changed = []
    if order.deposit_amount is None:
        order.deposit_amount = (
            order.total * Decimal(order.deposit_percentage) / Decimal(100)
        ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        changed.append("deposit_amount")
    if order.balance_amount is None:
        order.balance_amount = order.total - order.deposit_amount
        changed.append("balance_amount")
    if changed:
        order.save(update_fields=changed + ["updated_at"])

    return order.deposit_amount if purpose == "deposit" else order.balance_amount


# ═══════════════════════════════════════════════════════════════════
# Payment confirmed: check stock, branch into the right flow
# ═══════════════════════════════════════════════════════════════════

@transaction.atomic
def handle_paid_order(order: Order) -> None:
    out_of_stock_items = []

    for item in order.items.select_related("product"):
        product = item.product
        # Lock the product row to avoid races when two people buy the last item
        product = type(product).objects.select_for_update().get(pk=product.pk)

        if product.stock < item.quantity:
            item.was_out_of_stock_at_purchase = True
            item.save(update_fields=["was_out_of_stock_at_purchase"])
            out_of_stock_items.append(item)
        else:
            product.stock -= item.quantity
            product.save(update_fields=["stock"])

    if out_of_stock_items:
        order.has_out_of_stock = True
        order.status = Order.Status.AWAITING_TIMEFRAME
        order.save()

        def _emails():
            _notify_owner_needs_timeframe(order, out_of_stock_items)
            _notify_customer_pending_timeframe(order)
    else:
        order.status = Order.Status.PAID
        order.save()

        def _emails():
            _notify_owner_new_order(order)
            _notify_customer_order_confirmed(order)

    # Emails go out only AFTER the DB commit, and can never undo it.
    transaction.on_commit(_emails, robust=True)


# ═══════════════════════════════════════════════════════════════════
# Owner sets timeframe → deposit requested
# ═══════════════════════════════════════════════════════════════════

def set_production_timeframe(order: Order, days: int, note: str = "") -> None:
    if order.status != Order.Status.AWAITING_TIMEFRAME:
        raise ValueError("This order isn't awaiting a timeframe.")

    today = timezone.now().date()
    order.estimated_days = days
    order.production_start_date = today
    order.target_completion_date = today + timedelta(days=days)
    order.owner_note_to_customer = note

    # Out-of-stock (made-to-order) total
    oos_total = sum(
        (i.line_total for i in order.items.filter(was_out_of_stock_at_purchase=True)),
        Decimal("0"),
    )

    # Deposit = deposit_percentage of the made-to-order items
    deposit = (oos_total * Decimal(order.deposit_percentage) / Decimal(100)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )

    order.deposit_amount = deposit
    order.balance_amount = (oos_total - deposit).quantize(Decimal("1"))

    # NOTE: customer is charged only the deposit for now. You can improve this
    # later to charge deposit + in-stock items.
    order.status = Order.Status.AWAITING_DEPOSIT
    order.save()

    _notify_customer_timeframe_and_deposit(order)



# ═══════════════════════════════════════════════════════════════════
# Deposit paid → start production
# ═══════════════════════════════════════════════════════════════════

def handle_deposit_paid(order: Order, amount: Decimal) -> None:
       # Made-to-order orders start in AWAITING_DEPOSIT, so PENDING is no longer allowed here
    if order.status != Order.Status.AWAITING_DEPOSIT:
        logger.warning("Deposit paid on order %s but status=%s", order.id, order.status)
        return
    if order.deposit_amount and amount < order.deposit_amount:
        _notify_owner_underpaid(order, amount, order.deposit_amount)
        return

    # Safety net: derive any missing terms from what was actually paid
    if order.deposit_amount is None:
        order.deposit_amount = amount
    if order.balance_amount is None:
        order.balance_amount = max(order.total - amount, Decimal("0"))

    order.deposit_paid_at = timezone.now()
    order.status = Order.Status.IN_PRODUCTION
    order.save()

    def _emails():
        _notify_owner_deposit_paid(order)
        _notify_customer_in_production(order)

    transaction.on_commit(_emails, robust=True)


# ═══════════════════════════════════════════════════════════════════
# Owner marks finished → balance requested
# ═══════════════════════════════════════════════════════════════════

def mark_ready_for_balance(order: Order) -> None:
    if order.status != Order.Status.IN_PRODUCTION:
        raise ValueError("Order isn't in production.")
    order.status = Order.Status.AWAITING_BALANCE
    order.save()
    _notify_customer_balance_due(order)


# ═══════════════════════════════════════════════════════════════════
# Balance paid → ship
# ═══════════════════════════════════════════════════════════════════

def handle_balance_paid(order: Order, amount: Decimal) -> None:
    if order.status != Order.Status.AWAITING_BALANCE:
        logger.warning("Balance paid on order %s but status=%s", order.id, order.status)
        return
    if order.balance_amount and amount < order.balance_amount:
        _notify_owner_underpaid(order, amount, order.balance_amount)
        return

    order.balance_paid_at = timezone.now()
    order.status = Order.Status.SHIPPED
    order.save()

    def _emails():
        _notify_owner_balance_paid(order)
        _notify_customer_shipped(order)

    transaction.on_commit(_emails, robust=True)


# ═══════════════════════════════════════════════════════════════════
# Emails
# ═══════════════════════════════════════════════════════════════════

def _owner_email():
    return getattr(settings, "OWNER_EMAIL", "") or settings.DEFAULT_FROM_EMAIL

def _notify_owner_needs_timeframe(order, items):
    lines = "\n".join(f"  - {i.product.name} x{i.quantity}" for i in items)
    _send(
        f"[ACTION] Order #{order.id} — set production timeframe",
        f"Order #{order.id} from {order.phone} ({order.email or 'no email'}) "
        f"has out-of-stock items:\n\n{lines}\n\n"
        f"Admin: {settings.BACKEND_URL}/admin/orders/order/{order.id}/change/",
        _owner_email(),
    )


def _notify_customer_pending_timeframe(order):
    if not order.email:
        return
    _send(
        f"Order #{order.id} received — designer will confirm shortly",
        "Thanks for your order! Some items are made to order. "
        "Our designer will email you a timeframe and deposit request shortly.",
        order.email,
    )


def _notify_customer_timeframe_and_deposit(order):
    if not order.email:
        return
    note = f"\n\nNote from our designer:\n{order.owner_note_to_customer}" \
        if order.owner_note_to_customer else ""
    _send(
        f"Order #{order.id}: timeframe + deposit required",
        f"Your made-to-order piece is scheduled.\n\n"
        f"Estimated production: {order.estimated_days} days\n"
        f"Target completion: {_date(order.target_completion_date)}\n\n"
        f"Deposit due ({order.deposit_percentage}%): KES {_kes(order.deposit_amount)}\n"
        f"Balance on completion: KES {_kes(order.balance_amount)}\n\n"
        f"Pay deposit: {settings.FRONTEND_URL}/orders/{make_order_token(order)}/pay?purpose=deposit"
        f"{note}",
        order.email,
    )


def _notify_owner_deposit_paid(order):
    _send(
        f"[DEPOSIT PAID] Order #{order.id}",
        f"Deposit KES {_kes(order.deposit_amount)} received. Start production.",
        _owner_email(),
    )


def _notify_customer_in_production(order):
    if not order.email:
        return
    _send(
        f"Order #{order.id} is in production ✂️",
        f"Deposit received! Target completion: {_date(order.target_completion_date)}.",
        order.email,
    )


def _notify_customer_balance_due(order):
    if not order.email:
        return
    _send(
        f"Order #{order.id} is ready — balance due",
        f"Your piece is finished. Pay KES {_kes(order.balance_amount)} to ship.\n\n"
        f"Pay balance: {settings.FRONTEND_URL}/orders/{make_order_token(order)}/pay?purpose=balance",
        order.email,
    )


def _notify_owner_balance_paid(order):
    _send(
        f"[BALANCE PAID] Order #{order.id} — ready to ship",
        f"Balance KES {_kes(order.balance_amount)} received. Ship order #{order.id}.",
        _owner_email(),
    )


def _notify_customer_shipped(order):
    if not order.email:
        return
    _send(
        f"Order #{order.id} has shipped 🚚",
        "Your order is on its way!",
        order.email,
    )


def _notify_owner_new_order(order):
    _send(
        f"[NEW ORDER] #{order.id} — {order.phone}",
        f"All items in stock. Total KES {_kes(order.total)}.",
        _owner_email(),
    )


def _notify_customer_order_confirmed(order):
    if not order.email:
        return
    _send(
        f"Order #{order.id} confirmed",
        "Thanks! We'll notify you when it ships.",
        order.email,
    )


def _notify_owner_underpaid(order, amount, expected):
    _send(
        f"[UNDERPAID] Order #{order.id}",
        f"Received KES {_kes(amount)}. Expected KES {_kes(expected)}.",
        _owner_email(),
    ) 
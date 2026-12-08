import logging
import re
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape, linebreaks, urlize

from .models import Order
from .tokens import make_order_token

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════
# Sending: plain text + a branded HTML copy
# ═══════════════════════════════════════════════════════════════════

# Lines made only of capitals (e.g. "YOUR ORDER") become bold purple headings in the HTML copy
_HEADING = re.compile(r"^([A-Z][A-Z0-9 ?-]{2,})$", re.MULTILINE)


def _html(message, cta=None):
    body = urlize(message, autoescape=True)
    body = _HEADING.sub(
        r'<strong style="color:#A656A6;letter-spacing:0.5px">\1</strong>', body
    )
    body = linebreaks(body, autoescape=False)

    button = ""
    if cta:
        label, url = cta
        button = (
            '<p style="margin:28px 0">'
            f'<a href="{escape(url)}" style="background:#A656A6;color:#ffffff;padding:12px 24px;'
            'border-radius:8px;text-decoration:none;font-weight:bold;display:inline-block">'
            f"{escape(label)}</a></p>"
        )

    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:560px;'
        'margin:0 auto;color:#333;line-height:1.6">'
        '<h2 style="color:#A656A6;margin:0 0 4px">Smiles Culture</h2>'
        '<hr style="border:none;border-top:2px solid #A656A6;margin:0 0 20px">'
        f"{body}{button}</div>"
    )


def _send(subject, message, to, *, cta=None, reply_to=None):
    """Never raises: an email problem must not undo a payment."""
    try:
        recipients = [to] if isinstance(to, str) else list(to)
        email = EmailMultiAlternatives(
            subject=subject,
            body=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=recipients,
            reply_to=reply_to,
        )
        email.attach_alternative(_html(message, cta), "text/html")
        email.send(fail_silently=False)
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
    Return the amount to charge for `purpose` ("order" | "deposit" | "balance"),
    saving deposit/balance on the order the first time they're needed.
    Whole shillings only: STK Push can't take cents.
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

    today = timezone.localdate()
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

    # Promise a date only if the designer hasn't set one AND a default is configured
    default_days = getattr(settings, "DEFAULT_PRODUCTION_DAYS", 0)
    if order.target_completion_date is None and default_days > 0:
        today = timezone.localdate()
        order.estimated_days = default_days
        order.production_start_date = today
        order.target_completion_date = today + timedelta(days=default_days)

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
# Email building blocks
# ═══════════════════════════════════════════════════════════════════

def _owner_email():
    return getattr(settings, "OWNER_EMAIL", "") or settings.DEFAULT_FROM_EMAIL


def _reply_to():
    """Customers' replies should reach the designer, not a no-reply address."""
    owner = getattr(settings, "OWNER_EMAIL", "")
    return [owner] if owner else None


def _order_url(order, path=""):
    return f"{settings.FRONTEND_URL}/orders/{make_order_token(order)}{path}"


def _admin_url(order):
    return f"{settings.BACKEND_URL}/admin/orders/order/{order.id}/change/"


def _compose(*sections):
    return "\n\n".join(s for s in sections if s)


def _section(title, body):
    return f"{title}\n{body}" if body else ""


def _greeting(order):
    name = (order.name or "").strip()
    return f"Hi {name.split()[0]}," if name else "Hello,"


def _contact_line():
    whatsapp = getattr(settings, "SHOP_WHATSAPP", "")
    if whatsapp:
        return f"Questions? WhatsApp us: https://wa.me/{whatsapp}"
    if getattr(settings, "OWNER_EMAIL", ""):
        return "Questions? Just reply to this email."
    return ""


def _items_text(order):
    lines = []
    for item in order.items.select_related("product"):
        tag = " (made to order)" if item.was_out_of_stock_at_purchase else ""
        lines.append(
            f"• {item.product.name} × {item.quantity} — KES {_kes(item.line_total)}{tag}"
        )
    return "\n".join(lines)


def _item_summary(order):
    """Short product label for subject lines: 'Custom Scrunchie' or 'Custom Scrunchie +2 more'."""
    names = [i.product.name for i in order.items.select_related("product")]
    if not names:
        return ""
    return names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1} more"


_RECEIPT_LABELS = {
    "order": "M-Pesa receipt",
    "deposit": "M-Pesa receipt (deposit)",
    "balance": "M-Pesa receipt (balance)",
}


def _receipt_line(order, purpose):
    txn = (
        order.mpesa_transactions.filter(status="success", purpose=purpose)
        .order_by("-created_at")
        .first()
    )
    if txn and txn.mpesa_receipt:
        return f"{_RECEIPT_LABELS[purpose]}: {txn.mpesa_receipt}"
    return ""


def _payment_block(order, *receipt_purposes):
    lines = [f"Order total: KES {_kes(order.total)}"]
    if order.deposit_amount is not None:
        paid = " (paid)" if order.deposit_paid_at else ""
        lines.append(f"Deposit: KES {_kes(order.deposit_amount)}{paid}")
    if order.balance_amount is not None:
        paid = " (paid)" if order.balance_paid_at else ""
        lines.append(f"Balance: KES {_kes(order.balance_amount)}{paid}")
    lines += [_receipt_line(order, p) for p in receipt_purposes]
    return "\n".join(line for line in lines if line)


def _when_text(order):
    if order.target_completion_date:
        lines = []
        if order.estimated_days:
            lines.append(f"Estimated production time: {order.estimated_days} days")
        lines.append(f"Estimated completion: {_date(order.target_completion_date)}")
        return "\n".join(lines)
    return "Estimated completion: we'll confirm the date shortly."


def _customer_block(order):
    """Who to contact and where to deliver (for the owner)."""
    rows = [
        ("Customer", order.name),
        ("Phone", order.phone if order.phone != "PENDING" else None),
        ("Email", order.email),
        ("Delivery area", order.area),
    ]
    return "\n".join(f"{label}: {value}" for label, value in rows if value)


def _designer_note(order):
    if order.owner_note_to_customer:
        return f"Note from our designer:\n{order.owner_note_to_customer}"
    return ""


# ═══════════════════════════════════════════════════════════════════
# Emails to the designer
# ═══════════════════════════════════════════════════════════════════

def _notify_owner_needs_timeframe(order, items):
    lines = "\n".join(
        f"• {i.product.name} × {i.quantity} — KES {_kes(i.line_total)}" for i in items
    )
    body = _compose(
        f"Order #{order.id} is paid, but some items are out of stock. Please set a production timeframe.",
        _section("OUT-OF-STOCK ITEMS", lines),
        _section("PAYMENT", _payment_block(order, "order")),
        _section("CUSTOMER", _customer_block(order)),
    )
    _send(
        f"[ACTION] Order #{order.id} — set production timeframe",
        body,
        _owner_email(),
        cta=("Open order in admin", _admin_url(order)),
    )


def _notify_owner_deposit_paid(order):
    body = _compose(
        f"Deposit received for order #{order.id}. Start production.",
        _section("ITEMS", _items_text(order)),
        _section("PAYMENT", _payment_block(order, "deposit")),
        _section("TIMELINE", _when_text(order)),
        _section("CUSTOMER", _customer_block(order)),
    )
    _send(
        f"[DEPOSIT PAID] Order #{order.id} — {_item_summary(order)}",
        body,
        _owner_email(),
        cta=("Open order in admin", _admin_url(order)),
    )


def _notify_owner_balance_paid(order):
    body = _compose(
        f"Balance received for order #{order.id}. Ship it.",
        _section("ITEMS", _items_text(order)),
        _section("PAYMENT", _payment_block(order, "deposit", "balance")),
        _section("SHIP TO", _customer_block(order)),
    )
    _send(
        f"[BALANCE PAID] Order #{order.id} — {_item_summary(order)} — ready to ship",
        body,
        _owner_email(),
        cta=("Open order in admin", _admin_url(order)),
    )


def _notify_owner_new_order(order):
    body = _compose(
        f"New order #{order.id}. All items are in stock.",
        _section("ITEMS", _items_text(order)),
        _section("PAYMENT", _payment_block(order, "order")),
        _section("SHIP TO", _customer_block(order)),
    )
    _send(
        f"[NEW ORDER] #{order.id} — {_item_summary(order)}",
        body,
        _owner_email(),
        cta=("Open order in admin", _admin_url(order)),
    )


def _notify_owner_underpaid(order, amount, expected):
    body = _compose(
        f"Order #{order.id} received KES {_kes(amount)} but expected KES {_kes(expected)}.",
        _section("ITEMS", _items_text(order)),
        _section("CUSTOMER", _customer_block(order)),
    )
    _send(
        f"[UNDERPAID] Order #{order.id}",
        body,
        _owner_email(),
        cta=("Open order in admin", _admin_url(order)),
    )


# ═══════════════════════════════════════════════════════════════════
# Emails to the customer (only if they gave an email address)
# ═══════════════════════════════════════════════════════════════════

def _notify_customer_pending_timeframe(order):
    if not order.email:
        return
    url = _order_url(order)
    body = _compose(
        f"{_greeting(order)}\n\nThanks for your order! Some items are made to order, so our "
        "designer will email you a timeframe and a deposit request shortly.",
        _section("YOUR ORDER", _items_text(order)),
        f"Track your order any time:\n{url}",
        _contact_line(),
    )
    _send(
        f"Order #{order.id} received — designer will confirm shortly",
        body,
        order.email,
        cta=("Track my order", url),
        reply_to=_reply_to(),
    )


def _notify_customer_timeframe_and_deposit(order):
    if not order.email:
        return
    pay_url = _order_url(order, "/pay")
    body = _compose(
        f"{_greeting(order)}\n\nYour made-to-order piece is scheduled.",
        _section("YOUR ORDER", _items_text(order)),
        _section("WHEN WILL IT BE READY?", _when_text(order)),
        _section(
            "PAYMENT",
            f"Deposit due ({order.deposit_percentage}%): KES {_kes(order.deposit_amount)}\n"
            f"Balance on completion: KES {_kes(order.balance_amount)}",
        ),
        _designer_note(order),
        f"Pay your deposit here:\n{pay_url}",
        _contact_line(),
    )
    _send(
        f"Order #{order.id}: timeframe + deposit required",
        body,
        order.email,
        cta=("Pay deposit", pay_url),
        reply_to=_reply_to(),
    )


def _notify_customer_in_production(order):
    if not order.email:
        return
    url = _order_url(order)
    body = _compose(
        f"{_greeting(order)}\n\nThank you! We've received your deposit and started making your order.",
        _section("YOUR ORDER", _items_text(order)),
        _section("PAYMENT", _payment_block(order, "deposit")),
        _section("WHEN WILL IT BE READY?", _when_text(order)),
        _designer_note(order),
        _section(
            "WHAT HAPPENS NEXT",
            "1. We make your piece.\n"
            "2. When it's ready we'll email you so you can pay the balance.\n"
            "3. Once the balance is paid, we ship it.",
        ),
        f"Track your order any time:\n{url}",
        _contact_line(),
    )
    _send(
        f"Order #{order.id} is in production ✂️",
        body,
        order.email,
        cta=("Track my order", url),
        reply_to=_reply_to(),
    )


def _notify_customer_balance_due(order):
    if not order.email:
        return
    pay_url = _order_url(order, "/pay")
    body = _compose(
        f"{_greeting(order)}\n\nGreat news: your piece is finished! 🎉",
        _section("YOUR ORDER", _items_text(order)),
        _section("PAYMENT", _payment_block(order, "deposit")),
        f"Please pay the balance of KES {_kes(order.balance_amount)} and we'll ship your order"
        + (f" to {order.area}." if order.area else "."),
        f"Pay the balance here:\n{pay_url}",
        _contact_line(),
    )
    _send(
        f"Order #{order.id} is ready — balance due",
        body,
        order.email,
        cta=("Pay balance", pay_url),
        reply_to=_reply_to(),
    )


def _notify_customer_shipped(order):
    if not order.email:
        return
    url = _order_url(order)
    body = _compose(
        f"{_greeting(order)}\n\nYour order is on its way! 🚚",
        _section("YOUR ORDER", _items_text(order)),
        _section("DELIVERY", f"Delivery area: {order.area}" if order.area else ""),
        _section("PAYMENT", _payment_block(order, "deposit", "balance")),
        f"Thank you for shopping with Smiles Culture. Your order page:\n{url}",
        _contact_line(),
    )
    _send(
        f"Order #{order.id} has shipped 🚚",
        body,
        order.email,
        cta=("View my order", url),
        reply_to=_reply_to(),
    )


def _notify_customer_order_confirmed(order):
    if not order.email:
        return
    url = _order_url(order)
    body = _compose(
        f"{_greeting(order)}\n\nThank you! Your payment is confirmed.",
        _section("YOUR ORDER", _items_text(order)),
        _section("PAYMENT", _payment_block(order, "order")),
        _section("DELIVERY", f"Delivery area: {order.area}" if order.area else ""),
        "We'll email you when it ships.",
        f"Track your order any time:\n{url}",
        _contact_line(),
    )
    _send(
        f"Order #{order.id} confirmed",
        body,
        order.email,
        cta=("Track my order", url),
        reply_to=_reply_to(),
    )
from django.core import signing

from .models import Order

SALT = "smiles-culture.order-access"


def make_order_token(order) -> str:
    """Unforgeable ticket for one order."""
    return signing.dumps(order.pk, salt=SALT)


def order_pk_from_token(token):
    """Order pk for a valid token, else None. Never raises."""
    if not isinstance(token, str) or not token:
        return None
    try:
        return int(signing.loads(token, salt=SALT))
    except (signing.BadSignature, ValueError, TypeError):
        return None


def get_order_by_token(token, queryset=None):
    pk = order_pk_from_token(token)
    if pk is None:
        return None
    qs = queryset if queryset is not None else Order.objects.all()
    return qs.filter(pk=pk).first()
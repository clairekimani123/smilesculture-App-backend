from decimal import Decimal

from django.db import transaction
from django.http import Http404
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from store.models import Product
from .models import Order, CartItem
from .serializers import (
    OrderSerializer, OrderCreateSerializer, CartItemSerializer,
)
from .tokens import get_order_by_token, order_pk_from_token
from .services import ensure_payment_terms


class CartItemListCreateView(generics.ListCreateAPIView):
    queryset = CartItem.objects.all()
    serializer_class = CartItemSerializer
    permission_classes = [permissions.AllowAny]


class OrderCreateView(APIView):
    """POST /api/orders/: create an order. There is deliberately no public GET."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        """Prices and the flow (made-to-order vs in-stock) come from OUR database."""
        s = OrderCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data

        try:
            wanted = [(int(r["product"]), int(r["quantity"])) for r in data["items"]]
        except (KeyError, TypeError, ValueError):
            return Response(
                {"detail": "Each item needs a product id and a quantity."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if any(qty < 1 for _, qty in wanted):
            return Response(
                {"detail": "Quantity must be at least 1."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        products = Product.objects.in_bulk([pid for pid, _ in wanted])
        if len(products) != len({pid for pid, _ in wanted}):
            return Response(
                {"detail": "One or more products don't exist."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Same rule as the "Make to Order" button: stock is 0 for everything ordered.
        # A mixed order still pays in full, and the payment step flags any shortfall.
        made_to_order = all(products[pid].stock == 0 for pid, _ in wanted)

        with transaction.atomic():
            total = sum((products[pid].price * qty for pid, qty in wanted), Decimal("0"))
            order = Order.objects.create(
                name=data.get("name", ""),
                phone=data["phone"],
                email=data.get("email", ""),
                area=data.get("area", ""),
                total=total,
                status=(
                    Order.Status.AWAITING_DEPOSIT if made_to_order else Order.Status.PENDING
                ),
                has_out_of_stock=made_to_order,
            )
            for pid, qty in wanted:
                order.items.create(
                    product=products[pid],
                    quantity=qty,
                    unit_price=products[pid].price,
                    was_out_of_stock_at_purchase=made_to_order,
                )
            if made_to_order:
                ensure_payment_terms(order, "deposit")   # saves deposit + balance now

        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)

class OrderDetailView(APIView):
    """GET /api/orders/<token>/: you need the ticket, not just a number."""
    permission_classes = [permissions.AllowAny]

    def get(self, request, token):
        order = get_order_by_token(
            token, Order.objects.prefetch_related("items__product")
        )
        if order is None:
            raise Http404  # bad ticket and missing order look identical, on purpose
        return Response(OrderSerializer(order).data)


class OrderLookupView(APIView):
    """POST /api/orders/lookup/ {"tokens": [...]}: the 'My Orders' list."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        tokens = request.data.get("tokens", [])
        if not isinstance(tokens, list):
            return Response(
                {"detail": "tokens must be a list."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pks = {pk for pk in map(order_pk_from_token, tokens[:50]) if pk is not None}
        qs = (
            Order.objects.filter(pk__in=pks)
            .prefetch_related("items__product")
            .order_by("-created_at")
        )
        return Response(OrderSerializer(qs, many=True).data)
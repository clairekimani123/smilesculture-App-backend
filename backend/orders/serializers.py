from rest_framework import serializers
from .models import Order, OrderItem, CartItem
from .tokens import make_order_token


class CartItemSerializer(serializers.ModelSerializer):
    product_name  = serializers.CharField(source="product.name", read_only=True)
    product_price = serializers.DecimalField(
        source="product.price", max_digits=10, decimal_places=2, read_only=True,
    )

    class Meta:
        model = CartItem
        fields = ("id", "product", "product_name", "product_price", "quantity")


class OrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_image = serializers.SerializerMethodField()

    def get_product_image(self, obj):
        image = obj.product.image
        if not image:
            return None
        url = str(image) if str(image).startswith("http") else image.url
        # Ask Cloudinary for a small, optimised thumbnail instead of the full photo
        if "res.cloudinary.com" in url and "/upload/" in url:
            url = url.replace("/upload/", "/upload/w_480,h_600,c_fill,q_auto,f_auto/", 1)
        return url

    class Meta:
        model = OrderItem
        fields = (
            "id", "product", "product_name", "product_image",
            "quantity", "unit_price", "line_total",
            "was_out_of_stock_at_purchase",
        )


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    token = serializers.SerializerMethodField()

    def get_token(self, obj):
        return make_order_token(obj)

    class Meta:
        model = Order
        fields = (
            "id", "token", "name", "phone", "email", "area", "total", "status",
            "has_out_of_stock", "estimated_days", "target_completion_date",
            "owner_note_to_customer",
            "deposit_amount", "deposit_paid_at",
            "balance_amount", "balance_paid_at",
            "items", "created_at", "updated_at",
        )
        read_only_fields = fields

class OrderCreateSerializer(serializers.Serializer):
    """Input for POST /api/orders/ — creates the order + items in one call."""
    name    = serializers.CharField(required=False, allow_blank=True, default="")
    phone   = serializers.CharField()
    email   = serializers.EmailField(required=False, allow_blank=True, default="")
    area    = serializers.CharField(required=False, allow_blank=True, default="")
    total   = serializers.DecimalField(max_digits=12, decimal_places=2)
    items   = serializers.ListField(child=serializers.DictField(), allow_empty=False)
    # items: [{"product": 1, "quantity": 2, "unit_price": "1500.00"}, ...]
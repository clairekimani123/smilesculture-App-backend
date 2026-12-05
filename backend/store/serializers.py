from rest_framework import serializers
from .models import Product


class ProductSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    def get_image_url(self, obj):
        if not obj.image:
            return None

        name = str(obj.image)  # e.g. "products/bi8lcz0ijwraapmkhzuf"

        # Already a full URL: return as-is
        if name.startswith('http'):
            return name

        # Let the active storage backend build the correct address
        url = obj.image.url

        # Local-storage fallback: turn "/media/..." into a full URL
        request = self.context.get('request')
        if request and url.startswith('/'):
            return request.build_absolute_uri(url)

        return url

    class Meta:
        model = Product
        fields = [
            'id',
            'name',
            'price',
            'description',
            'category',
            'stock',
            'created_at',
            'image_url',
        ]
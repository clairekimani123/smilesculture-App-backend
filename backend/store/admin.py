from django.contrib import admin
from django.utils.html import format_html
from .models import Product


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("id", "thumb", "name", "price", "stock", "category")
    list_display_links = ("id", "thumb")   # clickable columns
    list_editable = ("name", "price", "stock", "category")
    list_per_page = 50

    @admin.display(description="Image")
    def thumb(self, obj):
        if not obj.image:
            return "-"
        return format_html(
            '<img src="{}" style="height:70px;border-radius:6px;" />',
            obj.image.url,
        )
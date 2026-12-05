from django.urls import path
from .views import (
    CartItemListCreateView, OrderCreateView, OrderDetailView, OrderLookupView,
)

urlpatterns = [
    path("cart/", CartItemListCreateView.as_view(), name="cart"),  # delete if your React app doesn't use it
    path("orders/", OrderCreateView.as_view(), name="orders"),
    path("orders/lookup/", OrderLookupView.as_view(), name="order-lookup"),   # must stay ABOVE the token route
    path("orders/<str:token>/", OrderDetailView.as_view(), name="order-detail"),
]
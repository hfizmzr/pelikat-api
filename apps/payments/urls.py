from django.urls import path, re_path

from . import views

urlpatterns = [
    path('create', views.create_payment_view),
    re_path(r'^webhook/hitpay/?$', views.hitpay_webhook_view),
    path('status', views.payment_status_view),
    path('refund', views.refund_view),
    path('cancel', views.cancel_payment_view),
]

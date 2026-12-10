from django.urls import path

from . import views

urlpatterns = [
    path("encrypt", views.encrypt_view, name="documents_encrypt"),
    path("encrypt-ic", views.encrypt_ic_view, name="documents_encrypt_ic"),
    path("encrypt-bank", views.encrypt_bank_view, name="documents_encrypt_bank"),
    path("delete",  views.delete_view,  name="documents_delete"),
]

from django.urls import path

from . import views

urlpatterns = [
    path("encrypt", views.encrypt_view, name="documents_encrypt"),
    path("encrypt-ic", views.encrypt_ic_view, name="documents_encrypt_ic"),
    path("encrypt-bank", views.encrypt_bank_view, name="documents_encrypt_bank"),
    path("decrypt-bank", views.decrypt_bank_view, name="documents_decrypt_bank"),
    path("delete",  views.delete_view,  name="documents_delete"),
    path("repc-proof/encrypt", views.repc_proof_encrypt_view, name="documents_repc_proof_encrypt"),
    path("repc-proof/view", views.repc_proof_view_view, name="documents_repc_proof_view"),
    path("repc-proof/delete", views.repc_proof_delete_view, name="documents_repc_proof_delete"),
]

"""DRF view tests for payment endpoint validation and delegation."""
from unittest.mock import patch

import pytest


@pytest.mark.reliability
class TestPaymentViewsValidation:
    """UC11 / UC16 / NFR05: payment endpoint validation errors and delegation."""

    def test_create_payment_missing_base_fields(self, api_client, internal_api_key):
        resp = api_client.post(
            '/payments/create',
            data={'order_type': 'registration', 'amount': '50.00'},
            content_type='application/json',
            **internal_api_key,
        )
        assert resp.status_code == 400
        assert 'email' in resp.json()['error']
        assert 'name' in resp.json()['error']

    def test_create_payment_requires_registration_id_for_registration(self, api_client, internal_api_key):
        resp = api_client.post(
            '/payments/create',
            data={
                'order_type': 'registration',
                'amount': '50.00',
                'email': 'a@example.com',
                'name': 'Aina',
            },
            content_type='application/json',
            **internal_api_key,
        )
        assert resp.status_code == 400
        assert resp.json() == {'error': 'registration_id is required'}

    def test_create_payment_requires_merch_checkout_id_for_merch_checkout(self, api_client, internal_api_key):
        resp = api_client.post(
            '/payments/create',
            data={
                'order_type': 'merch_checkout',
                'amount': '80.00',
                'email': 'a@example.com',
                'name': 'Aina',
            },
            content_type='application/json',
            **internal_api_key,
        )
        assert resp.status_code == 400
        assert resp.json() == {'error': 'merch_checkout_id is required'}

    def test_payment_status_requires_reference_number(self, api_client, internal_api_key):
        resp = api_client.get('/payments/status', **internal_api_key)
        assert resp.status_code == 400
        assert resp.json() == {'error': 'reference_number is required'}

    def test_refund_requires_provider_request_id_and_forwards_amount(self, api_client, internal_api_key):
        bad = api_client.post(
            '/payments/refund',
            data={},
            content_type='application/json',
            **internal_api_key,
        )
        assert bad.status_code == 400
        assert bad.json() == {'error': 'provider_request_id is required'}

        with patch('apps.payments.views.services.refund_payment', return_value=(200, {'status': 'refunded'})) as mock_refund:
            ok = api_client.post(
                '/payments/refund',
                data={'provider_request_id': 'hp-123', 'amount': '25.00'},
                content_type='application/json',
                **internal_api_key,
            )
        assert ok.status_code == 200
        assert ok.json() == {'status': 'refunded'}
        mock_refund.assert_called_once_with('hp-123', '25.00', actor_id=None)

        with patch('apps.payments.views.services.refund_payment', return_value=(200, {'status': 'refunded'})) as mock_refund:
            with_actor = api_client.post(
                '/payments/refund',
                data={'provider_request_id': 'hp-123', 'actor_id': 'user-1'},
                content_type='application/json',
                **internal_api_key,
            )
        assert with_actor.status_code == 200
        mock_refund.assert_called_once_with('hp-123', None, actor_id='user-1')

    def test_cancel_requires_fields_and_delegates(self, api_client, internal_api_key):
        bad = api_client.post(
            '/payments/cancel',
            data={'order_type': 'merch_checkout'},
            content_type='application/json',
            **internal_api_key,
        )
        assert bad.status_code == 400
        assert bad.json() == {'error': 'order_type and target_id are required'}

        with patch('apps.payments.views.services.cancel_pending_payments', return_value=(200, {'cancelled': 1})) as mock_cancel:
            ok = api_client.post(
                '/payments/cancel',
                data={'order_type': 'merch_checkout', 'target_id': 'chk-1'},
                content_type='application/json',
                **internal_api_key,
            )
        assert ok.status_code == 200
        assert ok.json() == {'cancelled': 1}
        mock_cancel.assert_called_once_with('merch_checkout', 'chk-1')

"""Track 2 verification: HitPay charges exact listed price centrally (no fee/tax surcharge)."""
from unittest.mock import MagicMock, patch

import pytest


def _table(data=None):
    t = MagicMock()
    t.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=data if data is not None else []
    )
    t.select.return_value.eq.return_value.execute.return_value = MagicMock(
        data=data if data is not None else []
    )
    t.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
    return t


@pytest.mark.reliability
class TestCentralListedPriceCharging:
    def test_merch_charges_exact_listed_item_total_without_surcharge(self, api_client):
        items = _table([
            {'quantity': 2, 'unit_price': '45.00'},
            {'quantity': 1, 'unit_price': '19.50'},
        ])
        payments = _table()
        sb = MagicMock()
        sb.table.side_effect = lambda name: {
            'merch_order_items': items,
            'payments': payments,
        }.get(name, _table())
        sb.rpc.return_value.execute.return_value = MagicMock(
            data=[{'provider_request_id': 'pending:merch-1', 'is_reservation': True}]
        )

        payload = {
            'order_type': 'merch',
            'merch_order_id': 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
            'runner_id': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
            'amount': '999.00',
            'email': 'runner@example.com',
            'name': 'Runner One',
            'purpose': 'Merch order',
            'redirect_url': 'https://web.example.com/runner/merch/orders/x',
        }

        with patch('apps.payments.services.get_sb', return_value=sb), \
             patch('apps.payments.services.create_payment_request',
                   return_value={'id': 'pr-m1', 'url': 'https://x', 'status': 'pending'}) as mock_create:
            response = api_client.post(
                '/payments/create',
                data=payload,
                content_type='application/json',
                HTTP_X_INTERNAL_KEY='test-internal-api-key-12345',
            )

        assert response.status_code == 201
        assert mock_create.call_args.args[0]['amount'] == '109.50'
        assert sb.rpc.call_args.args[1]['p_amount'] == '109.50'

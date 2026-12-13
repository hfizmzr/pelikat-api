"""Covers: FR-70, FR-71, NFR10 — Track 3 merch checkout payments (UC16).
Layers: endpoint + service tests, HitPay + Supabase mocked.

098 pays a whole runner merch checkout (one HitPay request) that the
database splits into one order per organizer. Django must price it
server-side (items + each order's flat delivery fee, cancelled orders
excluded), claim the slot on the checkout id, reference the checkout in
the HitPay request, and finalize it through merch_confirm_checkout.
"""
from unittest.mock import MagicMock, patch

import pytest

from apps.payments import services

CHECKOUT_ID = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
RUNNER_ID = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'


def _auth():
    return {'HTTP_X_INTERNAL_KEY': 'test-internal-api-key-12345'}


def _payload(**overrides):
    return {
        'order_type': 'merch_checkout',
        'merch_checkout_id': CHECKOUT_ID,
        'runner_id': RUNNER_ID,
        'amount': '1.00',  # never trusted
        'email': 'runner@example.com',
        'name': 'Runner One',
        'purpose': 'Pelikat merch checkout PC-000001',
        'redirect_url': 'https://web.example.com/runner/merch/checkouts/x',
        **overrides,
    }


def _orders_table(rows):
    t = MagicMock()
    t.select.return_value.eq.return_value.execute.return_value = MagicMock(data=rows)
    return t


def _items_table(rows):
    t = MagicMock()
    t.select.return_value.in_.return_value.execute.return_value = MagicMock(data=rows)
    return t


def _payments_table():
    t = MagicMock()
    t.select.return_value.eq.return_value.limit.return_value.execute.return_value = \
        MagicMock(data=[])
    t.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
    return t


def _sb(orders, items, payments=None):
    payments = payments or _payments_table()
    tables = {
        'merch_orders': _orders_table(orders),
        'merch_order_items': _items_table(items),
        'payments': payments,
    }
    sb = MagicMock()
    sb.table.side_effect = lambda name: tables.get(name, MagicMock())
    sb.rpc.return_value.execute.return_value = MagicMock(
        data=[{'provider_request_id': 'pending:chk-1', 'is_reservation': True}])
    return sb, tables


ORDERS = [
    {'id': 'o-pickup', 'delivery_fee': '0.00', 'status': 'pending'},
    {'id': 'o-del-a', 'delivery_fee': '8.00', 'status': 'pending'},
    {'id': 'o-del-b', 'delivery_fee': '6.00', 'status': 'pending'},
]
ITEMS = [
    {'quantity': 1, 'unit_price': '50.00'},   # pickup tee
    {'quantity': 2, 'unit_price': '20.00'},   # cap, delivered
    {'quantity': 1, 'unit_price': '30.00'},   # tote, delivered
    {'quantity': 1, 'unit_price': '40.00'},   # org B bottle
]


@pytest.mark.reliability
class TestMerchCheckoutCreate:
    def test_amount_is_items_plus_delivery_fees(self, api_client):
        """50 + 40 + 30 + 40 items + 8 + 6 delivery = 174.00; the caller's
        amount is ignored and the checkout id drives claim + reference."""
        sb, _ = _sb(ORDERS, ITEMS)
        with patch('apps.payments.services.get_sb', return_value=sb), \
             patch('apps.payments.services.create_payment_request',
                   return_value={'id': 'pr-chk', 'url': 'https://pay',
                                 'status': 'pending'}) as mock_create:
            response = api_client.post('/payments/create', data=_payload(),
                                       content_type='application/json', **_auth())

        assert response.status_code == 201
        payload = mock_create.call_args.args[0]
        assert payload['amount'] == '174.00'
        assert payload['reference_number'] == CHECKOUT_ID
        assert payload[services.SENTINEL_METADATA_KEY] == f'merch_checkout:{CHECKOUT_ID}'

        name, params = sb.rpc.call_args.args
        assert name == 'claim_payment_slot'
        assert params['p_order_type'] == 'merch_checkout'
        assert params['p_merch_checkout_id'] == CHECKOUT_ID
        assert params['p_merch_order_id'] is None
        assert params['p_amount'] == '174.00'

    def test_cancelled_orders_are_not_charged(self, api_client):
        orders = [dict(ORDERS[0]), {**ORDERS[1], 'status': 'cancelled'}]
        sb, tables = _sb(orders, [{'quantity': 1, 'unit_price': '50.00'}])
        with patch('apps.payments.services.get_sb', return_value=sb), \
             patch('apps.payments.services.create_payment_request',
                   return_value={'id': 'pr-chk', 'url': 'https://pay',
                                 'status': 'pending'}) as mock_create:
            response = api_client.post('/payments/create', data=_payload(),
                                       content_type='application/json', **_auth())
        assert response.status_code == 201
        assert mock_create.call_args.args[0]['amount'] == '50.00'
        tables['merch_order_items'].select.return_value.in_.assert_called_once_with(
            'order_id', ['o-pickup'])

    def test_checkout_with_no_live_orders_is_rejected(self, api_client):
        sb, _ = _sb([{**ORDERS[0], 'status': 'cancelled'}], [])
        with patch('apps.payments.services.get_sb', return_value=sb), \
             patch('apps.payments.services.create_payment_request') as mock_create:
            response = api_client.post('/payments/create', data=_payload(),
                                       content_type='application/json', **_auth())
        assert response.status_code == 422
        assert response.json()['error'] == 'Invalid amount'
        mock_create.assert_not_called()
        sb.rpc.assert_not_called()

    def test_checkout_id_is_required(self, api_client):
        payload = _payload()
        del payload['merch_checkout_id']
        response = api_client.post('/payments/create', data=payload,
                                   content_type='application/json', **_auth())
        assert response.status_code == 400
        assert response.json()['error'] == 'merch_checkout_id is required'

    def test_delivery_fee_sum_has_no_float_drift(self):
        sb, _ = _sb(
            [{'id': 'o1', 'delivery_fee': '0.10', 'status': 'pending'},
             {'id': 'o2', 'delivery_fee': '0.20', 'status': 'pending'}],
            [{'quantity': 3, 'unit_price': '0.10'}])
        amount = services._server_amount(sb, 'merch_checkout', None, None, CHECKOUT_ID)
        assert f'{amount:.2f}' == '0.60'


@pytest.mark.reliability
class TestMerchCheckoutFinalize:
    def _sb_with_row(self, row):
        payments = MagicMock()
        payments.select.return_value.eq.return_value.limit.return_value.execute \
            .return_value = MagicMock(data=[row] if row else [])
        sb = MagicMock()
        sb.table.side_effect = lambda name: payments if name == 'payments' else MagicMock()
        return sb

    def test_checkout_row_calls_merch_confirm_checkout(self):
        sb = self._sb_with_row({'order_type': 'merch_checkout',
                                'merch_order_id': None,
                                'merch_checkout_id': CHECKOUT_ID})
        services._finalize_merch_order(sb, 'pr-chk')
        sb.rpc.assert_called_once_with('merch_confirm_checkout', {
            'p_checkout_id': CHECKOUT_ID,
            'p_payment_ref': 'pr-chk',
            'p_payment_method': None,
        })

    def test_legacy_merch_row_still_calls_merch_confirm_payment(self):
        sb = self._sb_with_row({'order_type': 'merch',
                                'merch_order_id': 'mo-1',
                                'merch_checkout_id': None})
        services._finalize_merch_order(sb, 'pr-legacy')
        sb.rpc.assert_called_once_with('merch_confirm_payment', {
            'p_order_id': 'mo-1',
            'p_payment_ref': 'pr-legacy',
            'p_payment_method': None,
        })

    def test_registration_row_is_a_no_op(self):
        sb = self._sb_with_row({'order_type': 'registration',
                                'merch_order_id': None,
                                'merch_checkout_id': None})
        services._finalize_merch_order(sb, 'pr-reg')
        sb.rpc.assert_not_called()

    def test_missing_row_is_a_no_op(self):
        sb = self._sb_with_row(None)
        services._finalize_merch_order(sb, 'pr-none')
        sb.rpc.assert_not_called()

    def test_confirm_failure_never_raises(self):
        """A cancelled checkout makes merch_confirm_checkout raise; the
        webhook must still finish (best-effort finalize)."""
        sb = self._sb_with_row({'order_type': 'merch_checkout',
                                'merch_order_id': None,
                                'merch_checkout_id': CHECKOUT_ID})
        sb.rpc.return_value.execute.side_effect = RuntimeError('Checkout is cancelled')
        services._finalize_merch_order(sb, 'pr-chk')  # no exception


@pytest.mark.reliability
class TestMerchCheckoutStatus:
    def test_status_lookup_matches_checkout_and_skips_child_rows(self, api_client):
        payments = MagicMock()
        chain = payments.select.return_value.or_.return_value.is_.return_value \
            .order.return_value.limit.return_value
        chain.execute.return_value = MagicMock(data=[{
            'status': 'completed', 'payment_rail': 'fpx',
            'provider_request_id': 'pr-chk'}])
        finalize_rows = payments.select.return_value.eq.return_value.limit.return_value
        finalize_rows.execute.return_value = MagicMock(data=[{
            'order_type': 'merch_checkout', 'merch_order_id': None,
            'merch_checkout_id': CHECKOUT_ID}])
        sb = MagicMock()
        sb.table.side_effect = lambda name: payments

        with patch('apps.payments.services.get_sb', return_value=sb):
            response = api_client.get(
                f'/payments/status?reference_number={CHECKOUT_ID}', **_auth())

        assert response.status_code == 200
        assert response.json()['status'] == 'completed'
        or_filter = payments.select.return_value.or_.call_args.args[0]
        assert f'merch_checkout_id.eq.{CHECKOUT_ID}' in or_filter
        payments.select.return_value.or_.return_value.is_.assert_called_once_with(
            'parent_payment_id', 'null')
        # completed checkout → idempotent finalize retry
        sb.rpc.assert_called_once()
        assert sb.rpc.call_args.args[0] == 'merch_confirm_checkout'


@pytest.mark.reliability
class TestMerchCheckoutSentinelScope:
    def test_split_target_uses_checkout_column(self):
        assert services._split_target(None, None, None, CHECKOUT_ID) == \
            ('merch_checkout_id', CHECKOUT_ID)

    def test_split_target_keeps_registration_first(self):
        assert services._split_target('reg-1', None, 'org-1', CHECKOUT_ID) == \
            ('registration_id', 'reg-1')

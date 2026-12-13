"""Covers: FR-78, NFR10 — Track 5 HD photo unlock payments (UC13).
Layers: endpoint + service tests, HitPay + Supabase mocked.

A photo unlock pays for one photo_purchases row (migration 100). Django
must price it from the stored purchase amount (never the caller's), refuse
expired or non-pending purchases, claim the slot on the purchase id with no
organizer (confirm_payment sets the organizer from the purchase), and find
the payment again by purchase id for the status poll.
"""
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from apps.payments import services

PURCHASE_ID = 'dddddddd-dddd-dddd-dddd-dddddddddddd'
RUNNER_ID = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
ORG_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'


def _auth():
    return {'HTTP_X_INTERNAL_KEY': 'test-internal-api-key-12345'}


def _payload(**overrides):
    return {
        'order_type': 'photo_unlock',
        'photo_purchase_id': PURCHASE_ID,
        'runner_id': RUNNER_ID,
        'organizer_id': ORG_ID,      # must be ignored
        'registration_id': 'should-be-ignored',
        'amount': '1.00',            # never trusted
        'email': 'runner@example.com',
        'name': 'Runner One',
        'purpose': 'HD photos PP-000001',
        'redirect_url': 'https://web.example.com/runner/events/e/gallery?purchase=x',
        **overrides,
    }


def _purchase(status='pending', amount='12.00', expires_in=timedelta(minutes=20)):
    return {'amount': amount, 'status': status,
            'expires_at': (datetime.now(UTC) + expires_in).isoformat()}


def _sb(purchase_rows):
    purchases = MagicMock()
    purchases.select.return_value.eq.return_value.limit.return_value.execute.return_value = \
        MagicMock(data=purchase_rows)
    payments = MagicMock()
    payments.select.return_value.eq.return_value.limit.return_value.execute.return_value = \
        MagicMock(data=[])
    payments.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
    tables = {'photo_purchases': purchases, 'payments': payments}
    sb = MagicMock()
    sb.table.side_effect = lambda name: tables.get(name, MagicMock())
    sb.rpc.return_value.execute.return_value = MagicMock(
        data=[{'provider_request_id': 'pending:pp-1', 'is_reservation': True}])
    return sb


@pytest.mark.reliability
class TestPhotoUnlockCreate:
    def test_amount_comes_from_the_purchase_and_purchase_is_the_target(self, api_client):
        sb = _sb([_purchase()])
        with patch('apps.payments.services.get_sb', return_value=sb), \
             patch('apps.payments.services.create_payment_request',
                   return_value={'id': 'pr-photo', 'url': 'https://pay', 'status': 'pending'}) as create:
            response = api_client.post('/payments/create', data=_payload(),
                                       content_type='application/json', **_auth())

        assert response.status_code == 201
        payload = create.call_args.args[0]
        assert payload['amount'] == '12.00'
        assert payload['reference_number'] == PURCHASE_ID
        assert payload[services.SENTINEL_METADATA_KEY] == f'photo_unlock:{PURCHASE_ID}'

        name, params = sb.rpc.call_args.args
        assert name == 'claim_payment_slot'
        assert params['p_order_type'] == 'photo_unlock'
        assert params['p_photo_purchase_id'] == PURCHASE_ID
        # organizer comes from the purchase inside confirm_payment, never the caller
        assert params['p_organizer_id'] is None
        assert params['p_registration_id'] is None

    @pytest.mark.parametrize('rows', [
        [],
        [_purchase(status='paid')],
        [_purchase(status='cancelled')],
        [_purchase(expires_in=timedelta(minutes=-1))],
        [{'amount': '12.00', 'status': 'pending', 'expires_at': 'not-a-date'}],
    ])
    def test_missing_paid_cancelled_or_expired_purchase_is_422(self, api_client, rows):
        sb = _sb(rows)
        with patch('apps.payments.services.get_sb', return_value=sb), \
             patch('apps.payments.services.create_payment_request') as create:
            response = api_client.post('/payments/create', data=_payload(),
                                       content_type='application/json', **_auth())

        assert response.status_code == 422
        create.assert_not_called()
        sb.rpc.assert_not_called()

    def test_purchase_id_is_required(self, api_client):
        with patch('apps.payments.services.get_sb') as get_sb:
            response = api_client.post('/payments/create', data=_payload(photo_purchase_id=None),
                                       content_type='application/json', **_auth())
        assert response.status_code == 422
        get_sb.assert_not_called()

    def test_naive_expiry_timestamp_is_treated_as_utc(self):
        naive = (datetime.now(UTC) + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
        sb = _sb([{'amount': '5.00', 'status': 'pending', 'expires_at': naive}])
        assert services._server_amount(sb, 'photo_unlock', None, None, None, PURCHASE_ID) == 5.0

    def test_other_order_types_ignore_a_stray_purchase_id(self):
        sb = MagicMock()
        sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = \
            MagicMock(data=[])
        assert services._server_amount(sb, 'registration', None, None, None, PURCHASE_ID) is None


def test_split_target_prefers_the_purchase_over_organizer():
    assert services._split_target(None, None, ORG_ID, None, PURCHASE_ID) == ('photo_purchase_id', PURCHASE_ID)


def test_status_lookup_matches_purchase_id():
    sb = MagicMock()
    chain = sb.table.return_value.select.return_value.or_.return_value.is_.return_value
    chain.order.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[{'status': 'completed', 'payment_rail': 'fpx', 'provider_request_id': 'pr-1'}])
    with patch('apps.payments.services.get_sb', return_value=sb):
        status, body = services.get_payment_status(PURCHASE_ID)

    assert status == 200
    assert body['status'] == 'completed'
    or_filter = sb.table.return_value.select.return_value.or_.call_args.args[0]
    assert f'photo_purchase_id.eq.{PURCHASE_ID}' in or_filter

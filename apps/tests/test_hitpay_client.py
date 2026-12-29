"""Unit tests for the HitPay REST client (`apps.payments.hitpay`).

Covers: HitPayError, _headers, _raise (2xx, JSON with/without fields, non-JSON),
create_payment_request, get_payment_request, list_payment_requests (list, data,
payment_requests, non-list fallback, unknown dict, non-collection),
delete_payment_request (2xx JSON, 2xx empty, 4xx/5xx swallowed as None), and
create_refund.
"""

from unittest.mock import patch

import httpx
import pytest

from apps.payments import hitpay

API_URL = 'https://api.sandbox.hit-pay.com/v1'
API_KEY = 'test-hitpay-key'


def _response(status: int, *, json_body=None, content: bytes | None = None) -> httpx.Response:
    if content is not None:
        return httpx.Response(status, content=content)
    if json_body is not None:
        return httpx.Response(status, json=json_body)
    return httpx.Response(status, content=b'')


class TestHitPayErrorAndHelpers:
    def test_error_defaults_and_attributes(self):
        err = hitpay.HitPayError('Bad request')
        assert str(err) == 'Bad request'
        assert err.message == 'Bad request'
        assert err.errors == {}
        assert err.status is None

    def test_error_preserves_errors_and_status(self):
        err = hitpay.HitPayError('Validation failed', errors={'amount': ['invalid']}, status=422)
        assert err.message == 'Validation failed'
        assert err.errors == {'amount': ['invalid']}
        assert err.status == 422

    def test_headers_uses_settings_api_key(self, settings):
        settings.HITPAY_API_KEY = 'secret-live-key'
        assert hitpay._headers() == {'X-BUSINESS-API-KEY': 'secret-live-key'}

    @pytest.mark.parametrize('status', [200, 201, 204, 302, 399])
    def test_raise_allows_non_error_statuses(self, status):
        hitpay._raise(_response(status))

    def test_raise_with_json_message_and_errors(self):
        resp = _response(
            422,
            json_body={'message': 'Amount too low', 'errors': {'amount': ['min 1.00']}},
        )
        with pytest.raises(hitpay.HitPayError) as exc_info:
            hitpay._raise(resp)

        assert exc_info.value.message == 'Amount too low'
        assert exc_info.value.errors == {'amount': ['min 1.00']}
        assert exc_info.value.status == 422

    def test_raise_with_json_missing_message_and_errors(self):
        resp = _response(400, json_body={'detail': 'other'})
        with pytest.raises(hitpay.HitPayError) as exc_info:
            hitpay._raise(resp)

        assert exc_info.value.message == 'HitPay returned 400'
        assert exc_info.value.errors == {}
        assert exc_info.value.status == 400

    def test_raise_with_non_json_body(self):
        resp = _response(502, content=b'<html>Bad Gateway</html>')
        with pytest.raises(hitpay.HitPayError) as exc_info:
            hitpay._raise(resp)

        assert exc_info.value.message == 'HitPay returned 502'
        assert exc_info.value.errors == {}
        assert exc_info.value.status == 502


class TestCreateAndGetPaymentRequest:
    def test_create_payment_request_posts_form_data(self):
        payload = {'amount': '50.00', 'currency': 'MYR', 'reference_number': 'ref-1'}
        expected = {'id': 'pr-123', 'url': 'https://pay.hit-pay.com/pr-123'}
        with patch('apps.payments.hitpay.httpx.post', return_value=_response(201, json_body=expected)) as mock_post:
            result = hitpay.create_payment_request(payload)

        assert result == expected
        mock_post.assert_called_once_with(
            f'{API_URL}/payment-requests',
            data=payload,
            headers={'X-BUSINESS-API-KEY': API_KEY},
            timeout=20,
        )

    def test_create_payment_request_raises_on_error(self):
        resp = _response(422, json_body={'message': 'Invalid currency'})
        with (
            patch('apps.payments.hitpay.httpx.post', return_value=resp),
            pytest.raises(hitpay.HitPayError, match='Invalid currency') as exc_info,
        ):
            hitpay.create_payment_request({'amount': '10.00'})
        assert exc_info.value.status == 422

    def test_get_payment_request_returns_json(self):
        expected = {'id': 'pr-123', 'status': 'completed'}
        with patch('apps.payments.hitpay.httpx.get', return_value=_response(200, json_body=expected)) as mock_get:
            result = hitpay.get_payment_request('pr-123')

        assert result == expected
        mock_get.assert_called_once_with(
            f'{API_URL}/payment-requests/pr-123',
            headers={'X-BUSINESS-API-KEY': API_KEY},
            timeout=20,
        )

    def test_get_payment_request_raises_on_404(self):
        resp = _response(404, json_body={'message': 'Not found'})
        with (
            patch('apps.payments.hitpay.httpx.get', return_value=resp),
            pytest.raises(hitpay.HitPayError, match='Not found') as exc_info,
        ):
            hitpay.get_payment_request('missing')
        assert exc_info.value.status == 404


class TestListPaymentRequests:
    @pytest.mark.parametrize(
        'body, expected',
        [
            ([{'id': 'pr-1'}, {'id': 'pr-2'}], [{'id': 'pr-1'}, {'id': 'pr-2'}]),
            ({'data': [{'id': 'pr-data'}]}, [{'id': 'pr-data'}]),
            ({'payment_requests': [{'id': 'pr-nested'}]}, [{'id': 'pr-nested'}]),
            ({'data': 'not-a-list', 'payment_requests': [{'id': 'pr-fallback'}]}, [{'id': 'pr-fallback'}]),
            ({'unknown_key': [{'id': 'ignored'}], 'meta': {}}, []),
            ({}, []),
            ('unexpected-string', []),
        ],
    )
    def test_list_payment_requests_response_shapes(self, body, expected):
        params = {'search': 'runner@example.com', 'metadata[reg_id]': 'reg-1'}
        with patch('apps.payments.hitpay.httpx.get', return_value=_response(200, json_body=body)) as mock_get:
            result = hitpay.list_payment_requests(params)

        assert result == expected
        mock_get.assert_called_once_with(
            f'{API_URL}/payment-requests',
            params=params,
            headers={'X-BUSINESS-API-KEY': API_KEY},
            timeout=20,
        )

    def test_list_payment_requests_raises_on_error(self):
        resp = _response(500, content=b'Internal Server Error')
        with (
            patch('apps.payments.hitpay.httpx.get', return_value=resp),
            pytest.raises(hitpay.HitPayError, match='HitPay returned 500') as exc_info,
        ):
            hitpay.list_payment_requests({'search': 'abc'})
        assert exc_info.value.status == 500


class TestDeletePaymentRequest:
    def test_delete_returns_json_on_2xx_with_body(self):
        expected = {'success': True}
        with patch('apps.payments.hitpay.httpx.delete', return_value=_response(200, json_body=expected)) as mock_delete:
            result = hitpay.delete_payment_request('pr-123')

        assert result == expected
        mock_delete.assert_called_once_with(
            f'{API_URL}/payment-requests/pr-123',
            headers={'X-BUSINESS-API-KEY': API_KEY},
            timeout=20,
        )

    def test_delete_returns_none_on_2xx_empty_content(self):
        with patch('apps.payments.hitpay.httpx.delete', return_value=_response(204, content=b'')):
            assert hitpay.delete_payment_request('pr-123') is None

    @pytest.mark.parametrize(
        'resp',
        [
            _response(404, json_body={'message': 'Unknown PR'}),
            _response(409, json_body={'message': 'Already completed'}),
            _response(500, content=b'boom'),
        ],
    )
    def test_delete_returns_none_on_error_status(self, resp):
        with patch('apps.payments.hitpay.httpx.delete', return_value=resp):
            assert hitpay.delete_payment_request('pr-123') is None

    def test_delete_raise_on_error_returns_json_or_deleted_marker(self):
        with patch('apps.payments.hitpay.httpx.delete', return_value=_response(200, json_body={'success': True})):
            assert hitpay.delete_payment_request('pr-123', raise_on_error=True) == {'success': True}
        with patch('apps.payments.hitpay.httpx.delete', return_value=_response(204, content=b'')):
            assert hitpay.delete_payment_request('pr-123', raise_on_error=True) == {'deleted': True}

    def test_delete_raise_on_error_raises_on_409(self):
        with (
            patch('apps.payments.hitpay.httpx.delete', return_value=_response(409, json_body={'message': 'Already completed'})),
            pytest.raises(hitpay.HitPayError) as exc_info,
        ):
            hitpay.delete_payment_request('pr-123', raise_on_error=True)
        assert exc_info.value.status == 409


class TestCreateRefund:
    def test_create_refund_posts_payment_id_and_amount(self):
        expected = {'id': 'ref-1', 'status': 'succeeded'}
        with patch('apps.payments.hitpay.httpx.post', return_value=_response(201, json_body=expected)) as mock_post:
            result = hitpay.create_refund('pay-999', '25.50', idempotency_key='refund:pr-1')

        assert result == expected
        mock_post.assert_called_once_with(
            f'{API_URL}/refund',
            json={'payment_id': 'pay-999', 'amount': 25.5},
            headers={'X-BUSINESS-API-KEY': API_KEY, 'Idempotency-Key': 'refund:pr-1'},
            timeout=20,
        )

    def test_create_refund_without_idempotency_key(self):
        expected = {'id': 'ref-2', 'status': 'succeeded'}
        with patch('apps.payments.hitpay.httpx.post', return_value=_response(201, json_body=expected)) as mock_post:
            result = hitpay.create_refund('pay-999', '10.00')

        assert result == expected
        mock_post.assert_called_once_with(
            f'{API_URL}/refund',
            json={'payment_id': 'pay-999', 'amount': 10.0},
            headers={'X-BUSINESS-API-KEY': API_KEY},
            timeout=20,
        )

    def test_create_refund_raises_on_error(self):
        resp = _response(400, json_body={'message': 'Refund exceeds charge'})
        with (
            patch('apps.payments.hitpay.httpx.post', return_value=resp),
            pytest.raises(hitpay.HitPayError, match='Refund exceeds charge') as exc_info,
        ):
            hitpay.create_refund('pay-999', '999.00')
        assert exc_info.value.status == 400

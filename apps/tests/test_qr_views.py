"""DRF view tests for QR signing, verification, and consent-code guards."""
from unittest.mock import MagicMock, patch

import pytest

RUNNER_ID = '00000000-0000-0000-0000-000000000001'
EVENT_ID = '11111111-2222-3333-4444-555555555555'


@pytest.mark.security
class TestQrViewsEdgeCases:
    """UC06 / UC12 / NFR05: QR sign, verify malformed payloads, consent-code guards."""

    def test_qr_sign_validation_and_success(self, api_client, internal_api_key):
        bad = api_client.post(
            '/ai/qr/sign',
            data={'runner_id': RUNNER_ID, 'event_id': EVENT_ID},
            content_type='application/json',
            **internal_api_key,
        )
        assert bad.status_code == 400
        assert bad.json() == {'error': 'Missing required fields'}

        ok = api_client.post(
            '/ai/qr/sign',
            data={'runner_id': RUNNER_ID, 'event_id': EVENT_ID, 'bib_number': 'A001'},
            content_type='application/json',
            **internal_api_key,
        )
        assert ok.status_code == 200
        assert '.' in ok.json()['qr_payload']

    def test_qr_verify_missing_and_malformed_payloads(self, api_client, internal_api_key):
        missing = api_client.post(
            '/ai/qr/verify',
            data={},
            content_type='application/json',
            **internal_api_key,
        )
        assert missing.status_code == 400
        assert missing.json() == {'error': 'Missing qr_payload'}

        for bad_payload in ['no-dot-separator', '!!!.invalid', 12345, ['list']]:
            resp = api_client.post(
                '/ai/qr/verify',
                data={'qr_payload': bad_payload},
                content_type='application/json',
                **internal_api_key,
            )
            assert resp.status_code == 200
            assert resp.json()['valid'] is False

    def test_consent_code_missing_id_and_not_found(self, api_client, internal_api_key):
        missing = api_client.post(
            '/ai/qr/consent-code',
            data={},
            content_type='application/json',
            **internal_api_key,
        )
        assert missing.status_code == 400
        assert missing.json() == {'error': 'Missing registration_id'}

        sb = MagicMock()
        sb.table.return_value.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
            data=None
        )
        with patch('apps.qr_security.views._supabase', return_value=sb):
            not_found = api_client.post(
                '/ai/qr/consent-code',
                data={'registration_id': 'missing-reg'},
                content_type='application/json',
                **internal_api_key,
            )
        assert not_found.status_code == 404
        assert not_found.json() == {'error': 'Registration not found'}

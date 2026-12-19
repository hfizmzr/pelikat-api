"""DRF view tests for e-certificate input validation and error masking."""
import logging
from unittest.mock import patch

import pytest


@pytest.mark.reliability
class TestEcertViewEdgeCases:
    """UC14 / FR-62 / NFR05: e-cert input validation, truncation, and 500 masking."""

    def _valid_payload(self, **overrides):
        base = {
            'runner_name': 'Alice Tan',
            'event_name': 'KL Marathon',
            'bib_number': 'A001',
            'event_date': '2026-12-20',
            'registration_id': 'reg-1',
        }
        base.update(overrides)
        return base

    @pytest.mark.parametrize('bad_theme', ['dark', ['a'], 42, True])
    def test_non_dict_theme_rejected_with_400(self, api_client, internal_api_key, bad_theme):
        resp = api_client.post(
            '/ai/ecert/generate',
            data=self._valid_payload(theme=bad_theme),
            content_type='application/json',
            **internal_api_key,
        )
        assert resp.status_code == 400
        assert 'theme' in resp.json()['detail']

    @pytest.mark.parametrize(
        'missing_field',
        ['runner_name', 'event_name', 'bib_number', 'event_date', 'registration_id'],
    )
    def test_missing_required_field_rejected_with_400(self, api_client, internal_api_key, missing_field):
        payload = self._valid_payload()
        del payload[missing_field]
        resp = api_client.post(
            '/ai/ecert/generate',
            data=payload,
            content_type='application/json',
            **internal_api_key,
        )
        assert resp.status_code == 400
        assert resp.json() == {'error': 'Missing required fields'}

    def test_overlong_text_fields_are_truncated_with_warning(self, api_client, internal_api_key, caplog):
        with (
            patch('apps.ecert.views.generate_cert', return_value='https://signed.example/ok.png') as mock_gen,
            caplog.at_level(logging.WARNING, logger='ecert'),
        ):
            resp = api_client.post(
                '/ai/ecert/generate',
                data=self._valid_payload(
                    runner_name='N' * 400,
                    event_name='E' * 300,
                    bib_number='B' * 64,
                ),
                content_type='application/json',
                **internal_api_key,
            )

        assert resp.status_code == 200
        assert resp.json() == {'cert_url': 'https://signed.example/ok.png'}
        kwargs = mock_gen.call_args.kwargs
        assert len(kwargs['runner_name']) == 256
        assert len(kwargs['event_name']) == 256
        assert len(kwargs['bib_number']) == 32
        assert len(caplog.records) == 3

    def test_renderer_exception_returns_generic_500(self, api_client, internal_api_key):
        with patch('apps.ecert.views.generate_cert', side_effect=RuntimeError('bucket credential leaked')):
            resp = api_client.post(
                '/ai/ecert/generate',
                data=self._valid_payload(),
                content_type='application/json',
                **internal_api_key,
            )
        assert resp.status_code == 500
        assert resp.json() == {'error': 'internal error'}

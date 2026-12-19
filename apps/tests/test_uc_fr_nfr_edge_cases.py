"""Covers: UC06/UC11/UC12/UC14/UC16/NFR05/NFR10 — remaining edge and error branches.
Layers: unit + DRF view endpoint tests, Supabase/HitPay/cert renderer mocked.
"""
import logging
from unittest.mock import MagicMock, patch

import pytest

from apps.badges.services import (
    BADGE_RULES,
    evaluate_badges,
    get_badge_definitions,
)

RUNNER_ID = '00000000-0000-0000-0000-000000000001'
EVENT_ID = '11111111-2222-3333-4444-555555555555'


def _build_badge_sb(
    *,
    distances=None,
    streak=0,
    streak_none=False,
    existing_keys=None,
    runner_name='Aina Runner',
    event_data=None,
    reg_data=None,
):
    distances = distances or []
    existing_keys = existing_keys or []

    run_logs_tbl = MagicMock()
    run_logs_tbl.select.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{'distance_km': d} for d in distances]
    )

    streaks_tbl = MagicMock()
    streaks_tbl.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = (
        None if streak_none else MagicMock(data={'current_streak': streak})
    )

    badges_tbl = MagicMock()
    select_eq = badges_tbl.select.return_value.eq.return_value
    select_eq.is_.return_value.execute.return_value = MagicMock(
        data=[{'badge_key': k} for k in existing_keys]
    )
    select_eq.eq.return_value.execute.return_value = MagicMock(
        data=[{'badge_key': k} for k in existing_keys]
    )
    badges_tbl.insert.return_value.execute.return_value = MagicMock(data=[{}])

    profiles_tbl = MagicMock()
    profiles_tbl.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
        data={'full_name': runner_name} if runner_name is not None else None
    )

    events_tbl = MagicMock()
    events_tbl.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
        data=event_data
    )

    regs_tbl = MagicMock()
    regs_tbl.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(
        data=reg_data
    )

    tables = {
        'run_logs': run_logs_tbl,
        'runner_streaks': streaks_tbl,
        'runner_badges': badges_tbl,
        'runner_profiles': profiles_tbl,
        'events': events_tbl,
        'registrations': regs_tbl,
    }
    sb = MagicMock()
    sb.table.side_effect = lambda name: tables[name]
    return sb, badges_tbl


@pytest.mark.reliability
class TestBadgeRulesAndEvaluation:
    """UC14 / FR-61 / NFR10: exact thresholds, idempotency, and cert isolation."""

    def test_definitions_match_rules_without_exposing_callables(self):
        defs = get_badge_definitions()
        assert len(defs) == len(BADGE_RULES) == 13
        for item in defs:
            assert set(item.keys()) == {'badge_key', 'name', 'description', 'icon'}

    @pytest.mark.parametrize(
        'badge_key,below,at_threshold',
        [
            ('first_run', {'total_runs': 0, 'total_distance': 0.0, 'current_streak': 0},
             {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 0}),
            ('5k_distance', {'total_runs': 1, 'total_distance': 4.99, 'current_streak': 0},
             {'total_runs': 1, 'total_distance': 5.0, 'current_streak': 0}),
            ('10k_distance', {'total_runs': 1, 'total_distance': 9.99, 'current_streak': 0},
             {'total_runs': 1, 'total_distance': 10.0, 'current_streak': 0}),
            ('21k_distance', {'total_runs': 1, 'total_distance': 21.09, 'current_streak': 0},
             {'total_runs': 1, 'total_distance': 21.1, 'current_streak': 0}),
            ('42k_distance', {'total_runs': 1, 'total_distance': 42.19, 'current_streak': 0},
             {'total_runs': 1, 'total_distance': 42.2, 'current_streak': 0}),
            ('100k_distance', {'total_runs': 1, 'total_distance': 99.99, 'current_streak': 0},
             {'total_runs': 1, 'total_distance': 100.0, 'current_streak': 0}),
            ('5_runs', {'total_runs': 4, 'total_distance': 0.0, 'current_streak': 0},
             {'total_runs': 5, 'total_distance': 0.0, 'current_streak': 0}),
            ('10_runs', {'total_runs': 9, 'total_distance': 0.0, 'current_streak': 0},
             {'total_runs': 10, 'total_distance': 0.0, 'current_streak': 0}),
            ('25_runs', {'total_runs': 24, 'total_distance': 0.0, 'current_streak': 0},
             {'total_runs': 25, 'total_distance': 0.0, 'current_streak': 0}),
            ('50_runs', {'total_runs': 49, 'total_distance': 0.0, 'current_streak': 0},
             {'total_runs': 50, 'total_distance': 0.0, 'current_streak': 0}),
            ('streak_3', {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 2},
             {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 3}),
            ('streak_7', {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 6},
             {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 7}),
            ('streak_30', {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 29},
             {'total_runs': 1, 'total_distance': 0.0, 'current_streak': 30}),
        ],
    )
    def test_badge_rule_threshold_boundaries(self, badge_key, below, at_threshold):
        rule = next(r for r in BADGE_RULES if r['badge_key'] == badge_key)
        assert rule['meter'](below) is False
        assert rule['meter'](at_threshold) is True

    def test_evaluate_badges_awards_new_and_skips_existing(self):
        sb, badges_tbl = _build_badge_sb(
            distances=[5.5, 5.0],
            streak=3,
            existing_keys=['first_run'],
        )
        with patch('apps.badges.services.get_sb', return_value=sb), \
             patch('apps.badges.services.generate_cert', return_value='https://signed.example/cert.png'):
            result = evaluate_badges(RUNNER_ID)

        keys = [b['badge_key'] for b in result['awarded']]
        assert 'first_run' not in keys
        assert keys == ['5k_distance', '10k_distance', 'streak_3']
        assert all(b['cert_url'] == 'https://signed.example/cert.png' for b in result['awarded'])
        assert badges_tbl.insert.call_count == 3

    def test_evaluate_badges_self_heals_when_cert_generation_fails(self):
        sb, badges_tbl = _build_badge_sb(distances=[6.0], streak=0)
        with patch('apps.badges.services.get_sb', return_value=sb), \
             patch(
                 'apps.badges.services.generate_cert',
                 side_effect=[RuntimeError('storage blip'), 'https://signed.example/5k.png'],
             ):
            result = evaluate_badges(RUNNER_ID)

        # first_run cert failed so it is NOT inserted (retries next run); 5k succeeds.
        assert [b['badge_key'] for b in result['awarded']] == ['5k_distance']
        assert badges_tbl.insert.call_count == 1
        assert badges_tbl.insert.call_args.args[0]['badge_key'] == '5k_distance'

    def test_evaluate_badges_with_event_requires_event_and_registration_for_cert(self):
        sb_missing_event, _ = _build_badge_sb(distances=[1.0], event_data=None)
        with patch('apps.badges.services.get_sb', return_value=sb_missing_event), \
             patch('apps.badges.services.generate_cert') as mock_cert:
            res = evaluate_badges(RUNNER_ID, EVENT_ID)
        assert [b['badge_key'] for b in res['awarded']] == ['first_run']
        assert 'cert_url' not in res['awarded'][0]
        mock_cert.assert_not_called()

        sb_no_bib, _ = _build_badge_sb(
            distances=[1.0],
            event_data={'name': 'KL Run', 'event_date': '2026-12-20'},
            reg_data={'bib_number': None},
        )
        with patch('apps.badges.services.get_sb', return_value=sb_no_bib), \
             patch('apps.badges.services.generate_cert') as mock_cert:
            res = evaluate_badges(RUNNER_ID, EVENT_ID)
        assert [b['badge_key'] for b in res['awarded']] == ['first_run']
        assert 'cert_url' not in res['awarded'][0]
        mock_cert.assert_not_called()

    def test_evaluate_badges_with_event_and_bib_generates_scoped_cert(self):
        sb, _ = _build_badge_sb(
            distances=[1.0],
            runner_name=None,
            event_data={'name': 'KL Run', 'event_date': '2026-12-20'},
            reg_data={'bib_number': 'A042'},
        )
        with patch('apps.badges.services.get_sb', return_value=sb), \
             patch('apps.badges.services.generate_cert', return_value='https://signed.example/ev.png') as mock_cert:
            res = evaluate_badges(RUNNER_ID, EVENT_ID)

        assert res['awarded'][0]['cert_url'] == 'https://signed.example/ev.png'
        kwargs = mock_cert.call_args.kwargs
        assert kwargs['runner_name'] == 'Pelikat Runner'
        assert kwargs['event_name'] == 'KL Run'
        assert kwargs['bib_number'] == 'A042'
        assert kwargs['registration_id'] == f'{RUNNER_ID}-first_run-{EVENT_ID[:8]}'

    def test_evaluate_badges_handles_empty_logs_and_none_streak(self):
        sb, badges_tbl = _build_badge_sb(distances=[], streak_none=True)
        with patch('apps.badges.services.get_sb', return_value=sb):
            assert evaluate_badges(RUNNER_ID) == {'awarded': []}
        badges_tbl.insert.assert_not_called()

    def test_badge_definitions_and_evaluate_view_error_branches(self, api_client, internal_api_key):
        defs_resp = api_client.get('/ai/badges/definitions', **internal_api_key)
        assert defs_resp.status_code == 200
        assert len(defs_resp.json()['badges']) == 13

        missing_resp = api_client.post(
            '/ai/badges/evaluate',
            data={},
            content_type='application/json',
            **internal_api_key,
        )
        assert missing_resp.status_code == 400
        assert missing_resp.json() == {'error': 'runner_id is required'}

        with patch('apps.badges.views.evaluate_badges', side_effect=RuntimeError('secret db trace')):
            err_resp = api_client.post(
                '/ai/badges/evaluate',
                data={'runner_id': RUNNER_ID},
                content_type='application/json',
                **internal_api_key,
            )
        assert err_resp.status_code == 500
        assert err_resp.json() == {'error': 'internal error'}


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
        mock_refund.assert_called_once_with('hp-123', '25.00')

"""Unit tests for the `run_photo_worker` management command.

Covers: CLI argument parsing (--once, --idle-seconds), warm-up before signal
registration, single-iteration (--once) behavior, polling/sleep loop,
graceful SIGTERM/SIGINT shutdown via should_stop, and exception resilience
(NFR09: queue errors are logged to stderr without crashing the worker).
"""

import io
import signal
from unittest.mock import patch

from django.core.management import call_command

from apps.ai_photos.management.commands.run_photo_worker import Command


def _run_command(*args):
    out = io.StringIO()
    err = io.StringIO()
    call_command('run_photo_worker', *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


class TestCliArguments:
    def test_default_arguments(self):
        parser = Command().create_parser('manage.py', 'run_photo_worker')
        parsed = parser.parse_args([])
        assert parsed.once is False
        assert parsed.idle_seconds == 3.0

    def test_explicit_once_and_idle_seconds(self):
        parser = Command().create_parser('manage.py', 'run_photo_worker')
        parsed = parser.parse_args(['--once', '--idle-seconds', '0.25'])
        assert parsed.once is True
        assert parsed.idle_seconds == 0.25


class TestWarmUpAndSignalRegistration:
    def test_warms_up_before_registering_sigterm_and_sigint(self):
        events = []

        def fake_warm_up():
            events.append('warm_up')

        def fake_signal(sig, handler):
            events.append(('signal', sig))

        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models', side_effect=fake_warm_up),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal', side_effect=fake_signal),
            patch('apps.ai_photos.management.commands.run_photo_worker.services.drain_queue', return_value=0),
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--once')

        assert events == [
            'warm_up',
            ('signal', signal.SIGTERM),
            ('signal', signal.SIGINT),
        ]
        assert 'models loaded and warmed up' in stdout
        assert stderr == ''
        mock_sleep.assert_not_called()


class TestOnceMode:
    def test_once_drains_and_logs_handled_count(self):
        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models'),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal'),
            patch('apps.ai_photos.management.commands.run_photo_worker.services.drain_queue', return_value=4) as mock_drain,
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--once')

        mock_drain.assert_called_once()
        should_stop = mock_drain.call_args.kwargs['should_stop']
        assert should_stop() is False
        assert 'processed 4 photo(s)' in stdout
        assert stderr == ''
        mock_sleep.assert_not_called()

    def test_once_empty_queue_exits_without_sleeping_or_processing_log(self):
        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models'),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal'),
            patch('apps.ai_photos.management.commands.run_photo_worker.services.drain_queue', return_value=0),
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--once')

        assert 'processed ' not in stdout
        assert stderr == ''
        mock_sleep.assert_not_called()


class TestPollingAndShutdown:
    def test_polling_sleeps_only_when_idle_and_stops_on_sigterm(self):
        handlers = {}
        drain_calls = []

        def fake_signal(sig, handler):
            handlers[sig] = handler

        def fake_drain(should_stop):
            drain_calls.append(should_stop())
            if len(drain_calls) == 1:
                return 0  # idle -> triggers sleep
            if len(drain_calls) == 2:
                return 2  # busy -> skips sleep, logs processed
            # Third iteration receives SIGTERM during work
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            assert should_stop() is True
            return 1

        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models'),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal', side_effect=fake_signal),
            patch('apps.ai_photos.management.commands.run_photo_worker.services.drain_queue', side_effect=fake_drain),
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--idle-seconds', '1.5')

        assert drain_calls == [False, False, False]
        mock_sleep.assert_called_once_with(1.5)
        assert 'processed 2 photo(s)' in stdout
        assert 'processed 1 photo(s)' in stdout
        assert 'stopping after the current photo' in stdout
        assert stderr == ''

    def test_sigint_stops_loop_cleanly(self):
        handlers = {}

        def fake_signal(sig, handler):
            handlers[sig] = handler

        def fake_drain(should_stop):
            handlers[signal.SIGINT](signal.SIGINT, None)
            assert should_stop() is True
            return 0

        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models'),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal', side_effect=fake_signal),
            patch('apps.ai_photos.management.commands.run_photo_worker.services.drain_queue', side_effect=fake_drain),
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--idle-seconds', '2.0')

        assert 'stopping after the current photo' in stdout
        assert stderr == ''
        mock_sleep.assert_called_once_with(2.0)


class TestExceptionResilience:
    def test_once_logs_queue_error_and_exits_cleanly(self):
        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models'),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal'),
            patch(
                'apps.ai_photos.management.commands.run_photo_worker.services.drain_queue',
                side_effect=RuntimeError('supabase timeout'),
            ),
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--once')

        assert 'queue error: supabase timeout' in stderr
        assert 'processed ' not in stdout
        mock_sleep.assert_not_called()

    def test_polling_survives_exception_backs_off_and_continues(self):
        handlers = {}
        attempts = 0

        def fake_signal(sig, handler):
            handlers[sig] = handler

        def fake_drain(should_stop):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError('transient blip')
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return 3

        with (
            patch('apps.ai_photos.management.commands.run_photo_worker.warm_up_models'),
            patch('apps.ai_photos.management.commands.run_photo_worker.signal.signal', side_effect=fake_signal),
            patch('apps.ai_photos.management.commands.run_photo_worker.services.drain_queue', side_effect=fake_drain),
            patch('apps.ai_photos.management.commands.run_photo_worker.time.sleep') as mock_sleep,
        ):
            stdout, stderr = _run_command('--idle-seconds', '0.5')

        assert attempts == 2
        mock_sleep.assert_called_once_with(0.5)
        assert 'queue error: transient blip' in stderr
        assert 'processed 3 photo(s)' in stdout
        assert 'stopping after the current photo' in stdout

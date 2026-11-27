import errno
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock


TEMPLATE = pathlib.Path(__file__).resolve().parents[1] / 'leoparm-nut' / 'monitor.py.template'


def load_monitor():
    loader = importlib.machinery.SourceFileLoader('nut_monitor', str(TEMPLATE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


BASE = dict(host='ups.local', ups='my-ups', port=3493, threshold=20, enabled=True)
INSTALL_ID = '0123456789abcdef' * 2
OTHER_ID = 'fedcba9876543210' * 2


def stat_with_owner(info, uid):
    fields = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
    return SimpleNamespace(**dict(fields, st_uid=uid))


def simulate_root(test):
    """Exercise real marker I/O in temporary paths, faking only root ownership."""
    fstat = os.fstat

    for patcher in (mock.patch.object(os, 'geteuid', return_value=0),
                    mock.patch.object(os, 'fstat', side_effect=lambda fd: stat_with_owner(fstat(fd), 0))):
        patcher.start()
        test.addCleanup(patcher.stop)


class ConfigTests(unittest.TestCase):
    def test_fingerprint_hashes_all_validated_fields_in_canonical_order(self):
        monitor = load_monitor()
        cfg = monitor.config(dict(BASE, web_arm=INSTALL_ID))
        canonical = (b'{"enabled":true,"host":"ups.local","port":3493,"revision":0,'
                     b'"threshold":20,"ups":"my-ups","web_arm":"' + INSTALL_ID.encode() + b'"}')
        expected = hashlib.sha256(canonical).hexdigest()
        fingerprint = monitor.config_fingerprint
        self.assertEqual(fingerprint(cfg), expected)
        reordered = monitor.config(dict(reversed(list(cfg.items()))))
        self.assertEqual(fingerprint(reordered), expected)
        for key, value in dict(enabled=False, host='other.local', port=3494, revision=1,
                               threshold=21, ups='backup', web_arm=OTHER_ID).items():
            with self.subTest(key=key):
                self.assertNotEqual(fingerprint(monitor.config(dict(cfg, **{key: value}))), expected)
        self.assertNotEqual(fingerprint(monitor.config(BASE)), expected)

    def test_preserves_only_valid_web_arm_ids(self):
        monitor = load_monitor()
        self.assertEqual(monitor.config(dict(BASE, web_arm=INSTALL_ID)),
                         dict(BASE, revision=0, web_arm=INSTALL_ID))
        for value in (None, False, 12, [], '', INSTALL_ID[:-1], INSTALL_ID + '0',
                      INSTALL_ID.upper(), INSTALL_ID + '\n', 'z' * 32):
            with self.subTest(value=value), self.assertRaises(ValueError):
                monitor.config(dict(BASE, web_arm=value))

    def test_canonical_config_defaults_only_revision(self):
        if not TEMPLATE.is_file():
            self.fail('monitor template is not implemented')
        monitor = load_monitor()
        self.assertEqual(monitor.config(BASE), dict(BASE, revision=0))
        self.assertEqual(monitor.config(dict(BASE, host='2001:db8::1', enabled=False,
                                             revision=7))['revision'], 7)

    def test_rejects_invalid_fields(self):
        if not TEMPLATE.is_file():
            self.fail('monitor template is not implemented')
        monitor = load_monitor()
        for changes in (dict(host=''), dict(host='ups.local\n'), dict(host='https://host'),
                        dict(ups=' '), dict(ups='my ups'), dict(ups='ups\nFSD ups'),
                        dict(ups='"ups"'), dict(port=True), dict(port=65536),
                        dict(threshold=0), dict(threshold=101), dict(threshold=1.5),
                        dict(enabled=1), dict(revision=-1), dict(revision=True),
                        dict(poll_interval=1)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                monitor.config(dict(BASE, **changes))
        with self.assertRaises(ValueError):
            monitor.config({'enabled': False})


class JsonTests(unittest.TestCase):
    def setUp(self):
        self.monitor = load_monitor()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = pathlib.Path(temporary.name)
        self.data = self.parent / 'data'
        self.data.mkdir()

    def test_json_round_trip_and_readable_status(self):
        self.monitor.write_json(self.data, 'config.json', BASE)
        self.assertEqual(self.monitor.read_json(self.data, 'config.json'), BASE)
        self.monitor.write_json(self.data, 'status.json', {'state': 'paused'})
        with (self.data / 'status.json').open() as old:
            self.monitor.write_json(self.data, 'status.json', {'state': 'online'})
            self.assertEqual(json.load(old), {'state': 'paused'})
        self.assertEqual(self.monitor.read_json(self.data, 'status.json'), {'state': 'online'})
        self.assertEqual(stat.S_IMODE((self.data / 'status.json').stat().st_mode), 0o644)
        self.assertCountEqual(os.listdir(self.data), ['config.json', 'status.json'])

    def test_reads_reject_symlinks_fifos_oversized_and_ambiguous_json(self):
        path = self.data / 'config.json'
        path.symlink_to('/dev/null')
        with self.assertRaises(OSError):
            self.monitor.read_json(self.data, path.name)
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            self.monitor.read_json(self.data, path.name)
        path.unlink()
        for invalid in (b' ' * 100000, b'{"enabled":false,"enabled":true}', b'NaN', b'\xff'):
            path.write_bytes(invalid)
            with self.assertRaises(ValueError):
                self.monitor.read_json(self.data, path.name)

    def test_disarm_syncs_replacement_then_parent_directory(self):
        self.monitor.write_json(self.data, 'config.json', dict(BASE, web_arm=INSTALL_ID))
        disarmed = dict(BASE, revision=1)
        sync = os.fsync
        synced = []

        def observe_sync(fd):
            info = os.fstat(fd)
            current = self.monitor.read_json(self.data, 'config.json')
            if stat.S_ISDIR(info.st_mode):
                self.assertTrue(os.path.samestat(info, self.data.stat()))
                synced.append(('directory', current))
            else:
                synced.append(('file', current))
            sync(fd)

        with mock.patch.object(os, 'fsync', side_effect=observe_sync):
            self.monitor.write_json(self.data, 'config.json', disarmed)
            self.assertEqual(synced, [('file', dict(BASE, web_arm=INSTALL_ID)),
                                      ('directory', disarmed)])
            synced.clear()
            self.monitor.write_json(self.data, 'status.json', {'state': 'paused'})
            self.assertEqual(synced, [('file', disarmed)])

    def test_config_directory_sync_failure_is_not_acknowledged(self):
        sync = os.fsync

        def fail_directory_sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, 'directory sync failed')
            sync(fd)

        with mock.patch.object(os, 'fsync', side_effect=fail_directory_sync):
            with self.assertRaisesRegex(OSError, 'directory sync failed'):
                self.monitor.write_json(self.data, 'config.json', BASE)
        self.assertEqual(os.listdir(self.data), ['config.json'])

    def test_replace_does_not_follow_destination_symlink(self):
        protected = self.parent / 'protected'
        protected.write_text('untouched')
        (self.data / 'status.json').symlink_to(protected)
        self.monitor.write_json(self.data, 'status.json', {'ok': True})
        self.assertEqual(protected.read_text(), 'untouched')
        self.assertFalse((self.data / 'status.json').is_symlink())

    def test_rejects_symlinked_data_directory_and_non_app_names(self):
        link = self.parent / 'link'
        link.symlink_to(self.data, target_is_directory=True)
        for unsafe in (link, str(link) + '/', str(link) + '/.'):
            with self.assertRaises((OSError, ValueError)):
                self.monitor.write_json(unsafe, 'status.json', {})
        with self.assertRaises(ValueError):
            self.monitor.write_json(self.data, '../outside', {})
        self.assertEqual(os.listdir(self.data), [])


class NutTests(unittest.TestCase):
    def setUp(self):
        self.monitor = load_monitor()

    def run_server(self, replies, *, delay: float = 0, timeout: float = 2):
        commands = []
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            server.settimeout(2)

            def serve():
                conn, _ = server.accept()
                with conn, conn.makefile('rb') as reader:
                    conn.settimeout(2)
                    for reply in replies:
                        command = reader.readline()
                        if not command:
                            return
                        commands.append(command)
                        time.sleep(delay)
                        try:
                            conn.sendall(reply)
                        except (BrokenPipeError, ConnectionResetError):
                            return

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            started = time.monotonic()
            try:
                result = self.monitor.poll_nut(dict(BASE, host='127.0.0.1',
                                                    port=server.getsockname()[1]), timeout)
            except ValueError as error:
                result = str(error)
            elapsed = time.monotonic() - started
            worker.join(2)
        self.assertFalse(worker.is_alive())
        return result, commands, elapsed

    def test_requests_charge_then_status_on_one_connection(self):
        result, commands, _ = self.run_server([b'VAR my-ups battery.charge "19.5"\n',
                                               b'VAR my-ups ups.status "OB LB"\n'])
        self.assertEqual(commands, [b'GET VAR my-ups battery.charge\n',
                                    b'GET VAR my-ups ups.status\n'])
        self.assertEqual(result, (19.5, 'OB LB'))

    def test_rejects_wrong_or_oversized_replies_without_exposing_remote_data(self):
        good = b'VAR my-ups battery.charge "19"\n'
        malformed = (
            [b'VAR wrong battery.charge "19"\n'], [b'VAR my-ups battery.charge "19"'],
            [b'VAR my-ups battery.charge "NaN"\n'], [b'VAR my-ups battery.charge "101"\n'],
            [b'VAR my-ups battery.charge "19" "extra"\n'],
            [b'VAR my-ups battery.charge "19"\r\n'],
            [b'ERR remote-data-not-for-status\n'], [b'x' * 1024 + b'\n'],
            [good, b'VAR my-ups ups.status ""\n'], [good, b'VAR my-ups ups.status "OB UNKNOWN"\n'],
            [good, b'VAR my-ups ups.status "OB\\nLB"\n'],
        )
        for replies in malformed:
            with self.subTest(reply=replies[-1][:70]):
                result, _, _ = self.run_server(replies)
                self.assertEqual(result, 'NUT sample unavailable')

    def test_total_deadline_covers_both_replies(self):
        result, _, elapsed = self.run_server([b'VAR my-ups battery.charge "19"\n',
                                              b'VAR my-ups ups.status "OB"\n'],
                                             delay=0.35, timeout=0.55)
        self.assertEqual(result, 'NUT sample unavailable')
        self.assertLess(elapsed, 0.68)

    def test_total_deadline_includes_a_stalled_dns_resolver(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = pathlib.Path(temporary)
            marker = directory / 'entered-resolver'
            script = directory / 'monitor.py'
            source = TEMPLATE.read_text()
            self.assertIn('import socket\n', source)
            script.write_text(source.replace('import socket\n', 'import socket\n'
                              'def stalled(*args):\n'
                              f'    with open({str(marker)!r}, "w"):\n'
                              '        pass\n'
                              '    import time\n'
                              '    time.sleep(10)\n'
                              'socket.getaddrinfo = stalled\n'))
            # The override only affects the executed copy in the real child process.
            self.monitor.__file__ = str(script)
            started = time.monotonic()
            with self.assertRaisesRegex(ValueError, 'NUT sample unavailable'):
                self.monitor.poll_nut(BASE, timeout=0.6)
            self.assertTrue(marker.is_file())
            self.assertLess(time.monotonic() - started, 2)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.monitor = load_monitor()

    def query(self, *fragments, delay: float = 0):
        commands = []
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            server.settimeout(2)
            host, port = server.getsockname()

            def serve():
                connection, _ = server.accept()
                with connection, connection.makefile('rb') as reader:
                    connection.settimeout(2)
                    commands.append(reader.readline())
                    try:
                        for fragment in fragments:
                            time.sleep(delay)
                            connection.sendall(fragment)
                        connection.shutdown(socket.SHUT_WR)
                        commands.extend(reader)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    except OSError as error:
                        if error.errno != errno.ENOTCONN:
                            raise

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            started = time.monotonic()
            try:
                result = self.monitor.discover_ups(host, port)
            except ValueError as error:
                result = str(error)
            elapsed = time.monotonic() - started
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(commands, [b'LIST UPS\n'])
        return result, elapsed

    def test_returns_advertised_ids_from_one_read_only_command(self):
        reply = (b'BEGIN LIST UPS\nUPS secondary-1 "Server room"\n'
                 b'UPS Primary_2.a "Rack \\"A\\" on floor 2, \\#4, path C:\\\\ups"\n'
                 b'UPS backup ""\nEND LIST UPS\n')
        result, _ = self.query(reply[:7], reply[7:49], reply[49:])
        self.assertEqual(result, ['secondary-1', 'Primary_2.a', 'backup'])

    def test_filters_unsafe_ids_and_repeated_names(self):
        result, _ = self.query(b'BEGIN LIST UPS\nUPS <script> "discard"\n'
                               b'UPS safe_id "Other UPS"\nUPS safe_id "Duplicate"\n'
                               b'UPS ' + b'x' * 129 + b' "discard"\n'
                               b'UPS ' + b'x' * 128 + b' "kept"\nEND LIST UPS\n')
        self.assertEqual(result, ['safe_id', 'x' * 128])

    def test_empty_list(self):
        result, _ = self.query(b'BEGIN LIST UPS\nEND LIST UPS\n')
        self.assertEqual(result, [])

    def test_validates_endpoint_before_spawning_child(self):
        for host, port in ((None, 3493), ('a' * 254, 3493), ('foo\nbar', 3493),
                           ('foo/24', 3493), ('https://foo', 3493), ('[::1]', 3493),
                           ('foo', 0), ('foo', 65536), ('foo', True), ('foo', '3493')):
            with self.subTest(host=host, port=port), mock.patch.object(subprocess, 'run') as run:
                with self.assertRaisesRegex(ValueError, r'invalid (host|port)'):
                    self.monitor.discover_ups(host, port)
                run.assert_not_called()

    def test_rejects_malformed_or_incomplete_replies_without_returning_partial_results(self):
        start = b'BEGIN LIST UPS\nUPS good "Correct row"\n'
        end = b'END LIST UPS\n'
        for reply in (b'ERR private-message\n', b'BEGIN LIST VAR\n' + end,
                      b'BEGIN LIST UPS\r\n' + end, start, start + end[:-1],
                      start + b'END LIST UPS extra\n', start + b'END LIST UPS\r\n',
                      start + b'UPS wrong "unterminated\n' + end,
                      start + b'UPS wrong "escapes its closing quote\\"\n' + end,
                      start + b'UPS wrong "unknown \\x escape"\n' + end,
                      start + b'UPS wrong "with" "extra"\n' + end,
                      start + b'UPS wrong not-quoted\n' + end,
                      start + b'UPS wrong "control\x00character"\n' + end,
                      start + b'\n' + end):
            with self.subTest(reply=reply):
                result, _ = self.query(reply)
                self.assertEqual(result, 'NUT discovery unavailable')

    def test_bounds_line_length_and_count_including_filtered_rows(self):
        start, end = b'BEGIN LIST UPS\n', b'END LIST UPS\n'
        prefix, suffix = b'UPS valid "', b'"\n'
        row = prefix + b'x' * (2048 - len(prefix) - len(suffix)) + suffix
        result, _ = self.query(start + row + end)
        self.assertEqual(result, ['valid'])
        result, _ = self.query(start + row[:-2] + b'x' + suffix + end)
        self.assertEqual(result, 'NUT discovery unavailable')

        # Limits count all advertised rows, not just the display-safe ones.
        filtered = b'UPS <ignored> ""\n'
        result, _ = self.query(start + filtered * 128 + end)
        self.assertEqual(result, [])
        result, _ = self.query(start + filtered * 129 + end)
        self.assertEqual(result, 'NUT discovery unavailable')

    def test_total_deadline_covers_dribbled_reply(self):
        with mock.patch.object(self.monitor, 'NUT_TIMEOUT', 0.8):
            result, elapsed = self.query(b'BEGIN LIST UPS\n', b'UPS good "Correct row"\n',
                                         b'END LIST UPS\n', delay=0.35)
        self.assertEqual(result, 'NUT discovery unavailable')
        self.assertLess(elapsed, 1.0)

    def test_total_deadline_includes_stalled_dns(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = pathlib.Path(temporary) / 'entered-resolver'
            script = marker.with_name('monitor.py')
            script.write_text(TEMPLATE.read_text().replace('import socket\n', 'import socket\n'
                              'def stalled(*args):\n'
                              f'    with open({str(marker)!r}, "w"):\n'
                              '        pass\n'
                              '    import time\n'
                              '    time.sleep(10)\n'
                              'socket.getaddrinfo = stalled\n'))
            self.monitor.__file__ = str(script)
            started = time.monotonic()
            with mock.patch.object(self.monitor, 'NUT_TIMEOUT', 0.6), self.assertRaisesRegex(
                    ValueError, 'NUT discovery unavailable'):
                self.monitor.discover_ups('127.0.0.1', 3493)
            self.assertTrue(marker.is_file())
            self.assertLess(time.monotonic() - started, 2)


class CliTests(unittest.TestCase):
    def test_isolated_standalone_cli_writes_status_for_paused_config(self):
        monitor = load_monitor()
        with tempfile.TemporaryDirectory() as temporary:
            directory = pathlib.Path(temporary)
            source = TEMPLATE.read_text()
            self.assertNotIn(chr(36), source, 'envsubst must preserve the standalone source')
            script = directory / 'monitor.py'
            script.write_text(source)
            monitor.write_json(directory, 'config.json', dict(BASE, enabled=False, revision=12))
            cmd = [sys.executable, '-I', str(script), '--data-dir', str(directory),
                   '--arm-file', str(directory / 'absent')]
            with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as proc:
                try:
                    deadline = time.monotonic() + 5
                    while not (directory / 'status.json').exists() and time.monotonic() < deadline:
                        if proc.poll() is not None:
                            self.fail(f'monitor process exited: {proc.communicate()[1]!r}')
                        time.sleep(0.025)
                    status = monitor.read_json(directory, 'status.json')
                finally:
                    proc.terminate()
                    proc.communicate(timeout=5)
        self.assertEqual((status['state'], status['armed'], status['revision'], status['web_arm_id']),
                         ('paused', False, 12, None))


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_monitor()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = pathlib.Path(temporary.name) / 'data'
        self.data.mkdir()
        self.marker = self.data.with_name('armed')
        simulate_root(self)
        self.now = 0
        self.probes = 0
        self.shutdowns = []
        self.sample = (20, 'OB LB')
        self.save()
        self.monitor = self.new_monitor()

    def new_monitor(self):
        return self.mod.Monitor(self.data, self.marker, poll=self.poll, poweroff=self.poweroff,
                                clock=lambda: self.now)

    def save(self, **changes):
        self.mod.write_json(self.data, 'config.json', dict(BASE, **changes))

    def install(self, install_id=INSTALL_ID):
        pending = self.marker.with_name('.pending')
        pending.write_text(install_id + '\n')
        pending.replace(self.marker)

    def approve(self):
        self.install()
        self.save(web_arm=INSTALL_ID, revision=1)

    def poll(self, _):
        self.probes += 1
        if callable(self.sample):
            return self.sample()
        return self.sample

    def poweroff(self):
        self.shutdowns.append(self.mod.read_json(self.data, 'status.json')['state'])

    def tick(self, delta=15):
        self.now += delta
        self.monitor.tick()
        return self.mod.read_json(self.data, 'status.json')

    def streak(self, *expected):
        self.assertEqual([self.tick()['low_samples'] for _ in expected], list(expected))

    def test_dry_run_at_inclusive_threshold(self):
        self.streak(1, 2, 3)
        report = self.tick()
        self.assertEqual(report['state'], 'dry-run')
        self.assertEqual(report['revision'], 0)
        self.assertEqual(report['charge'], 20)
        self.assertEqual(report['ups_status'], 'OB LB')
        self.assertAlmostEqual(report['timestamp'], time.time(), delta=5)
        self.assertFalse(report['armed'])
        self.assertIsNone(report['web_arm_id'])
        self.assertEqual(self.shutdowns, [])
        self.assertEqual(self.probes, 4)

    def test_report_fingerprint_changes_when_recreated_config_reuses_revision(self):
        before = self.tick()
        path = self.data / 'config.json'
        path.unlink()
        missing = self.tick()
        path.write_text('{"invalid":true}')
        invalid = self.tick()
        self.save(host='replacement.local')
        after = self.tick()

        fingerprint = self.mod.config_fingerprint
        self.assertEqual((before['revision'], after['revision']), (0, 0))
        self.assertEqual(before.get('config_fingerprint'), fingerprint(self.mod.config(BASE)))
        self.assertEqual(after['config_fingerprint'],
                         fingerprint(self.mod.config(dict(BASE, host='replacement.local'))))
        self.assertNotEqual(before['config_fingerprint'], after['config_fingerprint'])
        self.assertEqual(missing['state'], 'unconfigured')
        self.assertEqual(invalid['state'], 'invalid-config')
        for report in (missing, invalid):
            self.assertIsNone(report['config_fingerprint'])

    def test_arming_resets_streak_then_requires_fresh_guard(self):
        self.install()
        self.streak(1, 2)
        self.save(web_arm=INSTALL_ID, revision=1)
        self.streak(1, 2)
        self.assertEqual(self.shutdowns, [])
        self.assertEqual(self.tick()['state'], 'shutdown-requested')
        self.assertEqual(self.probes, 6)
        self.assertEqual(self.shutdowns, ['shutdown-requested'])
        self.tick()
        self.assertEqual(self.shutdowns, ['shutdown-requested'])

    def test_fresh_guard_denies_recovered_online_or_changed_config(self):
        self.approve()
        self.streak(1, 2)
        sequence = iter([(10, 'OB'), (10, 'OL')])
        self.sample = lambda: next(sequence)
        report = self.tick()
        self.assertEqual(report['ups_status'], 'OL')
        self.assertEqual(report['low_samples'], 0)
        self.assertEqual(self.shutdowns, [])
        self.sample = (10, 'OB')
        self.streak(1, 2)

        def changed_config():
            if self.probes == 8:
                self.save(revision=9, threshold=30)
            return 10, 'OB'

        self.sample = changed_config
        report = self.tick()
        self.assertEqual((report['state'], report['revision'], report['low_samples']),
                         ('settings-changed', 9, 0))
        self.assertFalse(report['armed'])
        self.assertEqual(self.shutdowns, [])

    def test_arm_revoked_during_guard_cancels_poweroff(self):
        self.approve()
        self.streak(1, 2)

        def revoke_arm():
            if self.probes == 4:
                self.marker.unlink()
            return 10, 'OB'

        self.sample = revoke_arm
        report = self.tick()
        self.assertFalse(report['armed'])
        self.assertIsNone(report['web_arm_id'])
        self.assertEqual(report['low_samples'], 0)
        self.assertEqual(self.shutdowns, [])

    def test_disarm_during_shutdown_status_publication_cancels_poweroff(self):
        self.approve()
        self.streak(1, 2)
        publish = self.monitor.publish

        def disarm_after_publication(fd, cfg, marker, state, *args):
            publish(fd, cfg, marker, state, *args)
            if state == 'shutdown-requested':
                self.save(revision=2)

        with mock.patch.object(self.monitor, 'publish', disarm_after_publication):
            report = self.tick()
        self.assertEqual((report['state'], report['revision'], report['low_samples']),
                         ('settings-changed', 2, 0))
        self.assertFalse(report['armed'])
        self.assertEqual(report['web_arm_id'], INSTALL_ID)
        self.assertEqual(self.shutdowns, [])

    def test_legacy_policy_line_is_never_authorization(self):
        self.marker.write_bytes(b'ups.local my-ups 3493 20\n')
        self.streak(1, 2)
        report = self.tick()
        self.assertEqual(report['state'], 'dry-run')
        self.assertFalse(report['armed'])
        self.assertIsNone(report['web_arm_id'])
        self.assertEqual(self.shutdowns, [])

    def test_approval_without_host_marker_is_dry_run(self):
        self.save(web_arm=INSTALL_ID)
        self.streak(1, 2)
        report = self.tick()
        self.assertEqual((report['state'], report['armed'], report['web_arm_id']),
                         ('dry-run', False, None))
        self.assertEqual(self.shutdowns, [])

    def test_install_generation_requires_matching_approval_and_revokes_after_reinstall(self):
        self.install()
        self.streak(1, 2)
        report = self.tick()
        self.assertEqual((report['state'], report['armed'], report['web_arm_id']),
                         ('dry-run', False, INSTALL_ID))
        self.save(web_arm=OTHER_ID, revision=1)
        self.streak(1, 2)
        self.assertEqual(self.tick()['state'], 'dry-run')
        self.save(web_arm=INSTALL_ID, revision=2)
        self.assertTrue(self.tick()['armed'])
        self.install(OTHER_ID)
        report = self.tick()
        self.assertEqual((report['armed'], report['web_arm_id'], report['low_samples']),
                         (False, OTHER_ID, 1))
        self.streak(2, 3)
        self.assertEqual(self.tick()['state'], 'dry-run')
        self.assertEqual(self.shutdowns, [])

    def test_replacement_with_same_id_during_guard_resets_streak(self):
        self.approve()
        self.streak(1, 2)

        def replace_marker():
            if self.probes == 4:
                self.install()
            return 10, 'OB'

        self.sample = replace_marker
        report = self.tick()
        self.assertTrue(report['armed'])
        self.assertEqual(report['web_arm_id'], INSTALL_ID)
        self.assertEqual(report['low_samples'], 0)
        self.assertEqual(self.shutdowns, [])

    def test_guard_compares_full_config_even_if_revision_is_unchanged(self):
        self.approve()
        self.streak(1, 2)

        def change_threshold():
            if self.probes == 4:
                self.save(web_arm=INSTALL_ID, revision=1, threshold=5)
            return 10, 'OB'

        self.sample = change_threshold
        report = self.tick()
        self.assertEqual((report['state'], report['revision'], report['low_samples']),
                         ('settings-changed', 1, 0))
        updated_cfg = self.mod.config(dict(BASE, web_arm=INSTALL_ID, revision=1, threshold=5))
        self.assertEqual(report.get('config_fingerprint'), self.mod.config_fingerprint(updated_cfg))
        self.assertEqual(self.shutdowns, [])

    def test_delegation_reported_before_configuration_and_when_paused_or_disconnected(self):
        self.install()
        self.save(enabled=False, web_arm=INSTALL_ID, revision=2)
        report = self.tick()
        self.assertEqual((report['state'], report['armed'], report['web_arm_id']),
                         ('paused', False, INSTALL_ID))
        self.assertEqual(self.probes, 0)
        (self.data / 'config.json').unlink()
        report = self.tick()
        self.assertEqual((report['state'], report['armed'], report['web_arm_id']),
                         ('unconfigured', False, INSTALL_ID))
        self.save()
        self.sample = (-1, 'OB')
        report = self.tick()
        self.assertEqual((report['state'], report['armed'], report['web_arm_id']),
                         ('disconnected', False, INSTALL_ID))

    def test_fresh_guard_expires_from_start_of_charge_query(self):
        self.approve()
        self.streak(1, 2)

        def slow_guard():
            if self.probes == 4:
                self.now += 7
            return 10, 'OB'

        def slow_publication(fd, cfg, armed, state, *args):
            if state == 'shutdown-requested':
                self.now += 7
            publish(fd, cfg, armed, state, *args)

        self.sample = slow_guard
        publish = self.monitor.publish
        with mock.patch.object(self.monitor, 'publish', slow_publication):
            report = self.tick()
        self.assertEqual(report['low_samples'], 0)
        self.assertEqual(self.shutdowns, [])

    def test_paused_new_revision_failure_restart_and_elapsed_gap_clear_streak(self):
        self.streak(1, 2)
        self.save(revision=1)
        self.streak(1, 2)
        self.assertEqual(self.tick(delta=120)['low_samples'], 1)
        self.monitor = self.new_monitor()
        self.streak(1, 2)
        self.save(enabled=False, revision=2)
        probes = self.probes
        report = self.tick()
        self.assertEqual((report['state'], report['low_samples'], report['revision']), ('paused', 0, 2))
        self.assertEqual(self.probes, probes)
        self.save(revision=3)
        self.streak(1, 2)

        def bad_sample():
            raise ValueError('remote private data')

        self.sample = bad_sample
        report = self.tick()
        self.assertEqual((report['state'], report['charge'], report['low_samples']), ('disconnected', None, 0))
        self.assertNotIn('remote private data', json.dumps(report))
        self.sample = (10, 'OB')
        self.streak(1)

    def test_non_battery_or_ambiguous_status_does_not_count(self):
        for status in ('OL', 'OB OL', 'OB CAL', 'OB CHRG', 'OB FSD', 'OB NOCOMM',
                       'OB UNKNOWN', 'NOB', '', 'OB OB'):
            with self.subTest(status=status):
                self.sample = (10, status)
                self.streak(0)
        self.sample = (20.1, 'OB')
        self.streak(0)

    def test_cannot_shutdown_without_writable_status_and_readable_config(self):
        self.approve()
        self.streak(1, 2)
        # A directory at the publication target makes atomic replacement fail, even as root.
        (self.data / 'status.json').unlink()
        (self.data / 'status.json').mkdir()
        with mock.patch.object(self.mod.sys, 'stderr') as stderr:
            self.monitor.tick()
        stderr.write.assert_any_call('NUT monitor: app data unavailable')
        self.assertEqual(self.shutdowns, [])
        (self.data / 'status.json').rmdir()
        self.streak(1)
        (self.data / 'config.json').unlink()
        report = self.tick()
        self.assertEqual((report['state'], report['revision'], report['low_samples']),
                         ('unconfigured', None, 0))
        self.assertEqual(self.shutdowns, [])

    def test_poweroff_requests_only_the_fixed_graceful_command(self):
        # Never launch systemctl in a test, even if the runner is root.
        with mock.patch.object(self.mod.subprocess, 'run') as run:
            self.mod._poweroff()
        self.assertEqual(run.call_args.args[0], ['/usr/bin/systemctl', 'poweroff'])
        self.assertNotIn('shell', run.call_args.kwargs)


class ArmTests(unittest.TestCase):
    def test_only_protected_root_owned_regular_marker_grants_delegation(self):
        monitor = load_monitor()
        simulate_root(self)
        with tempfile.TemporaryDirectory() as parent:
            directory = pathlib.Path(parent) / 'host'
            directory.mkdir(mode=0o700)
            marker = directory / 'armed'
            read = monitor.web_arm_id
            self.assertIsNone(read(marker))
            os.mkfifo(marker)
            self.assertIsNone(read(marker))
            marker.unlink()
            marker.symlink_to('/dev/null')
            self.assertIsNone(read(marker))
            marker.unlink()
            marker.touch(mode=0o600)
            self.assertIsNone(read(marker))
            marker.write_text(INSTALL_ID + '\n')
            self.assertEqual(read(marker), INSTALL_ID)
            with mock.patch.object(os, 'geteuid', return_value=1):
                self.assertIsNone(read(marker))
            alias = directory / 'alias'
            os.link(marker, alias)
            self.assertIsNone(read(marker))
            alias.unlink()
            marker.chmod(0o666)
            self.assertIsNone(read(marker))
            marker.chmod(0o600)
            directory.chmod(0o777)
            self.assertIsNone(read(marker))

    def test_old_or_malformed_marker_does_not_grant_delegation(self):
        monitor = load_monitor()
        simulate_root(self)
        with tempfile.TemporaryDirectory() as directory:
            marker = pathlib.Path(directory) / 'armed'
            for raw in (b'', b'ups.local my-ups 3493 20\n', INSTALL_ID.encode(),
                        (INSTALL_ID.upper() + '\n').encode(), (INSTALL_ID + '\r\n').encode(),
                        (INSTALL_ID + '\n\n').encode(), b'\xff' * 32 + b'\n'):
                with self.subTest(raw=raw):
                    marker.write_bytes(raw)
                    self.assertIsNone(monitor.web_arm_id(marker))

    def test_marker_and_parent_must_both_belong_to_root(self):
        monitor = load_monitor()
        simulate_root(self)
        root_fstat = os.fstat
        with tempfile.TemporaryDirectory() as directory:
            marker = pathlib.Path(directory) / 'armed'
            marker.write_text(INSTALL_ID + '\n')
            for unowned in (marker, marker.parent):
                inode = unowned.stat().st_ino

                def fstat(fd, inode=inode):
                    info = root_fstat(fd)
                    return stat_with_owner(info, 1000) if info.st_ino == inode else info

                with self.subTest(path=unowned), mock.patch.object(os, 'fstat', side_effect=fstat):
                    self.assertIsNone(monitor.web_arm_id(marker))

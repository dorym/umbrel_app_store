import contextlib
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
import http.client
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import re
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode


APP = Path(__file__).resolve().parents[1] / 'leoparm-nut'
DASHBOARD_PASSWORD = 'a' * 64
AUTH = 'Basic ' + b64encode(('admin:' + DASHBOARD_PASSWORD).encode()).decode()


def load_source(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: module}):
        loader.exec_module(module)
    return module


class DashboardHTTPTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue((APP / 'dashboard.py.template').is_file(), 'dashboard template not implemented')
        self.monitor = load_source('monitor', APP / 'monitor.py.template')
        with patch.dict(sys.modules, {'monitor': self.monitor}):
            self.dashboard = load_source('nut_dashboard', APP / 'dashboard.py.template')
        stack = self.enterContext(contextlib.ExitStack())
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.data = root / 'data'
        self.data.mkdir()
        self.package = root / 'package'
        self.package.mkdir()
        self.server = self.dashboard.make_server('127.0.0.1', 0, self.data, self.package,
                                                 password=DASHBOARD_PASSWORD)
        stack.callback(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        worker.start()
        stack.callback(worker.join, 2)
        stack.callback(self.server.shutdown)

    def request(self, method='GET', path='/', body=None, headers=None, *, authenticate=True):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            request_headers = {'Authorization': AUTH} if authenticate else {}
            request_headers.update(headers or {})
            connection.request(method, path, body, request_headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read().decode('utf-8')
        finally:
            connection.close()

    def test_first_visit_shows_paused_defaults_without_writing(self):
        status, headers, page = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn('Paused', page)
        self.assertIn('Disconnected', page)
        self.assertIn('name="host" value=""', page)
        self.assertIn('name="ups" value=""', page)
        self.assertIn('name="port" value="3493"', page)
        self.assertIn('name="threshold" value="20"', page)
        self.assertIn('name="csrf"', page)
        self.assertFalse((self.data / 'config.json').exists())

    def test_direct_requests_without_dashboard_password_are_denied(self):
        status, headers, body = self.request(authenticate=False)
        self.assertEqual(status, 401)
        self.assertIn('Basic', headers['WWW-Authenticate'])
        self.assertNotIn('csrf', body)
        self.assertEqual(self.request('GET', '/downloads/install.sh', authenticate=False)[0], 401)
        self.assertEqual(self.request('POST', '/settings', authenticate=False)[0], 401)
        self.assertEqual(self.request(headers={'Authorization': 'Basic invalid'})[0], 401)
        self.assertFalse((self.data / 'config.json').exists())

    def form(self, **overrides):
        page = self.request()[2]
        token = re.search(r'name="csrf" value="([^"]+)"', page)
        assert token is not None
        revision = re.search(r'name="revision" value="([0-9]+)"', page)
        assert revision is not None
        return {'csrf': token[1], 'revision': revision[1], 'host': 'ups.lan', 'ups': 'main', 'port': '3493',
                'threshold': '20', 'enabled': '1', **overrides}

    def submit(self, form, headers=None):
        return self.request('POST', '/settings', urlencode(form),
                            {'Content-Type': 'application/x-www-form-urlencoded', **(headers or {})})

    def stored(self):
        return json.loads((self.data / 'config.json').read_text())

    def test_save_enables_and_pause_increments_revision(self):
        status, headers, _ = self.submit(self.form())
        self.assertEqual(status, 303)
        self.assertEqual(headers['Location'], '/')
        self.assertEqual(self.stored(), {'host': 'ups.lan', 'ups': 'main', 'port': 3493,
                                         'threshold': 20, 'enabled': True, 'revision': 1})
        self.assertIn('Active', self.request()[2])

        paused = self.form()
        del paused['enabled']
        self.assertEqual(self.submit(paused)[0], 303)
        self.assertFalse(self.stored()['enabled'])
        self.assertEqual(self.stored()['revision'], 2)
        self.assertIn('Paused', self.request()[2])

    def test_bad_or_missing_csrf_cannot_change_config(self):
        form = self.form(csrf='invalid')
        self.assertEqual(self.submit(form)[0], 403)
        del form['csrf']
        self.assertEqual(self.submit(form)[0], 403)
        self.assertFalse((self.data / 'config.json').exists())

    def test_bad_settings_leave_previous_revision_untouched(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        before = self.stored()
        bad = self.form(port='65536')
        self.assertEqual(self.submit(bad)[0], 400)
        self.assertEqual(self.stored(), before)

    def test_body_length_and_form_type_are_bounded(self):
        self.assertEqual(self.request('POST', '/settings', 'x' * 8193,
                                      {'Content-Type': 'application/x-www-form-urlencoded'})[0], 413)
        self.assertEqual(self.request('POST', '/settings', '{}',
                                      {'Content-Type': 'application/json'})[0], 415)
        self.assertFalse((self.data / 'config.json').exists())

    def test_concurrent_saves_accept_only_one_writer_at_same_revision(self):
        forms = [self.form(threshold=str(i)) for i in range(20, 26)]
        with ThreadPoolExecutor(max_workers=len(forms)) as pool:
            responses = list(pool.map(self.submit, forms))
        self.assertEqual(sorted(response[0] for response in responses), [303] + [409] * (len(forms) - 1))
        self.assertEqual(self.stored()['revision'], 1)

    def test_stale_form_cannot_undo_an_acknowledged_pause(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        old = self.form()
        pause = self.form()
        del pause['enabled']
        self.assertEqual(self.submit(pause)[0], 303)
        self.assertEqual(self.submit(old)[0], 409)
        self.assertFalse(self.stored()['enabled'])

    def status_sample(self, **overrides):
        self.monitor.write_json(self.data, 'status.json', {
            'timestamp': time.time(), 'state': 'monitoring', 'charge': 17,
            'ups_status': 'OB', 'low_samples': 2, 'armed': True, 'revision': 1,
            **overrides,
        })

    def test_fresh_status_displays_monitor_sample(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.status_sample(charge=17.5, ups_status='OB <tag>')
        page = self.request()[2]
        self.assertIn('Connected', page)
        self.assertIn('17.5%', page)
        self.assertIn('OB &lt;tag&gt;', page)
        self.assertNotIn('OB <tag>', page)
        self.assertIn('Armed', page)
        self.assertNotIn('Configuration pending', page)

    def test_stale_status_retains_last_known_sample(self):
        self.status_sample(timestamp=time.time() - 600)
        page = self.request()[2]
        self.assertIn('Stale', page)
        self.assertIn('17%', page)

    def test_revision_mismatch_marks_configuration_pending(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.status_sample(revision=0)
        self.assertIn('Configuration pending', self.request()[2])

    def test_invalid_status_distinguishable_from_disconnected(self):
        (self.data / 'status.json').write_text('{')
        self.assertIn('Invalid status', self.request()[2])
        self.status_sample(state='disconnected', charge=None, ups_status=None, armed=False)
        self.assertIn('Disconnected', self.request()[2])

    def test_paused_monitor_is_not_reported_as_disconnected(self):
        self.status_sample(state='paused', charge=None, ups_status=None, armed=False, revision=0)
        page = self.request()[2]
        self.assertIn('Paused: the host monitor is not polling the UPS.', page)
        self.assertNotIn('Disconnected', page)

    def test_host_monitor_consumes_saved_config_and_publishes_live_status(self):
        class NutFixture(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                for variable, value in ((b'battery.charge', b'42'), (b'ups.status', b'OL')):
                    if self.rfile.readline() != b'GET VAR main ' + variable + b'\n':
                        return
                    self.wfile.write(b'VAR main ' + variable + b' "' + value + b'"\n')

        monitor = self.monitor.Monitor(self.data, str(self.data.parent / 'absent-arm-marker'))
        monitor.tick()
        self.assertIn('unconfigured', self.request()[2])
        self.assertNotIn('Configuration pending', self.request()[2])

        with socketserver.TCPServer(('127.0.0.1', 0), NutFixture) as nut:
            nut.timeout = 3
            port = str(nut.server_address[1])
            self.assertEqual(self.submit(self.form(host='127.0.0.1', port=port))[0], 303)
            self.assertIn('Configuration pending', self.request()[2])
            worker = threading.Thread(target=nut.handle_request)
            worker.start()
            try:
                monitor.tick()
            finally:
                worker.join(4)

        page = self.request()[2]
        self.assertIn('Connected', page)
        self.assertIn('42%', page)
        self.assertIn('Disarmed (dry run)', page)
        self.assertNotIn('Configuration pending', page)

    def test_invalid_config_displays_paused_without_reflecting_input(self):
        self.monitor.write_json(self.data, 'config.json', {'host': '<script>bad</script>'})
        page = self.request()[2]
        self.assertIn('Invalid or unreadable settings', page)
        self.assertIn('Paused', page)
        self.assertNotIn('<script>bad</script>', page)

    def test_host_setup_lists_immutable_downloads_and_host_instructions(self):
        page = self.request()[2]
        self.assertIn('host terminal', page)
        self.assertIn('sudo /bin/sh ./install.sh', page)
        self.assertIn('/home/umbrel/umbrel/app-data/leoparm-nut/data', page)
        self.assertIn('https://github.com/dorym/umbrel_app_store/blob/main/docs/nut.md', page)
        for name in ('monitor.py', 'install.sh', 'pre-start', 'leoparm-nut-monitor.service'):
            with self.subTest(name=name):
                payload = f'Packaged {name}\n'
                (self.package / name).write_text(payload)
                (self.data / name).write_text(f'Untrusted {name}\n')
                path = '/downloads/' + name
                self.assertIn(f'href="{path}"', page)
                status, headers, body = self.request('GET', path)
                self.assertEqual(status, 200)
                self.assertEqual(headers['Content-Disposition'], f'attachment; filename="{name}"')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(body, payload)

    def test_downloads_never_serve_other_paths_or_shared_data(self):
        (self.data / 'install.sh').write_text('untrusted')
        (self.package / 'install.sh').symlink_to(self.data / 'install.sh')
        (self.package / 'config.json').write_text('not a download')
        for path in ('/downloads/install.sh', '/downloads/config.json', '/downloads/../install.sh',
                     '/downloads/%2e%2e/install.sh', '/settings', '/monitor.py'):
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 404)
        self.assertEqual(self.request('POST', '/downloads/monitor.py', '')[0], 404)

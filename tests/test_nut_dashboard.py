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
        self.server = self.dashboard.make_server('127.0.0.1', 0, self.data,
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

    def discover(self, form, *, authenticate=True):
        return self.request('POST', '/discover', urlencode(form, doseq=True),
                            {'Content-Type': 'application/x-www-form-urlencoded'},
                            authenticate=authenticate)

    def test_discover_autofills_one_name_without_saving_pending_settings(self):
        commands = []

        class NutFixture(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(1)
                commands.append(self.rfile.readline())
                if commands[-1] == b'LIST UPS\n':
                    self.wfile.write(b'BEGIN LIST UPS\nUPS rack "Local rack"\nEND LIST UPS\n')

        with socketserver.TCPServer(('127.0.0.1', 0), NutFixture) as nut:
            nut.timeout = 2
            port = str(nut.server_address[1])
            form = self.form(host='127.0.0.1', port=port, ups='', threshold='31')
            worker = threading.Thread(target=nut.handle_request)
            worker.start()
            try:
                status, _, page = self.discover(form)
            finally:
                worker.join(3)
        self.assertEqual(status, 200)
        self.assertEqual(commands, [b'LIST UPS\n'])
        self.assertIn('formaction="/discover" formnovalidate', page)
        self.assertIn('Find UPS names', page)
        for name, value in {'host': '127.0.0.1', 'port': port, 'ups': 'rack',
                            'threshold': '31', 'revision': '0'}.items():
            self.assertIn(f'name="{name}" value="{value}"', page)
        self.assertIn('name="enabled" value="1" checked', page)
        self.assertIn('UPS monitoring setting: <strong>Paused</strong>', page)
        self.assertFalse((self.data / 'config.json').exists())

    def test_discover_offers_multiple_escaped_names_and_keeps_manual_entry(self):
        form = self.form(ups='manual\"<ups>', threshold='')
        del form['enabled']
        with patch.object(self.monitor, 'discover_ups', return_value=['rack-a', 'rack\"<b>']):
            status, _, page = self.discover(form)
        self.assertEqual(status, 200)
        self.assertIn('name="ups" value="manual&quot;&lt;ups&gt;"', page)
        self.assertIn('list="ups-names"', page)
        self.assertIn('<datalist id="ups-names">', page)
        self.assertIn('<option value="rack-a">', page)
        self.assertIn('<option value="rack&quot;&lt;b&gt;">', page)
        self.assertNotIn('rack\"<b>', page)
        self.assertNotIn('name="enabled" value="1" checked', page)
        self.assertIn('name="threshold" value=""', page)

    def test_discover_empty_result_suggests_manual_entry(self):
        with patch.object(self.monitor, 'discover_ups', return_value=[]):
            status, _, page = self.discover(self.form(ups='manual'))
        self.assertEqual(status, 200)
        self.assertIn('No UPS names found', page)
        self.assertIn('enter a UPS name manually', page)
        self.assertIn('name="ups" value="manual"', page)

    def test_discover_requires_authentication_and_csrf_before_lookup(self):
        form = self.form()
        with patch.object(self.monitor, 'discover_ups') as lookup:
            self.assertEqual(self.request('GET', '/discover')[0], 404)
            self.assertEqual(self.discover(form, authenticate=False)[0], 401)
            self.assertEqual(self.discover(dict(form, csrf='invalid'))[0], 403)
            del form['csrf']
            self.assertEqual(self.discover(form)[0], 403)
        lookup.assert_not_called()

    def test_discover_requires_explicit_host_and_valid_port(self):
        with patch.object(self.monitor, 'discover_ups') as lookup:
            self.assertEqual(self.discover(self.form(host=' '))[0], 400)
            self.assertEqual(self.discover(self.form(port=''))[0], 400)
            self.assertEqual(self.discover(self.form(port='65536'))[0], 400)
            self.assertEqual(self.discover(self.form(host=['one.lan', 'two.lan']))[0], 400)
        lookup.assert_not_called()

    def test_discovery_failure_hides_network_details_and_preserves_draft(self):
        form = self.form(host='ups\"<tag>', ups='manual', threshold='31')
        with patch.object(self.monitor, 'discover_ups', side_effect=ValueError('private error')):
            status, _, page = self.discover(form)
        self.assertEqual(status, 400)
        self.assertIn('Check host connectivity or enter a UPS name manually', page)
        self.assertNotIn('private error', page)
        self.assertIn('name="host" value="ups&quot;&lt;tag&gt;"', page)
        self.assertIn('name="ups" value="manual"', page)
        self.assertIn('name="threshold" value="31"', page)

    def test_discovery_does_not_refresh_revision_if_settings_change_during_lookup(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        draft = self.form(ups='')
        pause = self.form()
        del pause['enabled']

        def pause_during_discovery(host, port):
            self.assertEqual(self.submit(pause)[0], 303)
            return ['rack']

        with patch.object(self.monitor, 'discover_ups', side_effect=pause_during_discovery):
            status, _, page = self.discover(draft)
        self.assertEqual(status, 409)
        self.assertIn('Settings changed since this page loaded', page)
        revision = re.search(r'name="revision" value="([0-9]+)"', page)
        assert revision is not None
        self.assertEqual(revision[1], draft['revision'])
        self.assertEqual(self.submit(dict(draft, revision=revision[1], ups='rack'))[0], 409)
        self.assertFalse(self.stored()['enabled'])

    def stored(self):
        return json.loads((self.data / 'config.json').read_text())

    def arming_form(self, action):
        page = self.request()[2]
        action_form = re.search(rf'<form method="post" action="/{action}">(.*?)</form>', page, re.S)
        fields = action_form[1] if action_form else page
        form = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]+)">', fields))
        if action == 'arm':
            form['confirm'] = '1'
        return form

    def arming_post(self, action, *, authenticate=True, form=None, updates=None, **overrides):
        form = dict(self.arming_form(action) if form is None else form)
        form.update(updates or {})
        form.update(overrides)
        return self.request('POST', f'/{action}', urlencode(form, doseq=True),
                            {'Content-Type': 'application/x-www-form-urlencoded'},
                            authenticate=authenticate)

    def online_sample(self, **overrides):
        fingerprint = None
        if (self.data / 'config.json').exists():
            cfg = self.monitor.config(self.stored())
            fingerprint = self.monitor.config_fingerprint(cfg)
        self.status_sample(**{'state': 'not-on-battery', 'charge': 98,
                              'ups_status': 'OL', 'low_samples': 0, 'armed': False,
                              'web_arm_id': 'e' * 32, 'config_fingerprint': fingerprint, **overrides})

    def test_arm_rejects_previous_ups_report_after_revision_reuse(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        confirmation = self.arming_form('arm')
        replacement = dict(self.stored(), ups='backup')
        self.monitor.write_json(self.data, 'config.json', replacement)

        self.assertEqual(self.arming_post('arm', form=confirmation)[0], 409)
        self.assertEqual(self.stored(), replacement)
        page = self.request()[2]
        self.assertNotIn('action="/arm"', page)
        self.assertIn('Configuration pending', page)

    def test_arm_rejects_previous_ups_confirmation_after_revision_reuse(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        confirmation = self.arming_form('arm')
        replacement = dict(self.stored(), ups='backup')
        self.monitor.write_json(self.data, 'config.json', replacement)
        self.online_sample()

        self.assertEqual(self.arming_post('arm', form=confirmation)[0], 409)
        self.assertEqual(self.stored(), replacement)
        self.assertEqual(self.arming_post('arm')[0], 303)

    def test_arm_rejects_previous_install_confirmation_after_reinstall(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        confirmation = self.arming_form('arm')
        before = self.stored()
        self.online_sample(web_arm_id='d' * 32)

        self.assertEqual(self.arming_post('arm', form=confirmation)[0], 409)
        self.assertEqual(self.stored(), before)
        self.assertEqual(self.arming_post('arm')[0], 303)
        self.assertEqual(self.stored()['web_arm'], 'd' * 32)

    def test_confirmed_arm_uses_host_id_and_only_changes_arming_and_revision(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        before = self.stored()

        status, headers, _ = self.arming_post('arm')

        self.assertEqual(status, 303)
        self.assertEqual(headers['Location'], '/')
        self.assertEqual(self.stored(), dict(before, web_arm='e' * 32, revision=2))

    def test_arm_rejects_missing_confirmation_proof_even_with_checked_box_and_csrf(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        before = self.stored()
        form = self.arming_form('arm')
        form.pop('arm_proof', None)
        self.assertEqual(self.arming_post('arm', form=form)[0], 400)
        self.assertEqual(self.stored(), before)

    def test_arm_requires_explicit_confirmation_and_rejects_browser_supplied_id(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        before = self.stored()
        for payload in ({'confirm': []}, {'confirm': '0'}, {'confirm': ['1', '1']},
                        {'arm_proof': 'not-a-digest'}, {'arm_proof': ['0' * 64, '1' * 64]},
                        {'web_arm_id': 'e' * 32}, {'web_arm': 'e' * 32}):
            with self.subTest(payload=payload):
                self.assertEqual(self.arming_post('arm', updates=payload)[0], 400)
                self.assertEqual(self.stored(), before)

    def test_arm_rechecks_current_host_health_and_install_id_on_submission(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        confirmation = self.arming_form('arm')
        before = self.stored()
        for report in ({'timestamp': time.time() - 61}, {'timestamp': time.time() + 60},
                       {'revision': 0}, {'revision': True}, {'revision': 2},
                       {'state': 'disconnected'}, {'ups_status': 'OB'}, {'ups_status': 'OL OB'},
                       {'ups_status': 'OL CAL'}, {'ups_status': 'XOL'}, {'charge': None},
                       {'web_arm_id': None}, {'web_arm_id': 'E' * 32},
                       {'web_arm_id': 'e' * 31}, {'web_arm_id': 'e' * 32 + '\n'},
                       {'web_arm_id': 1}, {'config_fingerprint': None},
                       {'config_fingerprint': '0' * 64}):
            with self.subTest(report=report):
                self.online_sample(**report)
                self.assertNotIn('action="/arm"', self.request()[2])
                self.assertEqual(self.arming_post('arm', form=confirmation)[0], 409)
                self.assertEqual(self.stored(), before)

    def test_arm_requires_saved_and_enabled_settings(self):
        self.online_sample(revision=0)
        self.assertEqual(self.arming_post('arm', arm_proof='0' * 64)[0], 409)
        self.assertFalse((self.data / 'config.json').exists())
        settings = self.form()
        del settings['enabled']
        self.assertEqual(self.submit(settings)[0], 303)
        self.online_sample()
        self.assertEqual(self.arming_post('arm', arm_proof='0' * 64)[0], 409)
        self.assertNotIn('web_arm', self.stored())

    def test_save_clears_request_even_if_caller_passes_arm_field(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        self.assertEqual(self.arming_post('arm')[0], 303)
        values = self.stored()
        self.server.save_settings(dict(values, threshold=33), expected_revision=2)
        self.assertNotIn('web_arm', self.stored())
        self.assertEqual(self.stored()['revision'], 3)
        self.assertEqual(self.stored()['threshold'], 33)

    def test_pause_clears_request_even_when_host_report_is_stale(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        self.assertEqual(self.arming_post('arm')[0], 303)
        self.online_sample(timestamp=time.time() - 600, revision=2, armed=True)
        settings = self.form()
        del settings['enabled']
        self.assertEqual(self.submit(settings)[0], 303)
        self.assertNotIn('web_arm', self.stored())
        self.assertFalse(self.stored()['enabled'])

    def test_concurrent_arm_and_settings_save_share_revision_check(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        confirmation = self.arming_form('arm')
        edited = self.form(threshold='29')
        with ThreadPoolExecutor(max_workers=2) as pool:
            arm = pool.submit(self.arming_post, 'arm', form=confirmation)
            save = pool.submit(self.submit, edited)
        self.assertEqual(sorted((arm.result()[0], save.result()[0])), [303, 409])
        stored = self.stored()
        self.assertEqual(stored['revision'], 2)
        if arm.result()[0] == 303:
            self.assertEqual(stored['threshold'], 20)
            self.assertEqual(stored['web_arm'], 'e' * 32)
        else:
            self.assertEqual(stored['threshold'], 29)
            self.assertNotIn('web_arm', stored)

    def test_disarm_clears_request_even_without_a_host_report(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        self.assertEqual(self.arming_post('arm')[0], 303)
        before = self.stored()
        (self.data / 'status.json').unlink()

        self.assertEqual(self.arming_post('disarm')[0], 303)

        del before['web_arm']
        self.assertEqual(self.stored(), dict(before, revision=3))

    def test_arming_routes_require_auth_csrf_and_current_revision(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        for action in ('arm', 'disarm'):
            with self.subTest(action=action):
                before = self.stored()
                self.assertEqual(self.request('GET', f'/{action}')[0], 404)
                self.assertEqual(self.arming_post(action, authenticate=False)[0], 401)
                self.assertEqual(self.arming_post(action, csrf=[])[0], 403)
                self.assertEqual(self.arming_post(action, csrf='invalid')[0], 403)
                self.assertEqual(self.arming_post(action, revision=[])[0], 400)
                self.assertEqual(self.arming_post(action, revision=['1', '2'])[0], 400)
                self.assertEqual(self.arming_post(action, revision='0')[0], 409)
                self.assertEqual(self.stored(), before)
            if action == 'arm':
                self.assertEqual(self.arming_post('arm')[0], 303)

    def test_arm_confirmation_and_disarm_ui_distinguish_request_from_report(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        page = self.request()[2]
        self.assertIn('action="/arm"', page)
        self.assertIn('type="checkbox" name="confirm" value="1" required', page)
        self.assertNotIn('e' * 32, page)
        self.assertIn('No web arm request', page)
        self.assertEqual(self.arming_post('arm')[0], 303)

        page = self.request()[2]
        self.assertIn('Arm request pending', page)
        self.assertIn('<dt>Last reported arming</dt><dd>Disarmed (dry run)</dd>', page)
        self.assertIn('action="/disarm"', page)
        self.assertNotIn('action="/arm"', page)

        self.online_sample(revision=2, armed=True)
        page = self.request()[2]
        self.assertIn('Arm request acknowledged', page)
        self.assertIn('<dt>Last reported arming</dt><dd>Armed</dd>', page)

        (self.data / 'status.json').unlink()
        self.assertIn('action="/disarm"', self.request()[2])

    def test_legacy_monitor_has_upgrade_link_and_no_arm_action(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.status_sample(state='not-on-battery', charge=98, ups_status='OL',
                           low_samples=0, armed=True)
        page = self.request()[2]
        self.assertNotIn('action="/arm"', page)
        self.assertIn('one-time host installer upgrade', page)
        self.assertIn('href="#host-monitor-install"', page)
        self.assertIn('id="host-monitor-install"', page)
        self.assertIn('saving settings might not disarm automatic shutdown', page)
        self.assertIn('verify the host reports paused', page)
        self.assertNotIn('Saving settings disarms automatic shutdown', page)

        paused = self.form()
        del paused['enabled']
        self.assertEqual(self.submit(paused)[0], 303)
        page = self.request()[2]
        self.assertIn('UPS monitoring setting: <strong>Paused</strong>', page)
        self.assertIn('<dt>Last reported arming</dt><dd>Armed</dd>', page)
        self.assertIn('Configuration pending', page)
        self.status_sample(state='paused', charge=None, ups_status=None, low_samples=0,
                           armed=False, revision=2)
        self.assertIn('Paused: the host monitor is not polling the UPS.', self.request()[2])

    def test_discovery_draft_cannot_offer_to_arm_current_saved_config(self):
        self.assertEqual(self.submit(self.form())[0], 303)
        self.online_sample()
        self.assertIn('action="/arm"', self.request()[2])
        with patch.object(self.monitor, 'discover_ups', return_value=['another-ups']):
            status, _, page = self.discover(self.form(ups=''))
        self.assertEqual(status, 200)
        self.assertIn('value="another-ups"', page)
        self.assertNotIn('action="/arm"', page)
        self.assertNotIn('web_arm', self.stored())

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

    def test_host_setup_uses_local_payload_in_umbrel_host_terminal(self):
        page = self.request()[2]
        self.assertIn('host terminal', page)
        self.assertIn('cd /home/umbrel/umbrel/app-data/leoparm-nut/payload', page)
        self.assertIn('sudo /bin/sh ./install.sh', page)
        self.assertIn('sudo /bin/sh ./uninstall.sh', page)
        self.assertIn('before uninstalling the app', page)
        self.assertIn('/home/umbrel/umbrel/app-data/leoparm-nut/data', page)
        self.assertIn('https://github.com/dorym/umbrel_app_store/blob/main/docs/nut.md', page)
        self.assertNotIn('/downloads/', page)

    def test_legacy_download_routes_are_not_served(self):
        for name in ('monitor.py', 'install.sh', 'pre-start', 'leoparm-nut-monitor.service'):
            with self.subTest(name=name):
                (self.data / name).write_text('untrusted')
                path = '/downloads/' + name
                self.assertEqual(self.request('GET', path)[0], 404)
                self.assertEqual(self.request('HEAD', path)[0], 404)
                self.assertEqual(self.request('POST', path, '')[0], 404)

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'leoparm-nut'
APP = ROOT / APP_ID
DATA = '/home/umbrel/umbrel/app-data/leoparm-nut/data'
HOOKS = '/home/umbrel/umbrel/custom-hooks'
UNIT = 'leoparm-nut-monitor.service'
PAYLOAD = ('install.sh', 'uninstall.sh', 'pre-start', 'monitor.py', UNIT)


class NutPackageTest(unittest.TestCase):
    def test_registered_with_proxy_only_and_fixed_data_dir(self):
        self.assertTrue((APP / 'umbrel-app.yml').is_file(), 'missing NUT manifest')
        manifest = yaml.safe_load((APP / 'umbrel-app.yml').read_text())
        compose = yaml.safe_load((APP / 'docker-compose.yml').read_text())
        self.assertEqual(manifest['id'], APP_ID)
        self.assertNotIn('storage', manifest)  # Host unit expects internal app-data.
        self.assertNotIn(manifest['port'], [3009, 3057])
        self.assertEqual(set(compose['services']), {'app_proxy', 'server'})
        self.assertEqual(compose['services']['app_proxy']['environment'], {
            'APP_HOST': f'{APP_ID}_server_1', 'APP_PORT': 3000})
        server = compose['services']['server']
        self.assertRegex(server['image'], r'^python:3\.13\.\d+-slim-bookworm@sha256:[a-f0-9]{64}$')
        self.assertTrue(server['read_only'])
        self.assertEqual(server['cap_drop'], ['ALL'])
        self.assertEqual(server['cap_add'], ['DAC_OVERRIDE'])
        self.assertIn('no-new-privileges:true', server['security_opt'])
        self.assertFalse(set(server) & {'ports', 'privileged', 'network_mode', 'pid', 'devices'})
        self.assertEqual(server['volumes'], ['${APP_DATA_DIR}/data:/data'] + [
            f'${{APP_DATA_DIR}}/{name}:/app/{name}:ro'
            for name in ('dashboard.py', 'monitor.py')])
        self.assertEqual(server['environment']['UMBREL_APP_PASSWORD'], '${APP_PASSWORD}')
        self.assertTrue((APP / 'data' / '.gitkeep').is_file())

    def test_app_pre_start_stages_only_rendered_host_payload(self):
        hook = APP / 'hooks' / 'pre-start'
        self.assertTrue(os.access(hook, os.X_OK), 'Umbrel requires an executable app hook')
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            app_data = tmp / 'app data'
            app_data.mkdir()
            for name in (*PAYLOAD, 'dashboard.py', 'anything-else'):
                (app_data / name).write_text(f'rendered {name}\n')
                (app_data / f'{name}.template').write_text('not rendered\n')
            payload = app_data / 'payload'
            env = {**os.environ, 'APP_DATA_DIR': str(app_data)}
            subprocess.run([hook], cwd=tmp, env=env, check=True)
            self.assertEqual({file.name for file in payload.iterdir()}, set(PAYLOAD))
            for name in PAYLOAD:
                self.assertEqual((payload / name).read_bytes(), (app_data / name).read_bytes())
            with (payload / 'install.sh').open() as previous:
                (app_data / 'install.sh').write_text('updated installer\n')
                subprocess.run([hook], cwd=tmp, env=env, check=True)
                self.assertEqual(previous.read(), 'rendered install.sh\n')
            self.assertEqual((payload / 'install.sh').read_text(), 'updated installer\n')

            (app_data / 'install.sh').write_text('incomplete update\n')
            (app_data / 'monitor.py').unlink()
            (app_data / 'monitor.py').symlink_to(app_data / 'anything-else')
            result = subprocess.run([hook], cwd=tmp, env=env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((payload / 'install.sh').read_text(), 'updated installer\n')

    def test_app_pre_start_refuses_symlinked_payload_directory(self):
        hook = APP / 'hooks' / 'pre-start'
        self.assertTrue(hook.is_file(), 'missing staging hook')
        with tempfile.TemporaryDirectory() as directory:
            app_data = Path(directory)
            outside = app_data / 'outside'
            outside.mkdir()
            for name in PAYLOAD:
                (app_data / name).touch()
            (app_data / 'payload').symlink_to(outside, target_is_directory=True)
            result = subprocess.run([hook], env={**os.environ, 'APP_DATA_DIR': directory}, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(list(outside.iterdir()))

    def test_app_pre_start_checks_for_blocked_destinations_before_replacing_files(self):
        hook = APP / 'hooks' / 'pre-start'
        for name in PAYLOAD:
            (self.payload.parent / name).write_text('new bundle\n')
        (self.payload / 'install.sh').write_text('previous bundle\n')
        (self.payload / UNIT).mkdir()
        result = subprocess.run([hook], env={**os.environ, 'APP_DATA_DIR': str(self.payload.parent)},
                                capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.payload / 'install.sh').read_text(), 'previous bundle\n')
        self.assertEqual({item.name for item in self.payload.iterdir()}, {'install.sh', UNIT})

    def test_hook_queues_separate_runtime_systemd_monitor(self):
        self.assertTrue((APP / 'pre-start.template').is_file(), 'missing host hook')
        hook = (APP / 'pre-start.template').read_text()
        unit = (APP / f'{UNIT}.template').read_text()
        self.assertIn(f'/run/systemd/system/{UNIT}', hook)
        self.assertIn(f'start --no-block {UNIT}', hook)
        self.assertNotIn('poweroff', hook)
        self.assertIn(f' --data-dir {DATA} --arm-file {HOOKS}/leoparm-nut/armed', unit)
        self.assertIn('ProtectSystem=strict', unit)
        self.assertIn(f'ReadWritePaths=-{DATA}', unit)

    def test_host_scripts_have_valid_shell_and_resist_envsubst(self):
        for name in ('pre-start', 'install.sh', 'uninstall.sh'):
            filename = APP / f'{name}.template'
            self.assertTrue(filename.is_file(), f'missing {name}')
            subprocess.run(['/bin/sh', '-n', filename], check=True)
        for file in APP.glob('*.template'):
            self.assertNotRegex(file.read_text(), r'\$(?:\{[a-zA-Z_][a-zA-Z_0-9]*\}|[a-zA-Z_][a-zA-Z_0-9]*)', file.name)

    def test_install_preserves_existing_non_nut_hook_and_disarms(self):
        existing = self.hooks / 'pre-start'
        existing.write_text('#!/bin/sh\necho keep me\n')
        self.managed.mkdir(mode=0o700)
        (self.managed / 'armed').touch()
        for name in PAYLOAD:
            if name != 'uninstall.sh':
                self.host_payload(name)
        result = self.run_host_script('install.sh')
        self.assertIn('existing pre-start', result.stdout)
        self.assertIn(f'if [ -x {self.hooks}/leoparm-nut-start ]', result.stdout)
        self.assertEqual(existing.read_text(), '#!/bin/sh\necho keep me\n')
        self.assertTrue((self.managed / 'monitor.py').is_file())
        grant = self.managed / 'armed'
        first = grant.read_text()
        self.assertRegex(first, r'\A[a-f0-9]{32}\n\Z')
        self.assertEqual(grant.stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.hooks / 'leoparm-nut-start').is_file())
        self.run_host_script('install.sh')
        self.assertRegex(grant.read_text(), r'\A[a-f0-9]{32}\n\Z')
        self.assertNotEqual(grant.read_text(), first)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.host = Path(directory.name)
        self.hooks = self.host / 'custom-hooks'
        self.managed = self.hooks / APP_ID
        self.data = self.host / 'app-data' / APP_ID / 'data'
        self.payload = self.data.parent / 'payload'
        self.runtime = self.host / 'systemd'
        for path in (self.data, self.payload, self.runtime, self.hooks):
            path.mkdir(parents=True)
        self.events = self.host / 'systemctl.log'
        self.stop_failure = self.host / 'stop-fails'
        self.drop_ins = self.host / 'drop-ins'
        self.control = self.host / 'systemctl'
        self.control.write_text(f'''#!/bin/sh
case "$1" in
    show)
        case "$2" in
            --property=LoadState)
                if [ -f "{self.runtime / UNIT}" ]; then echo loaded; else echo not-found; fi ;;
            --property=FragmentPath) printf '%s\\n' '{self.runtime / UNIT}' ;;
            --property=DropInPaths)
                if [ -f "{self.drop_ins}" ]; then cat "{self.drop_ins}"; fi ;;
            *) exit 2 ;;
        esac ;;
    stop)
        [ ! -e "{self.managed / 'armed'}" ] && [ ! -e "{self.stop_failure}" ] || exit 3
        [ -f "{self.runtime / UNIT}" ] || exit 4
        echo stop >>"{self.events}" ;;
    daemon-reload)
        if [ -e "{self.runtime / UNIT}" ]; then
            echo reload-present >>"{self.events}"
        else
            echo reload-absent >>"{self.events}"
        fi ;;
    start) echo start >>"{self.events}" ;;
    *) exit 2 ;;
esac
''')
        self.control.chmod(0o755)

    def host_payload(self, name):
        source = APP / f'{name}.template'
        self.assertTrue(source.is_file(), f'missing {name}')
        target = self.payload / name
        body = source.read_text()
        if name in ('install.sh', 'uninstall.sh', 'pre-start'):
            body = (body.replace(HOOKS, str(self.hooks)).replace(DATA, str(self.data))
                    .replace('/home/umbrel/umbrel/app-data/leoparm-nut/payload', str(self.payload))
                    .replace('/run/systemd/system', str(self.runtime))
                    .replace(' -o root -g root', '').replace('id -u', 'printf 0')
                    .replace('0:700', f'{os.getuid()}:700').replace('0:600', f'{os.getuid()}:600')
                    .replace('/usr/bin/systemctl', str(self.control)))
        target.write_text(body)
        return target

    def run_host_script(self, name, *, check=True):
        return subprocess.run(['/bin/sh', self.host_payload(name)], cwd=self.payload,
                              text=True, capture_output=True, check=check)

    def install_host_payload(self):
        for name in ('pre-start', 'monitor.py', UNIT):
            self.host_payload(name)
        self.run_host_script('install.sh')
        (self.managed / 'armed').write_text('ups home 3493 25\n')
        self.events.unlink()

    def test_uninstall_disarms_stops_and_removes_the_managed_host_install(self):
        self.install_host_payload()
        config = self.data / 'config.json'
        config.write_text('keep settings\n')
        # App updates can replace the staged bundle without touching the host install.
        for name in ('pre-start', 'monitor.py', UNIT):
            (self.payload / name).write_text(f'new {name}\n')
        result = self.run_host_script('uninstall.sh')
        self.assertEqual(self.events.read_text().splitlines(), ['stop', 'reload-absent'])
        self.assertFalse((self.runtime / UNIT).exists())
        self.assertFalse(self.managed.exists())
        self.assertFalse((self.hooks / 'pre-start').exists())
        self.assertFalse((self.hooks / 'leoparm-nut-start').exists())
        self.assertEqual(config.read_text(), 'keep settings\n')
        self.assertIn('before', result.stdout)
        self.run_host_script('uninstall.sh')  # absent service/files are fine

    def test_uninstall_removes_v010_host_hooks_and_runtime_unit(self):
        self.managed.mkdir(mode=0o700)
        for path in (self.hooks / 'pre-start', self.hooks / 'leoparm-nut-start'):
            path.write_bytes((APP / 'pre-start.template').read_bytes())
        for path in (self.managed / UNIT, self.runtime / UNIT):
            path.write_bytes((APP / f'{UNIT}.template').read_bytes())
        self.run_host_script('uninstall.sh')
        self.assertFalse(list(self.hooks.iterdir()))
        self.assertFalse(list(self.runtime.iterdir()))

    def test_uninstall_preserves_unrelated_hook_symlinks_and_modified_files(self):
        hook = self.hooks / 'pre-start'
        original = '#!/bin/sh\necho keep me\n'
        hook.write_text(original)
        self.install_host_payload()
        keep = self.managed / 'local-note'
        keep.write_text('unrelated\n')
        monitor = self.managed / 'monitor.py'
        monitor.unlink()
        monitor.symlink_to(keep)
        helper = self.hooks / 'leoparm-nut-start'
        helper.write_text('locally edited helper\n')
        result = self.run_host_script('uninstall.sh', check=False)
        self.assertNotEqual(result.returncode, 0)

        self.assertEqual(hook.read_text(), original)
        self.assertTrue(monitor.is_symlink())
        self.assertEqual(keep.read_text(), 'unrelated\n')
        self.assertEqual(helper.read_text(), 'locally edited helper\n')
        self.assertFalse((self.runtime / UNIT).exists())

    def test_uninstall_retains_helper_until_shared_hook_reference_is_removed(self):
        hook = self.hooks / 'pre-start'
        helper = self.hooks / 'leoparm-nut-start'
        original = '#!/bin/sh\nset -e\necho keep me\n'
        with_reference = f'{original}/bin/sh {helper}\necho keep this too\n'
        hook.write_text(with_reference)
        self.install_host_payload()
        result = self.run_host_script('uninstall.sh', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('leoparm-nut-start', result.stderr)
        self.assertTrue(helper.is_file())
        self.assertEqual(hook.read_text(), with_reference)
        self.assertFalse((self.managed / 'armed').exists())
        hook.write_text(original)
        self.run_host_script('uninstall.sh')
        self.assertFalse(helper.exists())
        self.assertEqual(hook.read_text(), original)

    def test_uninstall_does_not_stop_service_with_local_drop_ins(self):
        self.install_host_payload()
        self.drop_ins.write_text('/etc/systemd/system/leoparm-nut-monitor.service.d/local.conf\n')
        result = self.run_host_script('uninstall.sh', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('drop-in', result.stderr)
        self.assertTrue((self.runtime / UNIT).exists())
        self.assertFalse((self.managed / 'armed').exists())
        self.assertFalse(self.events.exists())

    def test_uninstall_will_not_remove_files_if_systemctl_stop_fails(self):
        self.install_host_payload()
        self.stop_failure.touch()
        self.assertNotEqual(self.run_host_script('uninstall.sh', check=False).returncode, 0)
        self.assertFalse((self.managed / 'armed').exists())
        self.assertTrue((self.runtime / UNIT).is_file())
        self.assertTrue((self.managed / 'monitor.py').is_file())
        self.assertFalse(self.events.exists())

    def test_uninstall_refuses_unverified_runtime_unit(self):
        self.install_host_payload()
        unit = self.runtime / UNIT
        unit.write_text('local unit\n')
        (self.payload / UNIT).write_bytes(unit.read_bytes())  # not an ownership proof
        result = self.run_host_script('uninstall.sh', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(unit.read_text(), 'local unit\n')
        self.assertFalse((self.managed / 'armed').exists())
        self.assertFalse(self.events.exists())

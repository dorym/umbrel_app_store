import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'leoparm-nut'
APP = ROOT / APP_ID
DATA = '/home/umbrel/umbrel/app-data/leoparm-nut/data'
HOOKS = '/home/umbrel/umbrel/custom-hooks'
UNIT = 'leoparm-nut-monitor.service'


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
            for name in ('dashboard.py', 'monitor.py', 'install.sh', 'pre-start', UNIT)])
        self.assertTrue((APP / 'data' / '.gitkeep').is_file())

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
        for name in ('pre-start', 'install.sh'):
            filename = APP / f'{name}.template'
            self.assertTrue(filename.is_file(), f'missing {name}')
            subprocess.run(['/bin/sh', '-n', filename], check=True)
        for file in APP.glob('*.template'):
            self.assertNotRegex(file.read_text(), r'\$(?:\{[a-zA-Z_][a-zA-Z_0-9]*\}|[a-zA-Z_][a-zA-Z_0-9]*)', file.name)

    def test_install_preserves_existing_non_nut_hook_and_disarms(self):
        script = APP / 'install.sh.template'
        self.assertTrue(script.exists(), 'missing host installer')
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            hooks = tmp / 'custom-hooks'
            datadir = tmp / 'app-data' / APP_ID / 'data'
            hooks.mkdir()
            datadir.mkdir(parents=True)
            runtime = tmp / 'systemd'
            runtime.mkdir()
            existing = hooks / 'pre-start'
            existing.write_text('#!/bin/sh\necho keep me\n')
            bundler = tmp / 'install.sh'
            # The command stubs make this a filesystem smoke test, not an OS install.
            bundler.write_text(script.read_text().replace(HOOKS, str(hooks)).replace(DATA, str(datadir))
                               .replace('/run/systemd/system', str(runtime)).replace(' -o root -g root', '')
                               .replace('/usr/bin/systemctl', '/bin/true').replace('id -u', 'printf 0'))
            for name in ('monitor.py', 'pre-start', UNIT):
                body = '#!/bin/sh\nexit 0\n' if name == 'pre-start' else '# placeholder\n'
                (tmp / name).write_text(body)
            (hooks / APP_ID).mkdir(mode=0o700)
            (hooks / APP_ID / 'armed').touch()
            result = subprocess.run(['/bin/sh', bundler], cwd=tmp, text=True, capture_output=True, check=True)
            self.assertIn('existing pre-start', result.stdout)
            self.assertEqual(existing.read_text(), '#!/bin/sh\necho keep me\n')
            self.assertTrue((hooks / APP_ID / 'monitor.py').is_file())
            self.assertFalse((hooks / APP_ID / 'armed').exists())
            self.assertTrue((hooks / 'leoparm-nut-start').is_file())

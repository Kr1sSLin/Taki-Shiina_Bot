"""Offline fixtures only: no systemd, pip, application imports, or business data."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'migrate_taki_nonroot.py'
spec = importlib.util.spec_from_file_location('migration', SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class PureContractTests(unittest.TestCase):
    def test_upgrade_paths_change_but_other_settings_survive(self):
        before = (f'[Service]\nWorkingDirectory={m.OLD}\nExecStart=\n'
                  f'ExecStart={m.OLD}/.venv/bin/python -m uvicorn app:app --port 8080\n'
                  f'Environment=BOT_DATA_DIR={m.SOURCE}\nRestart=on-failure\n')
        after = m.migrate_unit(before)
        self.assertNotIn(str(m.OLD), after)
        self.assertIn(f'ExecStart={m.NEW}/.venv/bin/python', after)
        self.assertIn(f'Environment=BOT_DATA_DIR={m.SOURCE}', after)
        self.assertIn('Restart=on-failure', after)

    def test_unknown_upgrade_layout_rejected(self):
        with self.assertRaises(ValueError):
            m.migrate_unit('[Service]\nExecStart=/other/python app.py\n')

    def test_only_exact_package_pins_accepted(self):
        self.assertEqual(m.pinned_requirements('# snapshot\nfastapi==1.2\npip==26.0\n'), 'fastapi==1.2\npip==26.0\n')
        for invalid in ('', '-e /local/project', 'x @ https://example.test/x.whl', 'x>=1', '--index-url https://example.test'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                m.pinned_requirements(invalid)

    def test_existing_refresh_writer_supports_symlink(self):
        source = SCRIPT.parents[1] / 'Taki_Shiina_Bot/services/auth_store.py'
        m.check_token_writer(source.read_text(encoding='utf-8'))

    def test_atomic_replace_writer_needs_a_different_layout(self):
        with self.assertRaises(ValueError):
            m.check_token_writer('class RefreshTokenStore:\n def _save(self, data):\n  os.replace("temp", self.path)\n')


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.paths = {name: root / name.lower() for name in ('OLD', 'SOURCE', 'NEW', 'DATA', 'CONFIG', 'STATE')}
        self.patches = patch.multiple(m, **self.paths)
        self.patches.start()
        for name in ('OLD', 'SOURCE', 'STATE'):
            self.paths[name].mkdir()
        self.units = root / 'units'
        self.units.mkdir()
        def drop(service, name):
            directory = self.units / service
            directory.mkdir(exist_ok=True)
            return directory / name
        self.drop = patch.object(m, 'drop', side_effect=drop)
        self.drop.start()

    def tearDown(self):
        self.drop.stop()
        self.patches.stop()
        self.temp.cleanup()

    def make_link(self, link, target):
        try:
            link.symlink_to(target)
        except OSError as error:
            self.skipTest(f'Host cannot create fixture symlinks: {error}')

    def test_data_inventory_preserves_tokens_images_and_sqlite_sidecars(self):
        (m.SOURCE / '.env').write_text('fixture-key=not-a-real-secret')
        (m.SOURCE / 'refresh_tokens.json').write_text('{"tokens":[{"tokenHash":"fixture"}]}')
        (m.SOURCE / 'foundation.sqlite3-wal').write_bytes(b'fixture-wal')
        images = m.SOURCE / 'images'
        images.mkdir()
        (images / 'original.bin').write_bytes(b'fixture-image')
        (m.SOURCE / '.venv').mkdir()
        (m.SOURCE / '.venv/irrelevant').write_text('tooling')
        copied = m.copy_payload(m.SOURCE, m.DATA)
        self.assertNotIn('.env', copied)
        self.assertFalse((m.DATA / '.venv').exists())
        self.assertEqual((m.DATA / 'refresh_tokens.json').read_bytes(), (m.SOURCE / 'refresh_tokens.json').read_bytes())
        self.assertEqual((m.DATA / 'foundation.sqlite3-wal').read_bytes(), b'fixture-wal')
        self.assertEqual((m.DATA / 'images/original.bin').read_bytes(), b'fixture-image')

    def test_release_excludes_old_venv_and_private_links(self):
        backend = m.OLD / 'Taki_Shiina_Bot'
        backend.mkdir()
        (backend / 'main.py').write_text('# fixture')
        (backend / '.env').write_text('not copied')
        (backend / 'refresh_tokens.json').write_text('not copied from release')
        (m.OLD / '.venv').mkdir()
        m.copy_payload(m.OLD, m.NEW)
        self.assertTrue((m.NEW / 'Taki_Shiina_Bot/main.py').exists())
        self.assertFalse((m.NEW / 'Taki_Shiina_Bot/.env').exists())
        self.assertFalse((m.NEW / 'Taki_Shiina_Bot/refresh_tokens.json').exists())

    def test_internal_data_links_rebased_and_remain_usable(self):
        (m.SOURCE / 'actual.json').write_text('fixture')
        self.make_link(m.SOURCE / 'alias.json', m.SOURCE / 'actual.json')
        m.copy_payload(m.SOURCE, m.DATA)
        self.assertEqual((m.DATA / 'alias.json').resolve(), m.DATA / 'actual.json')
        self.assertEqual((m.DATA / 'alias.json').read_text(), 'fixture')

    def test_mapping_of_absolute_old_data_link(self):
        with patch.object(type(m.SOURCE), 'resolve', return_value=m.SOURCE / 'actual.json'):
            self.assertEqual(m.mapped_link(m.SOURCE / 'alias.json'), m.DATA / 'actual.json')

    def test_no_overwrite_of_foreign_dropins(self):
        path = m.drop('taki-auth', m.USER_DROP)
        path.write_text('# someone else\nUser=another\n')
        with self.assertRaises(RuntimeError):
            m.write_drop('taki-auth', m.USER_DROP, m.MARKER + '[Service]\nUser=taki\n')
        with self.assertRaises(RuntimeError):
            m.remove_owned('taki-auth', m.USER_DROP)
        self.assertIn('User=another', path.read_text())

    def test_post_commit_rollback_keeps_latest_data(self):
        backend = m.OLD / 'Taki_Shiina_Bot'
        backend.mkdir()
        m.CONFIG.write_text('fixture-config')
        m.DATA.mkdir()
        latest = m.DATA / 'refresh_tokens.json'
        latest.write_text('latest-token-state')
        m.save('applied')
        for service in m.SERVICES:
            (m.STATE / f'{service}.90.original').write_text('[Service]\n# original\n')
            m.write_drop(service, m.USER_DROP, m.MARKER + '[Service]\nUser=taki\n')
        with patch.object(m, 'run', return_value='') as run, patch.object(m, 'health') as health, patch.object(m, 'replace_link') as links:
            m.rollback()
        self.assertEqual(m.phase(), 'rolled-back')
        self.assertEqual(latest.read_text(), 'latest-token-state')
        self.assertIn((backend / 'refresh_tokens.json', latest), [call.args for call in links.call_args_list])
        for service in m.SERVICES:
            self.assertIn(str(m.DATA), m.drop(service, m.DATA_DROP).read_text())
            self.assertFalse(m.drop(service, m.USER_DROP).exists())
            self.assertIn('# original', m.drop(service, '90-tks-controlled-upgrade.conf').read_text())
        health.assert_called_once_with(0)
        self.assertIn(('systemctl', 'stop', *m.SERVICES), [x.args for x in run.call_args_list])

    def test_failed_nonroot_health_rolls_back_without_losing_a_new_write(self):
        m.CONFIG.write_text('same-config')
        (m.SOURCE / '.env').write_text('same-config')
        (m.SOURCE / 'refresh_tokens.json').write_text('old-token-state')
        m.save('prepared')
        for service in m.SERVICES:
            original = '[Service]\n# original\n'
            (m.STATE / f'{service}.90.original').write_text(original)
            (m.STATE / f'{service}.90.new').write_text('[Service]\n# migrated\n')
            m.drop(service, '90-tks-controlled-upgrade.conf').write_text(original)
        def health(uid):
            if uid == 1234:
                (m.DATA / 'refresh_tokens.json').write_text('new-write-before-failure')
                raise RuntimeError('fixture application failure')
        def prop(service, name):
            return {'MainPID': '0', 'ActiveState': 'inactive'}[name]
        with patch.object(m, 'original_preflight'), patch.object(m, 'account', return_value=(1234, 1234)), \
             patch.object(m, 'secure_tree'), patch.object(m, 'run', return_value=''), \
             patch.object(m, 'prop', side_effect=prop), patch.object(m, 'health', side_effect=health), \
             patch.object(m, 'replace_link'), self.assertRaisesRegex(RuntimeError, 'fixture application failure'):
            m.apply()
        self.assertEqual(m.phase(), 'rolled-back')
        self.assertEqual((m.DATA / 'refresh_tokens.json').read_text(), 'new-write-before-failure')
        self.assertEqual((m.SOURCE / 'refresh_tokens.json').read_text(), 'old-token-state')
        for service in m.SERVICES:
            self.assertIn(str(m.DATA), m.drop(service, m.DATA_DROP).read_text())
            self.assertFalse(m.drop(service, m.USER_DROP).exists())

    def test_pre_commit_recovery_does_not_switch_to_partial_data(self):
        m.save('copying')
        with patch.object(m, 'run', return_value=''), patch.object(m, 'health'), patch.object(m, 'data_cutover') as cutover:
            m.rollback()
        cutover.assert_not_called()
        self.assertEqual(m.phase(), 'aborted-before-cutover')
        for service in m.SERVICES:
            self.assertFalse(m.drop(service, m.DATA_DROP).exists())


if __name__ == '__main__':
    unittest.main()

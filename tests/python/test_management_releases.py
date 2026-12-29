"""Local release preparation and compatibility-aware recovery, without systemd."""
from pathlib import Path
import json
import os
import runpy
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
MODULE = runpy.run_path(str(ROOT / 'src/bin/getbible-management-release'))
Releases = MODULE['Releases']
HELPERS = MODULE['HELPERS']
UNITS = MODULE['UNITS']


class ManagementReleasesTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / 'source'
        self.systemd = self.root / 'systemd'
        self.systemd.mkdir()
        self.releases = Releases(self.root / 'management')
        self.make_source()

    def make_source(self):
        source = self.source
        (source / 'src/bin').mkdir(parents=True, exist_ok=True)
        (source / 'src/systemd').mkdir(parents=True, exist_ok=True)
        (source / 'VERSION').write_text('4.0.0\n')
        self.package = source / 'src/apps/telemetry/getbible_telemetry'
        self.package.mkdir(parents=True)
        self.lock = self.package.parent / 'requirements.txt'
        self.lock.write_text('pyarrow==1.2.3\n')
        (self.package / '__init__.py').write_text('')
        self.code = self.package / 'shipper.py'
        self.code.write_text('class Shipper: pass\n')
        (self.package / 'monitor.py').write_text('class Monitor: pass\n')
        (self.package / 'backfill.py').write_text('class Backfill: pass\n')
        for helper in HELPERS:
            (source / 'src/bin' / helper).write_text('#!/usr/bin/env python3\nprint("help")\n')
        for unit in UNITS:
            (source / 'src/systemd' / (unit + '.tmpl')).write_text('[Unit]\nDescription=fixture\n')
            (self.systemd / unit).write_text('old ' + unit)

    def stage(self):
        with self.releases.locked():
            return self.releases.stage(self.source)

    def select(self, candidate):
        with self.releases.locked():
            return self.releases.select(candidate, self.systemd)

    def test_encoder_lock_is_local_to_each_release(self):
        shutil.copyfile(ROOT / 'src/apps/telemetry/getbible_telemetry/encoder.py', self.package / 'encoder.py')
        shutil.copyfile(ROOT / 'src/bin/getbible-shipper', self.source / 'src/bin/getbible-shipper')
        (self.package / 'cli.py').write_text('def main(): pass\n')
        first = self.stage()
        self.select(first)
        self.lock.write_text('# Moving to a new encoder\npyarrow==2.0.0 \\\n    --hash=sha256:abc\n')
        second = self.stage()
        self.assertNotEqual(first, second)
        for release, version in ((first, '1.2.3'), (second, '2.0.0')):
            settings = runpy.run_path(str(release / 'apps/telemetry/getbible_telemetry/encoder.py'))
            target = Path('/usr/lib/getbible-logs') / ('pyarrow-' + version) / sys.implementation.cache_tag
            self.assertEqual(settings['TARGET'], target)
        for invalid in ('', 'pyarrow>=1.0.0', 'pyarrow==../bad', 'pyarrow==1.0.0\npyarrow==2.0.0'):
            self.lock.write_text(invalid)
            with self.assertRaisesRegex(ValueError, 'Expected one exact PyArrow version'):
                self.stage()
        self.assertEqual(first, self.releases.current())

    def test_incomplete_shipper_bundle_is_rejected_before_activation(self):
        previous = self.stage()
        self.select(previous)
        self.releases.finish('current')
        helper = self.source / 'src/bin/getbible-shipper'
        helper.write_text('import missing_shipper_component\n')
        with self.assertRaisesRegex(ValueError, 'import/startup validation failed'):
            self.stage()
        self.assertEqual(previous, self.releases.current())

    def test_missing_lazy_worker_dependency_is_rejected_before_selection(self):
        current = self.stage()
        self.select(current)
        (self.package / 'monitor.py').unlink()
        with self.assertRaisesRegex(ValueError, 'import/startup validation failed: log workers'):
            self.stage()
        self.assertEqual(self.releases.current(), current)

    def test_stage_is_not_activation_and_unchanged_code_reuses_release(self):
        candidate = self.stage()
        self.assertIsNone(self.releases.current())
        self.assertTrue(self.select(candidate))
        self.releases.finish('current')
        (self.source / 'VERSION').write_text('4.0.1\n')
        self.assertEqual(candidate, self.stage())
        self.assertFalse(self.select(candidate))
        self.assertEqual(self.releases.current(), candidate)
        self.assertEqual(json.loads((candidate / 'manifest.json').read_text())['release']['version'], '4.0.0')

    def test_legacy_generation_is_never_a_rollback_target(self):
        old = self.releases.releases / 'previous-release'
        old.mkdir(parents=True)
        (old / 'manifest.json').write_text('{"format":1,"telemetry_schema":3}')
        self.releases.switch(old)
        legacy_state = '{"format":1,"phase":"restoring","candidate":"old"}'
        self.releases.state_file.write_text(legacy_state)
        before = self.releases.state_file.read_bytes()
        MODULE['main'](['recover', '--root', str(self.releases.root), '--systemd', str(self.systemd)])
        self.assertEqual(before, self.releases.state_file.read_bytes())
        with self.assertRaisesRegex(ValueError, 'legacy management'):
            self.releases.rollback(self.systemd)
        candidate = self.stage()
        self.select(candidate)
        self.assertFalse(self.releases.rollback(self.systemd))
        self.assertEqual(self.releases.current(), candidate)
        self.assertTrue(old.is_dir())
        self.assertEqual(json.loads((self.releases.root / 'pre-v4-state.json').read_text()),
                         json.loads(legacy_state))
        self.assertEqual(json.loads(self.releases.state_file.read_text())['phase'], 'recovery-required')

    def test_restrictive_umask_does_not_make_published_code_private(self):
        previous = os.umask(0o077)
        try:
            candidate = self.stage()
            self.select(candidate)
        finally:
            os.umask(previous)
        for directory in (self.releases.root, self.releases.releases, candidate,
                          *(p for p in candidate.rglob('*') if p.is_dir())):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o755, str(directory))
        for member in candidate.rglob('*'):
            if member.is_file():
                self.assertEqual(member.stat().st_mode & 0o444, 0o444, str(member))
                self.assertEqual(member.stat().st_mode & 0o022, 0, str(member))
        self.assertEqual(self.releases.state_file.stat().st_mode & 0o777, 0o600)
        state = json.loads(self.releases.state_file.read_text())
        self.assertEqual(Path(state['unit_backup']).stat().st_mode & 0o777, 0o700)

    def test_validation_imports_do_not_write_private_bytecode(self):
        helper = self.source / 'src/bin/getbible-shipper'
        helper.write_text("import sys\nfrom pathlib import Path\n"
                          "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'apps/telemetry'))\n"
                          "import getbible_telemetry.shipper\n")
        previous = os.umask(0o077)
        try:
            candidate = self.stage()
            self.select(candidate)
        finally:
            os.umask(previous)
        self.assertFalse(list(candidate.rglob('__pycache__')))
        # Older installed roots may have interpreter caches. They are not
        # release inputs and cannot make intact source code look corrupted.
        cache = candidate / 'apps/telemetry/getbible_telemetry/__pycache__'
        cache.mkdir(mode=0o700)
        self.assertEqual(self.stage(), candidate)

    def test_unreadable_retained_code_is_replaced_without_mutating_it(self):
        old = self.stage()
        self.select(old)
        (old / 'bin').chmod(0o700)
        candidate = self.stage()
        self.assertNotEqual(candidate, old)
        self.assertEqual((candidate / 'bin').stat().st_mode & 0o777, 0o755)
        self.assertEqual((old / 'bin').stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.releases.current(), old)

    def test_missing_helpers_and_invalid_python_fail_before_activation(self):
        current = self.stage()
        self.select(current)
        path = self.source / 'src/bin/getbible-shipper'
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.stage()
        self.assertEqual(self.releases.current(), current)
        path.write_text('invalid syntax!')
        with self.assertRaises(SyntaxError):
            self.stage()
        self.assertEqual(self.releases.current(), current)

    def test_tampered_release_is_not_repaired_in_place(self):
        old = self.stage()
        self.select(old)
        member = old / 'bin/getbible-shipper'
        member.write_text(member.read_text() + '# changed\n')
        candidate = self.stage()
        self.assertNotEqual(old, candidate)
        self.assertIn('# changed', member.read_text())
        self.assertEqual(self.releases.current(), old)

    def test_failure_restores_prior_code_and_unit_files(self):
        old = self.stage()
        self.select(old)
        self.releases.finish('current')
        self.code.write_text('class Shipper: version = 2')
        candidate = self.stage()
        self.select(candidate)
        for unit in UNITS:
            (self.systemd / unit).write_text('new ' + unit)
        self.assertTrue(self.releases.rollback(self.systemd))
        self.assertEqual(self.releases.current(), old)
        for unit in UNITS:
            self.assertEqual((self.systemd / unit).read_text(), 'old ' + unit)

    def test_forward_retry_retains_last_verified_recovery_point(self):
        good = self.stage()
        self.select(good)
        self.releases.finish('current')
        self.code.write_text('class Shipper: version = 2')
        bad = self.stage()
        self.select(bad)
        self.releases.finish('failed')
        self.code.write_text('class Shipper: version = 3')
        retry = self.stage()
        self.select(retry)
        self.assertEqual(json.loads(self.releases.state_file.read_text())['previous'], str(good))
        self.assertTrue(self.releases.rollback(self.systemd))
        self.assertEqual(self.releases.current(), good)

    def test_unknown_activation_journal_is_not_discarded(self):
        good = self.stage()
        self.select(good)
        self.releases.finish('current')
        state = json.loads(self.releases.state_file.read_text())
        state['phase'] = 'unexpected'
        self.releases.state_file.write_text(json.dumps(state))
        self.code.write_text('class Shipper: version = 3')
        with self.assertRaises(ValueError):
            self.select(self.stage())
        self.assertEqual(self.releases.current(), good)
        self.assertEqual(json.loads(self.releases.state_file.read_text())['phase'], 'unexpected')

    def test_unknown_journal_and_external_release_paths_fail_closed(self):
        outside = self.root / 'other'
        outside.mkdir()
        with self.assertRaises(ValueError):
            self.select(outside)
        candidate = self.stage()
        self.releases.state_file.write_text('{"format":99,"phase":"current"}')
        with self.assertRaisesRegex(ValueError, 'Unsupported management activation'):
            self.select(candidate)
        self.assertIsNone(self.releases.current())


if __name__ == '__main__':
    unittest.main()

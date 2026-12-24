"""Delivery regressions: fail before touching sealed evidence; mode-specific exports."""
import hashlib
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('package_rc32', ROOT/'tools/package_rc32.py')
pack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack)


def contents(path):
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in path.rglob('*') if p.is_file()}


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.inputs, self.out = self.base/'inputs', self.base/'release'
        self.inputs.mkdir()
        (self.inputs/'evidence.log').write_text('original evidence\n')

    def test_existing_partial_or_sealed_output_rejected_before_any_work(self):
        self.out.mkdir()
        for name in ('evidence.log', 'source.zip', 'SHA256SUMS'):
            (self.out/name).write_text('sealed')
            before = contents(self.base)
            verify = Mock()
            with patch.object(pack.subprocess, 'run') as run, self.assertRaises(FileExistsError):
                pack.package(ROOT, self.inputs, self.out, verify)
            run.assert_not_called()
            verify.assert_not_called()
            self.assertEqual(contents(self.base), before)

    def test_dangling_output_symlink_rejected(self):
        self.out.symlink_to(self.base/'missing')
        with patch.object(pack.subprocess, 'run') as run, self.assertRaises(FileExistsError):
            pack.package(ROOT, self.inputs, self.out, Mock())
        run.assert_not_called()
        self.assertTrue(self.out.is_symlink())

    def test_generated_inputs_rejected(self):
        for name in pack.GENERATED:
            with self.subTest(name=name):
                p = self.inputs/name
                p.write_text('partial')
                before = contents(self.base)
                with patch.object(pack.subprocess, 'run') as run, self.assertRaises(ValueError):
                    pack.package(ROOT, self.inputs, self.out, Mock())
                run.assert_not_called()
                self.assertEqual(contents(self.base), before)
                p.unlink()

    def test_alias_into_inputs_rejected_before_copy_or_tests(self):
        alias = self.base/'alias'
        alias.symlink_to(self.inputs, target_is_directory=True)
        before = contents(self.inputs)
        for out in (self.inputs/'release', alias/'release'):
            with self.subTest(out=out), patch.object(pack.shutil, 'copytree') as copy:
                with patch.object(pack.subprocess, 'run') as run, self.assertRaises(ValueError):
                    pack.package(ROOT, self.inputs, out, Mock())
                copy.assert_not_called()
                run.assert_not_called()
        self.assertEqual(contents(self.inputs), before)
        self.assertEqual({p.name for p in self.inputs.iterdir()}, {'evidence.log'})

    def test_external_alias_uses_canonical_publication_and_lock(self):
        target = self.base/'target'
        target.mkdir()
        alias = self.base/'alias'
        alias.symlink_to(target, target_is_directory=True)
        lock = target/'.release.lock'
        lock.mkdir()
        with patch.object(pack.shutil, 'copytree') as copy, self.assertRaises(FileExistsError):
            pack.package(ROOT, self.inputs, alias/'release', Mock())
        copy.assert_not_called()
        lock.rmdir()
        with patch.object(pack.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 0, 'test result')):
            pack.package(ROOT, self.inputs, alias/'release', lambda stage: {'verified': True})
        self.assertTrue((target/'release/SHA256SUMS').is_file())
        self.assertFalse(lock.exists())

    def test_case_alias_into_inputs_rejected_by_directory_identity(self):
        alias = self.base/'INPUTS'
        if not alias.exists() or not alias.samefile(self.inputs):
            self.skipTest('requires a case-insensitive filesystem')
        (self.inputs/'child').mkdir()
        before = contents(self.inputs)
        for inputs, out in ((self.inputs, alias/'release'),
                            (self.inputs, alias/'child/release'),
                            (alias, self.inputs/'release')):
            with self.subTest(inputs=inputs, out=out):
                with patch.object(pack.Path, 'mkdir') as mkdir:
                    with patch.object(pack.shutil, 'copytree') as copy:
                        with patch.object(pack.subprocess, 'run') as run:
                            with self.assertRaisesRegex(ValueError, 'separate existing'):
                                pack.package(ROOT, inputs, out, Mock())
                mkdir.assert_not_called()
                copy.assert_not_called()
                run.assert_not_called()
        self.assertEqual(contents(self.inputs), before)
        self.assertEqual({p.name for p in self.inputs.iterdir()}, {'evidence.log', 'child'})

    def test_similarly_named_distinct_directory_is_allowed(self):
        # Prefix/spelling similarity is not ancestry; never normalize by lower().
        other = self.base/'inputs-backup'
        other.mkdir()
        self.assertFalse(other.samefile(self.inputs))
        with patch.object(pack.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 0, 'test result')):
            pack.package(ROOT, self.inputs, other/'release', lambda stage: {'verified': True})
        self.assertTrue((other/'release/SHA256SUMS').is_file())

    def test_test_or_verification_failure_leaves_inputs_and_output_untouched(self):
        for code in (1, 0):
            before = contents(self.base)
            verify = Mock(side_effect=ValueError('verification failed'))
            with patch.object(pack.subprocess, 'run', return_value=
                              subprocess.CompletedProcess([], code, 'test result')):
                with self.assertRaises((RuntimeError, ValueError)):
                    pack.package(ROOT, self.inputs, self.out, verify)
            self.assertEqual(contents(self.base), before)
            self.assertEqual(set(self.base.iterdir()), {self.inputs})
            if code:
                verify.assert_not_called()

    def test_success_manifest_and_repeat_are_safe(self):
        evidence = contents(self.inputs)
        with patch.object(pack.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 0, 'test result')):
            pack.package(ROOT, self.inputs, self.out, lambda stage: {'verified': True})
        self.assertEqual(contents(self.inputs), evidence)
        for line in (self.out/'SHA256SUMS').read_text().splitlines():
            digest, name = line.split('  ', 1)
            self.assertEqual(hashlib.sha256((self.out/name).read_bytes()).hexdigest(), digest)
        before = contents(self.base)
        with patch.object(pack.subprocess, 'run') as run, self.assertRaises(FileExistsError):
            pack.package(ROOT, self.inputs, self.out, Mock())
        run.assert_not_called()
        self.assertEqual(contents(self.base), before)

    def test_publisher_lock_not_stolen(self):
        lock = self.out.with_name('.'+self.out.name+'.lock')
        lock.mkdir()
        with patch.object(pack.subprocess, 'run') as run, self.assertRaises(FileExistsError):
            pack.package(ROOT, self.inputs, self.out, Mock())
        run.assert_not_called()
        self.assertTrue(lock.is_dir())

    def test_archive_failure_does_not_publish_or_change_evidence(self):
        before = contents(self.base)
        with patch.object(pack.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 0, 'test result')):
            with patch.object(pack.zipfile, 'ZipFile', side_effect=OSError('archive failed')):
                with self.assertRaisesRegex(OSError, 'archive failed'):
                    pack.package(ROOT, self.inputs, self.out, lambda stage: {'verified': True})
        self.assertEqual(contents(self.base), before)
        self.assertEqual(set(self.base.iterdir()), {self.inputs})

    def test_export_templates_match_modes_and_current_interpreter(self):
        def directives(name):
            return [line.strip() for line in (ROOT/'deploy'/name).read_text().splitlines()
                    if line.strip() and not line.startswith('#')]
        fixed = directives('export-fixed.conf.example')
        dynamic = directives('export-dynamic.conf.example')
        self.assertFalse(any('mergerfs-quota-events.service' in line for line in fixed))
        self.assertIn('RequiresMountsFor=/srv/mergerfs/data-pool', fixed)
        self.assertIn('ExecStartPre=/usr/bin/mountpoint -q /srv/mergerfs/data-pool', fixed)
        self.assertIn('Requires=mergerfs-quota-events.service', dynamic)
        for rows in (fixed, dynamic):
            self.assertTrue(any('bin/python -I -m mergerfs_quota export-check ' in s
                                and '1.0.0b1/' in s
                                and '--mergerfs-sha256 ${MERGERFS_SHA256}' in s for s in rows))
            self.assertFalse(any(s in ('Requires=', 'After=', 'ExecStartPre=') for s in rows))

"""Installed-test evidence must be successful, current and bound to its artifact."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]/'tools'
sys.path.insert(0, str(TOOLS))
try:
    from installed_evidence import digest, test_inputs, verify_installed
    from verify_rc32_post2 import manifest
finally:
    sys.path.pop(0)


class InstalledEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root, self.output = self.base/'source', self.base/'output'
        self.root.mkdir()
        self.output.mkdir()
        (self.root/'pyproject.toml').write_text('version = "test"')
        (self.root/'tests').mkdir()
        (self.root/'tests/test_sample.py').write_text('original test')
        self.wheel = self.output/'package.whl'
        self.wheel.write_bytes(b'wheel fixture')
        self.log = self.output/'installed-tests.log'
        self.log.write_text('Ran 3 tests\nOK (skipped=1)\n')
        self.receipt = self.output/'installed-tests.json'
        self.record = dict(schema=1, successful=True, tests_run=3, discovered=3,
                           failures=0, errors=0, skipped=1, unexpected_successes=0,
                           expected_failures=0, returncode=0, wheel_sha256=digest(self.wheel),
                           test_inputs=test_inputs(self.root), log_sha256=digest(self.log))
        self.save(self.record)

    def save(self, record):
        self.receipt.write_text(json.dumps(record))

    def verify(self):
        return verify_installed(self.output, self.wheel, self.root)

    def test_valid_record(self):
        self.assertEqual(self.verify()['tests_run'], 3)

    def test_missing_record_or_log_is_rejected(self):
        original = self.log.read_text()
        self.log.unlink()
        with self.assertRaises(FileNotFoundError):
            self.verify()
        self.log.write_text(original)
        self.receipt.unlink()
        with self.assertRaises(FileNotFoundError):
            self.verify()

    def test_failed_empty_incomplete_or_all_skipped_results_rejected(self):
        mutations = [dict(successful=False), dict(failures=1), dict(errors=1),
                     dict(unexpected_successes=1), dict(returncode=1),
                     dict(tests_run=0, discovered=0), dict(discovered=4),
                     dict(skipped=3), dict(tests_run=True), dict(tests_run=-1)]
        for change in mutations:
            with self.subTest(change=change):
                self.save(dict(self.record, **change))
                with self.assertRaises(ValueError):
                    self.verify()

    def test_failed_or_modified_log_rejected(self):
        self.log.write_text('Ran 3 tests\nFAILED (failures=1)\n')
        with self.assertRaisesRegex(ValueError, 'log changed'):
            self.verify()

    def test_different_wheel_rejected(self):
        self.wheel.write_bytes(b'different wheel')
        with self.assertRaisesRegex(ValueError, 'different wheel'):
            self.verify()

    def test_changed_added_or_removed_test_input_rejected(self):
        p = self.root/'tests/test_sample.py'
        for action in (lambda: p.write_text('changed'), lambda: p.unlink(),
                       lambda: (self.root/'tests/new.py').write_text('new')):
            action()
            with self.assertRaisesRegex(ValueError, 'different test inputs'):
                self.verify()

    def test_packager_failure_preserves_inputs_when_gate_rejects(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        from test_rc32_delivery import pack, contents
        self.log.write_text('FAILED')
        before = contents(self.output)
        out = self.base/'release'
        with patch.object(pack.subprocess, 'run', return_value=CompletedProcess([], 0, 'OK')):
            with self.assertRaises(ValueError):
                pack.package(self.root, self.output, out,
                             lambda stage: verify_installed(stage, stage/self.wheel.name, self.root))
        self.assertFalse(out.exists())
        self.assertEqual(contents(self.output), before)

    def test_manifest_requires_complete_unchanged_files(self):
        entries = sorted(self.output.iterdir())
        (self.output/'SHA256SUMS').write_text(''.join(digest(p)+'  '+p.name+'\n' for p in entries))
        self.assertEqual(manifest(self.output), 3)
        extra = self.output/'unlisted'
        extra.write_text('extra')
        with self.assertRaisesRegex(ValueError, 'cover'):
            manifest(self.output)
        extra.unlink()
        self.log.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            manifest(self.output)

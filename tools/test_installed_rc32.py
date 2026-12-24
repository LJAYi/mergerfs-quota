"""Test the wheel in a disposable venv, outside the source working directory."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import venv

from installed_evidence import digest, test_inputs

ROOT = Path(__file__).resolve().parents[1]


def run(wheel, log):
    record_path = log.with_suffix('.json')
    if os.path.lexists(log) or os.path.lexists(record_path):
        raise FileExistsError('installed-test evidence already exists')
    wheel_hash, inputs = digest(wheel), test_inputs(ROOT)
    with tempfile.TemporaryDirectory(prefix='mq32-installed-') as tmp:
        env = Path(tmp)/'venv'
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(env)
        python = env/'bin/python'
        subprocess.run([str(python), '-I', '-m', 'pip', '--isolated',
                        '--disable-pip-version-check', 'install', '--no-index',
                        '--no-deps', str(wheel.resolve())], cwd=tmp, check=True)
        code = '''import json, pathlib, sys, unittest
import mergerfs_quota
module = pathlib.Path(mergerfs_quota.__file__).resolve()
assert pathlib.Path(sys.prefix).resolve() in module.parents, str(module)
print("Installed module:", module, flush=True)
suite = unittest.defaultTestLoader.discover(sys.argv[1])
discovered = suite.countTestCases()
result = unittest.TextTestRunner(verbosity=1).run(suite)
print('MQ_INSTALLED_RESULT=' + json.dumps(dict(
    discovered=discovered, tests_run=result.testsRun, failures=len(result.failures),
    errors=len(result.errors), skipped=len(result.skipped),
    expected_failures=len(result.expectedFailures),
    unexpected_successes=len(result.unexpectedSuccesses),
    successful=result.wasSuccessful())), flush=True)
sys.exit(not result.wasSuccessful())
'''
        result = subprocess.run([str(python), '-I', '-B', '-c', code, str(ROOT/'tests')],
                                cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        with log.open('x') as output:
            output.write(result.stdout)
        print(result.stdout, flush=True)
        if result.returncode:
            raise SystemExit(result.returncode)
        if digest(wheel) != wheel_hash or test_inputs(ROOT) != inputs:
            raise ValueError('wheel or test inputs changed during installed tests')
        records = [json.loads(line.split('=', 1)[1]) for line in result.stdout.splitlines()
                   if line.startswith('MQ_INSTALLED_RESULT=')]
        if len(records) != 1:
            raise ValueError('missing or ambiguous installed-test result')
        record = dict(records[0], schema=1, returncode=result.returncode,
                      wheel_sha256=wheel_hash, test_inputs=inputs, log_sha256=digest(log))
        with record_path.open('x') as output:
            json.dump(record, output, indent=2)
            output.write('\n')


if __name__ == '__main__':
    run(*(Path(arg) for arg in sys.argv[1:]))

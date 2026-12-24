"""Bind installed-test results to the tested wheel, test inputs and exact log."""
import hashlib
import json
from pathlib import Path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_inputs(root):
    files = [root/'pyproject.toml']
    for directory in ('tests', 'tools', 'deploy', 'examples'):
        files.extend(p for p in (root/directory).rglob('*') if p.is_file()
                     and '__pycache__' not in p.parts and not p.name.startswith('._'))
    if any(p.is_symlink() for p in files):
        raise ValueError('test input symlink')
    return {p.relative_to(root).as_posix(): digest(p) for p in sorted(files)}


def verify_installed(directory, wheel, root):
    record = json.loads((directory/'installed-tests.json').read_text())
    counts = ('tests_run', 'discovered', 'failures', 'errors', 'skipped',
              'unexpected_successes', 'expected_failures')
    if record.get('schema') != 1 or record.get('successful') is not True:
        raise ValueError('installed tests did not succeed')
    if any(type(record.get(k)) is not int or record[k] < 0 for k in counts):
        raise ValueError('invalid installed-test counts')
    if (record['tests_run'] == 0 or record['tests_run'] != record['discovered']
            or any(record[k] for k in ('failures', 'errors', 'unexpected_successes'))
            or record['skipped'] + record['expected_failures'] >= record['tests_run']
            or record.get('returncode') != 0):
        raise ValueError('incomplete or failed installed tests')
    if record.get('wheel_sha256') != digest(wheel):
        raise ValueError('installed tests used a different wheel')
    if record.get('test_inputs') != test_inputs(root):
        raise ValueError('installed tests used different test inputs')
    if record.get('log_sha256') != digest(directory/'installed-tests.log'):
        raise ValueError('installed-test log changed')
    return {key: record[key] for key in counts}

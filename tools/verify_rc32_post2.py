"""Build gate and full sealed-release verification for RC32.post2."""
import json
from pathlib import Path
import sys
import zipfile

from installed_evidence import digest, verify_installed
from package_rc32 import source_files
from verify_rc32 import verify as verify_original

R = Path(__file__).resolve().parents[1]
VERSION = '0.3.0rc32.post2'


def manifest(directory):
    records = {}
    for line in (directory/'SHA256SUMS').read_text().splitlines():
        sha, name = line.split('  ', 1)
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or name in records:
            raise ValueError('invalid manifest path: '+name)
        records[name] = sha
    files = {p.relative_to(directory).as_posix(): p for p in directory.rglob('*')
             if p.is_file() and p != directory/'SHA256SUMS'}
    if set(files) != set(records) or not records:
        raise ValueError('manifest does not cover release files')
    for name, path in files.items():
        if path.is_symlink() or digest(path) != records[name]:
            raise ValueError('sealed evidence changed: '+name)
    return len(records)


def verify_build(directory, *, version=VERSION,
                 prior_releases=('rc31-20261224', 'rc32-20261224', 'rc32-post1-20261224')):
    prior = R/'dist/rc32-20261224'
    preserved = {name: manifest(R/'dist'/name) for name in prior_releases}
    original = verify_original()
    wheel = directory/f'mergerfs_quota-{version}-py3-none-any.whl'
    if wheel.read_bytes() != (directory/'rebuild'/wheel.name).read_bytes():
        raise ValueError('builds differ')
    if (directory/'build-inputs.zip').read_bytes() != (directory/'rebuild/build-inputs.zip').read_bytes():
        raise ValueError('build inputs differ')
    with zipfile.ZipFile(directory/'build-inputs.zip') as inputs:
        names = {'pyproject.toml', 'README.md'} | {
            p.relative_to(R).as_posix() for p in (R/'mergerfs_quota').glob('*.py')}
        if set(inputs.namelist()) != names or len(inputs.namelist()) != len(names):
            raise ValueError('build input list differs')
        for name in names:
            if inputs.read(name) != (R/name).read_bytes():
                raise ValueError('build input differs: '+name)
    with zipfile.ZipFile(wheel) as z, zipfile.ZipFile(
            prior/'mergerfs_quota-0.3.0rc32-py3-none-any.whl') as old:
        modules = {n for n in z.namelist() if n.endswith('.py')}
        if modules != {n for n in old.namelist() if n.endswith('.py')}:
            raise ValueError('runtime module list changed')
        for name in modules:
            if z.read(name) != old.read(name) or z.read(name) != (R/name).read_bytes():
                raise ValueError('runtime differs: '+name)
        metadata, = [n for n in z.namelist() if n.endswith('/METADATA')]
        body = z.read(metadata)
        if (b'\nVersion: '+version.encode()+b'\n' not in body
                or (R/'README.md').read_bytes() not in body):
            raise ValueError('wheel metadata differs')
    isolation = json.loads((directory/'rebuild/isolation.json').read_text())
    if isolation['host_site_accesses'] != 0 or isolation['isolated_interpreters'] != 1:
        raise ValueError('build isolation failed')
    installed = verify_installed(directory, wheel, R)
    return dict(verified=True, version=version, wheel_sha256=digest(wheel),
                identical_builds=True, host_site_accesses=0, installed_tests=installed,
                runtime_modules=len(modules), runtime_identical_to_original_rc32=True,
                prior_files_preserved=preserved, original_rc32_evidence=original,
                new_ext4_nfs_integration_run=False)


def verify_release(directory, **build_options):
    count = manifest(directory)
    summary = verify_build(directory, **build_options)
    if json.loads((directory/'verification.json').read_text()) != summary:
        raise ValueError('saved verification differs')
    files = {p.relative_to(R).as_posix(): p for p in source_files(R)}
    with zipfile.ZipFile(directory/'source.zip') as archive:
        if set(archive.namelist()) != set(files) or len(archive.namelist()) != len(files):
            raise ValueError('source archive list differs')
        for name, path in files.items():
            if archive.read(name) != path.read_bytes():
                raise ValueError('source archive differs: '+name)
    return dict(summary, manifest_files=count, source_files=len(files))


if __name__ == '__main__':
    print(json.dumps(verify_release(Path(sys.argv[1])), indent=2))

"""Publish a new RC32 revision; existing outputs and input evidence are read-only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

R = Path(__file__).resolve().parents[1]
D = R/'dist/rc32-post3-20261224'
I = R/'dist/rc32-post3-build-20261224'
GENERATED = {'macos-tests.log', 'verification.json', 'source.zip', 'SHA256SUMS'}


def source_files(root):
    files = [root/p for p in ('.gitignore', 'README.md', 'README.zh-CN.md',
                              'LICENSE', 'pyproject.toml')]
    for name in ('mergerfs_quota', 'tests', 'tools', 'examples', 'deploy', 'adapter', 'docs'):
        files.extend(p for p in (root/name).rglob('*') if p.is_file()
                     and '__pycache__' not in p.parts and not p.name.startswith('._'))
    if any(p.is_symlink() for p in files):
        raise ValueError('source symlinks are not supported')
    return sorted(files)


def package(root, inputs, out, verifier):
    # lexists also rejects dangling symlinks. Check before tests, copying or writes.
    if os.path.lexists(out):
        raise FileExistsError('release destination already exists: '+str(out))
    # Preserve the final-component symlink rejection above, then canonicalize
    # the existing parent. Compare directory identities, not spelling: resolve
    # alone preserves case aliases on case-insensitive filesystems.
    root, inputs = root.resolve(), inputs.resolve()
    out = out.parent.resolve(strict=True)/out.name
    if not inputs.is_dir() or any(inputs.samefile(parent) for parent in out.parents):
        raise ValueError('inputs must be a separate existing build directory')
    if any(os.path.lexists(inputs/name) for name in GENERATED):
        raise ValueError('inputs contain generated/sealed release outputs')
    if any(p.is_symlink() for p in inputs.rglob('*')):
        raise ValueError('evidence symlinks are not supported')
    # Serializes cooperating publishers; never removes somebody else's lock.
    lock = out.with_name('.'+out.name+'.lock')
    lock.mkdir()
    try:
        if os.path.lexists(out):
            raise FileExistsError(str(out))
        with tempfile.TemporaryDirectory(prefix='.'+out.name+'-', dir=out.parent) as tmp:
            stage = Path(tmp)/'release'
            shutil.copytree(inputs, stage)
            result = subprocess.run(
                [sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests'],
                cwd=root, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            print(result.stdout, flush=True)
            if result.returncode:
                raise RuntimeError('unit tests failed; no release published')
            (stage/'macos-tests.log').write_text(result.stdout)
            summary = verifier(stage)
            (stage/'verification.json').write_text(json.dumps(summary, indent=2)+'\n')
            files = source_files(root)
            with zipfile.ZipFile(stage/'source.zip', 'x') as z:
                for p in files:
                    z.writestr(zipfile.ZipInfo(p.relative_to(root).as_posix(),
                                              (2026, 12, 24, 0, 0, 0)),
                               p.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
            paths = sorted(p for p in stage.rglob('*') if p.is_file())
            (stage/'SHA256SUMS').write_text(''.join(
                hashlib.sha256(p.read_bytes()).hexdigest()+'  '+
                p.relative_to(stage).as_posix()+'\n' for p in paths))
            if os.path.lexists(out):
                raise FileExistsError(str(out))
            stage.rename(out)
            return dict(summary, archived_source_files=len(files), manifest_files=len(paths))
    finally:
        lock.rmdir()


if __name__ == '__main__':
    from verify_rc32_post3 import verify_build
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', type=Path, default=I)
    parser.add_argument('--out', type=Path, default=D)
    args = parser.parse_args()
    print(json.dumps(package(R, args.inputs, args.out, verify_build), indent=2))

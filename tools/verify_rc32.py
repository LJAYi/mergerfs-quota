"""Read-only verification of the fixed-mode package and Linux test evidence."""
import hashlib
import json
from pathlib import Path
import zipfile

R = Path(__file__).resolve().parents[1]
D = R/'dist/rc32-20261224'


def rows(name):
    return [json.loads(line) for line in (D/name).read_text().splitlines() if line.startswith('{')]


def verify():
    wheel = D/'mergerfs_quota-0.3.0rc32-py3-none-any.whl'
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert wheel.read_bytes() == (D/'rebuild'/wheel.name).read_bytes()
    assert (D/'build-inputs.zip').read_bytes() == (D/'rebuild/build-inputs.zip').read_bytes()
    with zipfile.ZipFile(wheel) as z:
        modules = [n for n in z.namelist() if n.endswith('.py')]
        assert set(modules) == {str(p.relative_to(R)) for p in (R/'mergerfs_quota').glob('*.py')}
        for name in modules:
            assert z.read(name) == (R/name).read_bytes()
    isolation = json.loads((D/'rebuild/isolation.json').read_text())
    assert isolation['host_site_accesses'] == 0 and isolation['isolated_interpreters'] == 1
    log = (D/'linux-tests.log').read_text()
    assert 'Ran 309 tests' in log and '\nOK\n' in log and 'skipped=' not in log
    setup = rows('lab-setup.log')
    assert setup[-1]['setup'] and setup[-1]['wheel_sha256'] == digest
    initial = setup[0]['snapshot']
    evidence = rows('lab-trial.log')
    assert {x['rejected_command'] for x in evidence if 'rejected_command' in x} == {'sync','events','predict','broker'}
    writers = [x for x in evidence if 'writer' in x]
    assert len(writers) == 3
    full, other, resumed = writers
    assert full['expected_full_errno'] == 122
    assert full['fsync_confirmed_bytes'] == full['verified_bytes'] == 64*1024**2-65536
    assert full['write_returned_bytes']-full['fsync_confirmed_bytes'] == 65536
    for x in (other,resumed):
        assert x['expected_full_errno'] is None and x['fsync_confirmed_bytes'] == 8*1024**2
    assert resumed['verified_bytes'] == full['verified_bytes']+8*1024**2
    assert all(x['total_bytes'] == 288*1024**2 and x['samples'] > 0 for x in writers)
    nochange, = [x for x in evidence if x.get('unchanged_limits')]
    assert [r['hard_kib'] for r in initial['branches']] == [r['hard_kib'] for r in nochange['snapshot']['branches']]
    recovered, = [x['offline_resize_recovered'] for x in evidence if 'offline_resize_recovered' in x]
    assert recovered['resumed'] and list(recovered['limits_kib'].values()) == [80*1024,80*1024,128*1024]
    final = evidence[-1]
    assert final['health']['alerts'] == [] and final['final_snapshot']['fixed_limits_match']
    for snapshot in (initial,nochange['snapshot'],final['final_snapshot']):
        assert sum(r['hard_kib'] for r in snapshot['branches']) == 288*1024
        assert all(r['used_kib'] <= r['hard_kib'] for r in snapshot['branches'])
    assert rows('lab-cleanup.log')[-1]['cleanup']
    prior = R/'dist/rc31-20261224'
    preserved = 0
    for line in (prior/'SHA256SUMS').read_text().splitlines():
        sha, name = line.split('  ',1)
        assert hashlib.sha256((prior/name).read_bytes()).hexdigest() == sha, name
        preserved += 1
    return dict(verified=True, wheel_sha256=digest, modules=len(modules),
                linux_tests=309, identical_builds=True, host_site_accesses=0,
                nfs_capacity_samples=sum(x['samples'] for x in writers),
                all_samples_total_MiB=288, fixed_caps_unchanged_during_writes=True,
                offline_resize_recovered=True, cleanup=True, rc31_files_preserved=preserved)


if __name__ == '__main__':
    print(json.dumps(verify(),indent=2))

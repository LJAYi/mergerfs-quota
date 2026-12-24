"""Read-only RC25 release checks. --unsealed is for assembling a new evidence set."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import zipfile

G = 1024**2  # KiB
DIGEST = 'ba6e29843c63a44ee6789f7b2584cd56a733d21b192c637941278e789cbe928a'


def validate_cut_phases(armed, before, after):
    """Check the archived RC25 grant pause and pre-recovery snapshot in order."""
    def one(records, predicate):
        matches = [(i, r) for i, r in enumerate(records) if predicate(r)]
        assert len(matches) == 1, 'missing or ambiguous cut phase'
        return matches[0]

    initial_i, initial = one(armed, lambda r: r.get('mode') == 'status')
    ready_i, _ = one(armed, lambda r: r.get('ready') is True)
    paused_i, paused = one(armed, lambda r: r.get('armed') is True)
    assert initial_i < ready_i < paused_i
    pending = before['pending']
    keys = [b['uuid'] for b in pending['config']['branches']]
    assert len(keys) == len(set(keys)) == 4
    assert set(keys) == pending['before'].keys() == pending['after'].keys()
    assert initial['pending'] is None and paused['pending'] == pending
    assert initial['boot'] == paused['boot'] == before['boot']
    assert pending['window_kib'] == 256*1024
    assert sum(max(0, pending['after'][k]-pending['before'][k]) for k in keys) == 256*1024
    for record, caps in ((initial, pending['before']), (paused, pending['after']),
                         (before, pending['after'])):
        assert len(record['counters']) == len(keys)
        for key, (used, hard) in zip(keys, record['counters']):
            assert 0 < used <= hard == caps[key]
    assert all(h-u == 256*1024 for u, h in initial['counters'])
    assert initial['counters'][0][0] <= paused['counters'][0][0] < before['counters'][0][0]
    assert initial['counters'][1:] != paused['counters'][1:]
    assert paused['counters'][1:] == before['counters'][1:]
    assert [u for u, h in initial['counters'][1:]] == [u for u, h in paused['counters'][1:]]

    pre_i, pre = one(after, lambda r: r.get('mode') == 'status' and r.get('pending') is not None)
    recovery_i, _ = one(after, lambda r: r.get('reason') == 'recovery' and r.get('recovered') is True)
    post_ready_i, _ = one(after, lambda r: r.get('ready') is True)
    export_i, _ = one(after, lambda r: r.get('blockers') == [])
    assert pre_i == 0 and pre_i < recovery_i < post_ready_i < export_i
    assert pre['pending'] == pending and pre['counters'] == before['counters']
    assert pre['boot'] != before['boot']
    final_i, final = one(after, lambda r: r.get('mode') == 'status' and r.get('pending') is None)
    assert final_i > export_i and final['boot'] == pre['boot']


def validate(folder, sealed=True):
    def text(name):
        return (folder/name).read_text()
    def rows(name):
        return [json.loads(r) for r in text(name).splitlines() if r.startswith('{')]
    if sealed:
        manifest = text('SHA256SUMS').splitlines()
        assert manifest
        for line in manifest:
            digest,name = line.split('  ',1)
            path = (folder/name).resolve()
            assert folder in path.parents
            assert hashlib.sha256(path.read_bytes()).hexdigest()==digest,name
    wheel = folder/'mergerfs_quota-0.3.0rc25-py3-none-any.whl'
    assert hashlib.sha256(wheel.read_bytes()).hexdigest()==DIGEST
    assert wheel.read_bytes()==(folder/'linux.whl').read_bytes()
    installed = json.loads(text('installed.json'))
    assert installed['version']=='0.3.0rc25'
    with zipfile.ZipFile(wheel) as z:
        modules={n:hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()
                 if n.startswith('mergerfs_quota/') and n.endswith('.py')}
        assert len(modules)==12 and modules==installed['modules']
        with zipfile.ZipFile(folder/'source.zip') as source, \
                zipfile.ZipFile(folder/'build-inputs.zip') as inputs:
            for name in modules:
                assert source.read(name)==inputs.read(name)==z.read(name),name
            for name in ('README.md','pyproject.toml'):
                assert source.read(name)==inputs.read(name),name
    assert installed['mergerfs']=='c7a2186a4bd1cb10002c362731942946a14e12b63b2d84b5406bdcb459b56d98'
    for platform in ('macos','linux'):
        assert 'Successfully built mergerfs-quota' in text(f'build-{platform}.log')
        assert DIGEST in text(f'build-{platform}.log')
        tests = text(f'tests-{platform}.log')
        assert re.search(r'Ran 251 tests in [0-9.]+s',tests)
        assert tests.rstrip().endswith('OK (skipped=2)' if platform=='macos' else 'OK')
    initial = next(r for r in rows('edge-init.log') if r.get('prepared')=='seed')
    assert [h-u for u,h in initial['counters']]==[0,15*G,G,0]
    edge = rows('edge-client.log')
    assert edge[0]['size']>16*1024**3
    assert [r['confirmed'] for r in edge if 'confirmed' in r]==list(range(1,9))
    assert edge[-1]['verified']==8 and edge[-1]['offset']==edge[0]['size']
    backing, = [r for r in rows('edge-server.log') if 'verified' in r]
    assert backing['verified']==8 and backing['offset']==edge[0]['size']
    for i,(hook,spent) in enumerate([('durable',24576),('durable',64000),
                                    ('flush_donors',24576),('flush_donors',64000)],1):
        records = rows(f'recall{i}.log')
        injected, = [r for r in records if 'injected' in r]
        last = records[-1]
        assert injected['injected']==last['hook']==hook
        assert injected['spent_kib']==last['spent_kib']==spent
        assert last['recall_cancelled'] and last['result']['recovered'] and last['pending'] is None
        assert [h-u for u,h in last['counters']]==[45*1024,83*1024,50*1024,72*1024-spent]
        assert all(h==18*G for u,h in last['counters'])
    before, = rows('cut2/before.log')
    validate_cut_phases(rows('cut2/armed.log'), before, rows('cut2/after.log'))
    pending=before['pending']
    assert sum(pending['before'].values())==sum(pending['after'].values())==72*G
    assert before['counters'][0][0]>pending['before'][next(iter(pending['before']))]
    assert [h for u,h in before['counters']]==list(pending['after'].values())
    client=rows('cut2/client.jsonl')
    confirmed=[r for r in client if 'confirmed' in r]
    assert [r['confirmed'] for r in confirmed]==list(range(1,321))
    # Guest wall clocks stepped backward during this run. Confirmation order
    # comes from the single writer's fsync + flushed stdout sequence, not UTC.
    backsteps=sum(a['time_ns']>=b['time_ns'] for a,b in zip(confirmed,confirmed[1:]))
    assert confirmed[-1]['time_ns']<before['time_ns'] and client[-1]['errno']==116
    assert 'Sending SIGKILL to the vz driver process' in text('cut2/stop.log')
    after=text('cut2/after.log')
    assert after.index('"recovered": true')<after.index('"ready": true')<after.index('"blockers": []')
    state=next(r for r in rows('cut2/after.log') if r.get('mode')=='status' and r['pending'] is None)
    assert state['boot']!=before['boot'] and sum(h for u,h in state['counters'])==72*G
    assert all(0<u<=h for u,h in state['counters'])
    for name in ('cut2/after.log','cut2/client-after.log'):
        last=rows(name)[-1]
        assert last['verified']==320 and last['offset']==0
    again=rows('cut2/client-after.log')[0]
    assert again['mount'][-1]==client[0]['mount'][-1] and again['size']==320*1024**2
    assert 'Automatic quota transfers failed.' in text('alert.log')
    assert 'Unit mergerfs-quota-alert.service not found' not in text('alert.log')
    evidence=json.loads(text('cross-evidence-check.json'))
    assert evidence['checked']==dict(transfers=119,matched_branch_snapshots=60,
                                     overlapping_cycles=60,forced_stops=11)
    assert len(evidence['rejected'])==5
    old,new=[json.loads(text(f'bench-{v}.json'))['results'] for v in ('rc24','rc25')]
    bench={k:round(100*(new[k]['median_us']/old[k]['median_us']-1),2) for k in old}
    return dict(version='0.3.0rc25',wheel_sha256=DIGEST,linux_tests=251,macos_passed=249,
                macos_skipped=2,edge_append_mib=8,recall_cases=4,interrupted_acknowledged_mib=320,
                old_handle_errno=116,client_wall_clock_backsteps=backsteps,
                benchmark_median_change_percent=bench,
                production_validated=False)


if __name__=='__main__':
    if not __debug__:
        raise SystemExit('assertions required')
    p=argparse.ArgumentParser()
    p.add_argument('folder',type=Path)
    p.add_argument('--unsealed',action='store_true')
    args=p.parse_args()
    print(json.dumps(validate(args.folder.resolve(),not args.unsealed),indent=2))

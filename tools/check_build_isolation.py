"""Repeat the offline build with backend import tracing; never installs globally."""
import json
from pathlib import Path
import runpy
import site
import subprocess
import sys
import sysconfig
from unittest.mock import patch


def verify(tools, out):
    build = runpy.run_path(str(Path(__file__).with_name('build_clean.py')))['build']
    host_sites = set(site.getsitepackages()) | {site.getusersitepackages()}
    host_sites.update(sysconfig.get_paths()[k] for k in ('purelib', 'platlib'))
    original = subprocess.run
    traces = []
    interpreters = set()

    def traced(command, **kwargs):
        command = list(command)
        interpreter = Path(command[0])
        config = (interpreter.parent.parent/'pyvenv.cfg').read_text()
        if ('include-system-site-packages = false' not in config or '-S' in command
                or kwargs['env'].get('PYTHONNOUSERSITE') != '1'):
            raise ValueError('build interpreter is not an isolated venv')
        interpreters.add(str(interpreter))
        command.insert(command.index('pip')+1, '--verbose')
        kwargs['env'] = dict(kwargs['env'], PYTHONVERBOSE='1')
        result = original(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, **kwargs)
        traces.append(result.stdout)
        return result

    with patch.object(subprocess, 'run', traced):
        build(tools, out)
    trace = '\n'.join(traces)
    (out/'isolation-trace.log').write_text(trace)
    outside = [line for line in trace.splitlines() if any(p+'/' in line or "'"+p+"'" in line
                                                        for p in host_sites)]
    if len(traces) != 2 or len(interpreters) != 1 or outside:
        raise ValueError('unexpected build phases or host site access: '+repr(outside[:5]))
    result = dict(build_phases=len(traces), isolated_interpreters=len(interpreters),
                  host_site_accesses=len(outside), trace_bytes=len(trace.encode()))
    (out/'isolation.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))


if __name__ == '__main__':
    verify(*(Path(arg).resolve() for arg in sys.argv[1:]))

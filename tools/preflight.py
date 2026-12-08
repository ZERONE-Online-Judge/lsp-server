"""Read-only checks before any LSP container/network/volume creation."""
import json
from pathlib import Path
import subprocess
import importlib.util


def runtime_files():
    path = Path(__file__).with_name('runtime_files.py')
    spec = importlib.util.spec_from_file_location('lsp_runtime_files', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.verify()


class Unavailable(RuntimeError):
    pass


def query(args):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable('Command unavailable') from error
    if result.returncode or len(result.stdout) > 1024 * 1024 or len(result.stderr) > 1024 * 1024:
        raise Unavailable('Command unsuccessful')
    return result.stdout.decode('utf-8').strip()


def inspect(run=query, *, cgroup_v2=None, verify_files=runtime_files):
    if cgroup_v2 is None:
        cgroup_v2 = Path('/sys/fs/cgroup/cgroup.controllers').is_file()
    checks = {'cgroup_v2': bool(cgroup_v2)}
    fullset = verify_files()
    checks['runsc_complete_files'] = fullset.get('passed') is True and fullset.get('files_verified') == 6
    info = None
    try:
        info = json.loads(run(['docker', 'info', '--format', '{{json .}}']))
        checks.update(docker=True, systemd_cgroups=info.get('CgroupDriver') == 'systemd',
                      docker_cgroup_v2=str(info.get('CgroupVersion')) == '2',
                      runsc_registered='runsc' in info.get('Runtimes', {}),
                      cpu_capacity=type(info.get('NCPU')) is int and info['NCPU'] >= 8,
                      memory_capacity=type(info.get('MemTotal')) is int and info['MemTotal'] >= 11 * 1024**3)
    except (Unavailable, ValueError, TypeError, AttributeError):
        checks['docker'] = False
    for label, args in [('compose', ['docker', 'compose', 'version', '--short']),
                        ('buildx', ['docker', 'buildx', 'version']),
                        ('runsc_binary', ['runsc', '--version'])]:
        try:
            checks[label] = bool(run(args))
        except Unavailable:
            checks[label] = False
    return {'passed': all(checks.values()), 'checks': checks,
            'runtime_qualified': False, 'mutations': 0}


if __name__ == '__main__':
    value = inspect()
    print(json.dumps(value, sort_keys=True))
    raise SystemExit(0 if value['passed'] else 2)

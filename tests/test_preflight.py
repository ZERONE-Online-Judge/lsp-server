import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location('lsp_preflight', Path(__file__).parents[1] / 'tools/preflight.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def facts(args):
    if args == ['docker', 'info', '--format', '{{json .}}']:
        return json.dumps({'CgroupDriver': 'systemd', 'CgroupVersion': '2', 'Runtimes': {'runsc': {}},
                           'NCPU': 10, 'MemTotal': 12 * 1024**3})
    return 'available'


def complete_files():
    return {'passed': True, 'files_verified': 6, 'mutations': 0}


def test_missing_compose_fails_before_resource_creation():
    calls = []

    def missing(args):
        calls.append(args)
        if args[:2] == ['docker', 'compose']:
            raise m.Unavailable('No Compose plugin')
        return facts(args)

    result = m.inspect(missing, cgroup_v2=True, verify_files=complete_files)
    assert result['passed'] is False and result['checks']['compose'] is False
    assert result['mutations'] == 0
    assert not any(word in call for call in calls for word in ('create', 'start', 'run', 'up', 'install'))


def test_preflight_does_not_claim_runtime_qualification():
    result = m.inspect(facts, cgroup_v2=True, verify_files=complete_files)
    assert result['passed'] is True and result['runtime_qualified'] is False


def test_wrong_cgroup_driver_and_low_memory_fail():
    def wrong(args):
        if args[:2] == ['docker', 'info']:
            return json.dumps({'CgroupDriver': 'cgroupfs', 'CgroupVersion': '1', 'Runtimes': {},
                               'NCPU': 4, 'MemTotal': 8 * 1024**3})
        return 'available'

    assert m.inspect(wrong, cgroup_v2=False, verify_files=complete_files)['passed'] is False


def test_runsc_version_success_cannot_hide_missing_companions():
    result = m.inspect(facts, cgroup_v2=True,
                       verify_files=lambda: {'passed': False, 'files_verified': 1, 'mutations': 0})
    assert result['checks']['runsc_binary'] is True
    assert result['checks']['runsc_complete_files'] is False
    assert result['passed'] is False and result['mutations'] == 0

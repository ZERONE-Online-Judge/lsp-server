import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('lsp_runtime_files_tested', Path(__file__).parents[1] / 'tools/runtime_files.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def bundle(tmp_path):
    files = {}
    for name in m.specification():
        body = (name + '\n').encode()
        path = Path('/usr/local/bin') / ('runsc' if name == 'runsc' else 'gvisor-bin/' + name)
        p = tmp_path / str(path).removeprefix('/')
        p.parent.mkdir(parents=True, exist_ok=True)
        p.parent.chmod(0o755)
        p.write_bytes(body);p.chmod(0o755)
        files[name] = {'path': str(path), 'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()}
    return files


def test_whole_six_file_bundle_verifies_without_executing_it(tmp_path):
    files = bundle(tmp_path)
    result = m.verify(tmp_path, files=files, owner=(os.getuid(), os.getgid()))
    assert result == {'passed': True, 'files_verified': 6, 'mutations': 0}


@pytest.mark.parametrize('fault', ['missing_sentry', 'hash', 'size', 'mode', 'symlink', 'hardlink', 'extra_file'])
def test_missing_or_changed_companion_fails_closed(tmp_path, fault):
    files = bundle(tmp_path)
    path = tmp_path / 'usr/local/bin/gvisor-bin/gvisor_sentry'
    if fault == 'missing_sentry':
        path.unlink()
    elif fault == 'hash':
        path.write_bytes(b'x' * files['gvisor_sentry']['size'])
    elif fault == 'size':
        path.write_bytes(b'x')
    elif fault == 'mode':
        path.chmod(0o775)
    elif fault == 'symlink':
        outside = tmp_path / 'outside';path.rename(outside);path.symlink_to(outside)
    elif fault == 'hardlink':
        os.link(path, tmp_path / 'alias')
    else:
        (path.parent / 'unknown').write_text('extra')
    assert m.verify(tmp_path, files=files, owner=(os.getuid(), os.getgid()))['passed'] is False


def test_source_bundle_is_checked_before_installation(tmp_path):
    files = bundle(tmp_path)
    main = tmp_path / 'usr/local/bin/runsc'
    companions = main.parent / 'gvisor-bin'
    assert set(m.sources(main, companions, files=files)) == set(files)
    (companions / 'gvisor_sentry').unlink()
    with pytest.raises(AssertionError):
        m.sources(main, companions, files=files)


def test_bootstrap_validates_all_companions_before_package_mutations():
    body = (Path(__file__).parents[1] / 'tools/bootstrap_ubuntu.sh').read_text()
    assert body.index('--check-source') < body.index('apt-get update')
    assert '--install-source' in body and 'RUNSC_COMPANION_DIR' in body

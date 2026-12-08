"""Verify the pinned runsc binary and all five required companion files."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

MANIFEST = Path(__file__).with_name('runsc-files.json')


def specification():
    value = json.loads(MANIFEST.read_bytes())
    assert value['schema'] == 'zoj-lsp-runsc-files/v1' and len(value['files']) == 6
    return value['files']


def read_verified(path, expected, *, output=None, owner=None):
    path = Path(path).absolute()
    assert path.resolve(strict=True) == path
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        assert stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size == expected['size']
        if owner is not None:
            assert (before.st_uid, before.st_gid) == owner and stat.S_IMODE(before.st_mode) == 0o755
        digest = hashlib.sha256()
        with os.fdopen(fd, 'rb', closefd=False) as source:
            while block := source.read(1024**2):
                digest.update(block)
                if output is not None:
                    output.write(block)
        assert digest.hexdigest() == expected['sha256']
        signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns,
                               s.st_uid, s.st_gid, s.st_mode, s.st_nlink)
        assert signature(before) == signature(os.fstat(fd)) == signature(path.lstat())
    finally:
        os.close(fd)


def verify(root=Path('/'), *, files=None, owner=(0, 0)):
    files = specification() if files is None else files
    root = Path(root)
    companions = root / 'usr/local/bin/gvisor-bin'
    names = set(files) - {'runsc'}
    checks = {}
    try:
        st = companions.lstat()
        assert companions.resolve(strict=True) == companions and stat.S_ISDIR(st.st_mode)
        assert (st.st_uid, st.st_gid) == owner and stat.S_IMODE(st.st_mode) == 0o755
        assert set(p.name for p in companions.iterdir()) == names
        for name, row in files.items():
            path = root / row['path'].removeprefix('/')
            read_verified(path, row, owner=owner)
            checks[name] = True
        assert set(p.name for p in companions.iterdir()) == names
        return {'passed': True, 'files_verified': len(checks), 'mutations': 0}
    except (OSError, AssertionError, ValueError, KeyError):
        return {'passed': False, 'files_verified': len(checks), 'mutations': 0}


def sources(main, companions, *, files=None):
    files = specification() if files is None else files
    companions = Path(companions).absolute()
    assert companions.resolve(strict=True) == companions and companions.is_dir()
    assert set(p.name for p in companions.iterdir()) == set(files) - {'runsc'}
    selected = {name: Path(main) if name == 'runsc' else companions / name for name in files}
    for name, path in selected.items():
        read_verified(path, files[name])
    return selected


def install(main, companions):
    """Fresh host only; verify a root-private copy before publishing either path."""
    assert os.geteuid() == 0
    files = specification()
    selected = sources(main, companions, files=files)
    base = Path('/usr/local/bin')
    assert base.resolve(strict=True) == base
    assert not (base / 'runsc').exists() and not (base / 'runsc').is_symlink()
    assert not (base / 'gvisor-bin').exists() and not (base / 'gvisor-bin').is_symlink()
    stage = base / ('.zoj-lsp-runtime-' + uuid4().hex)
    stage.mkdir(mode=0o700)
    for name, row in files.items():
        path = stage / row['path'].removeprefix('/')
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        if name != 'runsc':
            os.chmod(path.parent, 0o755)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755)
        with os.fdopen(fd, 'wb') as output:
            read_verified(selected[name], row, output=output)
            output.flush();os.fchmod(output.fileno(), 0o755);os.fsync(output.fileno())
    assert verify(stage)['passed']
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    for name in ('gvisor-bin', 'runsc'):
        source = stage / 'usr/local/bin' / name
        if name == 'gvisor-bin':
            fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            os.fsync(fd);os.close(fd)
        if rename(-100, os.fsencode(source), -100, os.fsencode(base / name), 1) != 0:
            raise OSError(ctypes.get_errno(), 'Runtime publish incomplete; preserve stage and inspect before retry')
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        os.fsync(fd);os.close(fd)
    assert verify()['passed']


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--check-source', nargs=2, metavar=('RUNSC_FILE', 'COMPANION_DIR'))
    mode.add_argument('--install-source', nargs=2, metavar=('RUNSC_FILE', 'COMPANION_DIR'))
    args = p.parse_args(argv)
    if args.check_source:
        sources(*args.check_source)
        result = {'passed': True, 'files_verified': 6, 'mutations': 0}
    elif args.install_source:
        install(*args.install_source)
        result = {'passed': True, 'files_installed': 6, 'runtime_qualified': False}
    else:
        result = verify()
    print(json.dumps(result, sort_keys=True))
    return 0 if result['passed'] else 2


if __name__ == '__main__':
    raise SystemExit(main())

"""Verify vendored shared contracts without importing unrelated Core services."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    manifest = json.loads((ROOT / 'SHARED-SOURCES.json').read_text())
    allowed = ('zoj_lsp_auth/', 'zoj_judge_formats/', 'packages/lsp-auth/')
    for name, expected in manifest['files'].items():
        path = ROOT / name
        if not name.startswith(allowed) or path.is_symlink() or not path.is_file():
            raise ValueError('Shared source path is invalid')
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('Shared source changed: ' + name)
    print(json.dumps({'passed': True, 'files': len(manifest['files']),
                      'source_commit': manifest['source_commit']}))


if __name__ == '__main__':
    main()

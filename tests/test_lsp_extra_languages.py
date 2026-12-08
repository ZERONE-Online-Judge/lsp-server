import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from zoj_lsp import diagnostics_proxy, languages_extra
from zoj_lsp.profiles import REGISTRY, configuration, prepare_workspace, initialization_options


def test_all_extra_profiles_have_fixed_versioned_projects(tmp_path, monkeypatch):
    refs = tmp_path / 'net6'; refs.mkdir(); (refs / 'System.Runtime.dll').write_bytes(b'synthetic')
    monkeypatch.setattr(languages_extra, 'DOTNET_REF', str(refs))
    kotlin = tmp_path / 'kotlin'; (kotlin / 'lib').mkdir(parents=True); (kotlin / 'lib/kotlin-stdlib.jar').write_bytes(b'synthetic')
    monkeypatch.setattr(languages_extra, 'KOTLIN', {key: (str(kotlin), jdk, language) for key, (_, jdk, language) in languages_extra.KOTLIN.items()})
    for index, (name, profile) in enumerate(REGISTRY.items()):
        if profile.engine in {'clangd', 'pyright'}:
            continue
        root, args = prepare_workspace(name, format(index, '032x'), base=tmp_path / 'work')
        assert args[:3] == ('python', '-m', 'zoj_lsp.engine_launch')
        assert args[-1] == str(root) and (root / profile.source_name).read_text() == ''
        if profile.engine == 'kotlin':
            data = json.loads((root / 'workspace.json').read_text())
            assert data['sdks'][0]['homePath'] == configuration(name)['jdk']
            assert data['sdks'][0]['additionalData'] == '<additional />'
            assert data['modules'][0]['dependencies'][0]['type'] == 'moduleSource'
            assert data['modules'][0]['dependencies'][2]['scope'] == 'compile'
            assert data['libraries'][0]['roots'][0]['inclusionOptions'] == 'root_itself'
            assert data['kotlinSettings'][0]['compilerArguments'].startswith('J{"languageVersion"')
            assert data['javaSettings'][0]['manifestAttributes'] == {}
        elif profile.engine == 'jdtls':
            assert 'org.eclipse.jdt.core.compiler.release=enabled' in (root / '.settings/org.eclipse.jdt.core.prefs').read_text()
            assert initialization_options(name)['settings']['java']['import']['maven']['enabled'] is False
        elif profile.engine == 'typescript':
            data = json.loads((root / ('tsconfig.json' if name == 'typescript' else 'jsconfig.json')).read_text())
            assert data['compilerOptions']['target'] == ('es5' if name == 'typescript' else 'es2021')
            assert data['typeAcquisition']['enable'] is False and data['compilerOptions']['noEmit'] is True
        elif profile.engine == 'roslyn':
            project = (root / 'Main.csproj').read_text()
            assert '<LangVersion>10.0</LangVersion>' in project and '<TargetFramework>net6.0</TargetFramework>' in project
            assert '<clear/>' in (root / 'NuGet.Config').read_text()
        elif profile.engine == 'rust-analyzer':
            data = json.loads((root / 'rust-project.json').read_text())
            assert data['crates'][0]['edition'] == '2024' and data['crates'][0]['deps'] == []
        elif profile.engine == 'gopls':
            assert (root / 'go.mod').read_text().endswith('go 1.25.1\n')


def test_javac_warnings_do_not_hide_later_errors_or_leak_external_file_ranges():
    source = 'class Main { int n; }'
    raw = (b'Main.java:1:7: compiler.warn.restricted.type.not.allowed: var, 10\n'
           b'Main.java:1:14: compiler.err.cant.resolve.location: n\n'
           b'Other.java:1:1: compiler.err.expected: x\n')
    values = diagnostics_proxy.java_diagnostics(raw, source)
    assert [item['severity'] for item in values] == [2, 1]
    assert values[1]['range']['start'] == {'line': 0, 'character': 13}


def test_snapshot_compiler_drains_all_chunks_and_disables_processors(tmp_path, monkeypatch):
    calls = []
    class Stream:
        def __init__(self, chunks): self.chunks = list(chunks)
        async def read(self, size): return self.chunks.pop(0) if self.chunks else b''
    class Process:
        returncode = 1
        stdout = Stream([])
        stderr = Stream([b'Main.java:1:1: compiler.warn.synthetic: warning\n', b'Main.java:1:2: compiler.err.synthetic: error\n'])
        async def wait(self): return self.returncode
    async def spawn(*args, **kwargs):
        calls.append((args, kwargs)); return Process()
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    result = asyncio.run(diagnostics_proxy.snapshot_diagnostics(REGISTRY['java8'], tmp_path, 'class Main {}'))
    assert [item['severity'] for item in result] == [2, 1]
    args, kwargs = calls[0]
    assert '-proc:none' in args and args[args.index('--release') + 1] == '8'
    assert kwargs['start_new_session'] is True and kwargs['stdin'] == asyncio.subprocess.DEVNULL
    assert not Path(args[-1]).exists()

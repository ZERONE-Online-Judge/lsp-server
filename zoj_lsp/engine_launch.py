"""Trusted launch adapter. Only the fixed profile and session directory are used."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from .profiles import REGISTRY, configuration


def main():
    profile_id, directory = sys.argv[1:]
    profile = REGISTRY[profile_id]
    root = Path(directory)
    if root.parent != Path('/workspace') or not root.is_dir():
        raise ValueError('Invalid language workspace')
    c = configuration(profile_id)
    env = dict(os.environ)
    args = []
    if profile.engine == 'jdtls':
        base = Path('/opt/zoj-lsp/jdtls')
        launchers = list((base / 'plugins').glob('org.eclipse.equinox.launcher_*.jar'))
        if len(launchers) != 1:
            raise ValueError('Ambiguous Eclipse launcher')
        config = Path('/tmp/jdtls-config'); shutil.copytree(base / 'config_linux', config)
        for path in [config, *config.rglob('*')]:
            path.chmod(0o700 if path.is_dir() else 0o600)
        args = [c['serverJdk'] + '/bin/java', '-Xms64m', '-Xmx768m', '-XX:+UseSerialGC', '-XX:ActiveProcessorCount=2',
                '-Djava.awt.headless=true', '-Declipse.application=org.eclipse.jdt.ls.core.id1',
                '-Dosgi.bundles.defaultStartLevel=4', '-Declipse.product=org.eclipse.jdt.ls.core.product',
                '-Dlog.level=OFF', '-jar', str(launchers[0]), '-configuration', str(config), '-data', '/tmp/jdtls-data']
    elif profile.engine == 'kotlin':
        base = Path('/opt/zoj-lsp/kotlin')
        product = json.loads((base / 'product-info.json').read_text())
        launch = next(item for item in product['launch'] if item['os'] == 'Linux' and item['arch'] == 'amd64')
        args = [c['serverJdk'] + '/bin/java', '-Xshare:off', '-Xms64m', '-Xmx1024m', '-XX:+UseSerialGC', '-XX:ActiveProcessorCount=2',
                '-Djava.awt.headless=true', '-Didea.home.path=' + str(base), '-Didea.config.path=/tmp/kotlin-config',
                '-Didea.system.path=/tmp/kotlin-system', '-Didea.log.path=/tmp/kotlin-log',
                '-Didea.plugins.path=' + str(base / 'plugins'), '-Didea.is.internal=false',
                *[arg.replace('$IDE_HOME', str(base)) for arg in launch['additionalJvmArguments']],
                '-cp', ':'.join(str(base / 'lib' / name) for name in launch['bootClassPathJarNames']),
                launch['mainClass'], '--stdio']
    elif profile.engine == 'typescript':
        args = [c['node'], '--max-old-space-size=512', '/opt/zoj-lsp/typescript/lib/cli.mjs', '--stdio']
    elif profile.engine == 'roslyn':
        env.update(DOTNET_ROOT='/opt/zoj-lsp/dotnet-analysis', DOTNET_CLI_HOME='/tmp/dotnet-home',
                   DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_SKIP_FIRST_TIME_EXPERIENCE='1',
                   DOTNET_NOLOGO='1', DOTNET_PROCESSOR_COUNT='2', NUGET_PACKAGES='/tmp/nuget')
        env['PATH'] = '/opt/zoj-lsp/dotnet-analysis:' + env['PATH']
        subprocess.run([c['serverDotnet'], 'restore', '--configfile', str(root / 'NuGet.Config'),
                        '--disable-parallel', str(root / 'Main.csproj')], env=env, check=True,
                       stdout=sys.stderr, stderr=sys.stderr, timeout=30)
        args = [c['serverDotnet'], '/opt/zoj-lsp/csharp-ls/tools/net10.0/any/CSharpLanguageServer.dll']
    elif profile.engine == 'gopls':
        env.update(GOROOT='/opt/zoj/toolchains/go-1.25.1', GOCACHE='/tmp/go-cache',
                   GOPATH='/tmp/go-path', GOMODCACHE='/tmp/go-modules', GOMAXPROCS='2', CGO_ENABLED='0')
        env['PATH'] = env['GOROOT'] + '/bin:' + env['PATH']
        args = ['/opt/zoj-lsp/bin/gopls', 'serve']
    elif profile.engine == 'rust-analyzer':
        env.update(LD_LIBRARY_PATH=c['sysroot'] + '/lib', RUSTC=c['sysroot'] + '/bin/rustc', CARGO=c['sysroot'] + '/bin/cargo',
                   RUST_SRC_PATH=c['sysrootSrc'], CARGO_NET_OFFLINE='true')
        env['PATH'] = c['sysroot'] + '/bin:' + env['PATH']
        args = ['/opt/zoj-lsp/rust-analyzer/rust-analyzer-preview/bin/rust-analyzer']
    else:
        raise ValueError('Unsupported launch adapter')
    if profile.engine in {"jdtls", "typescript", "rust-analyzer", "kotlin"}:
        args = ["python", "-m", "zoj_lsp.diagnostics_proxy", profile_id, str(root), "--", *args]
    os.execvpe(args[0], args, env)


if __name__ == '__main__':
    main()

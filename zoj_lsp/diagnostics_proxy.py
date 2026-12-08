"""Version-bound compiler diagnostics for servers with unversioned pushes.

JDTLS/ts-ls still supply completion, hover and navigation. Their asynchronous
unversioned diagnostics are never relabelled as current. A pull request compiles
an immutable snapshot using the selected catalogue compiler, without executing a
submission, annotation processor, package manager, emitter or user build script.
All children share the same offline, bounded analysis container.
"""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile

from .profiles import REGISTRY, configuration
from .protocol import Document, read_frame, encode_frame

TS_DIAGNOSTICS = r'''
const ts = require('/opt/zoj/toolchains/node-v16.13.1/lib/node_modules/typescript');
const fs = require('fs');
const [file, root] = process.argv.slice(1);
const config = ts.readConfigFile(root + (file.endsWith('.ts') ? '/tsconfig.json' : '/jsconfig.json'), ts.sys.readFile);
const options = ts.convertCompilerOptionsFromJson(config.config.compilerOptions, root).options;
options.noEmit = true;
const program = ts.createProgram([file], options);
const result = ts.getPreEmitDiagnostics(program).filter(d => d.file && d.file.fileName === file).slice(0, 100).map(d => {
 const start = d.file.getLineAndCharacterOfPosition(d.start || 0);
 const end = d.file.getLineAndCharacterOfPosition((d.start || 0) + (d.length || 0));
 return {range:{start,end}, severity:d.category===ts.DiagnosticCategory.Error?1:2,
         source:'TypeScript ' + ts.version,code:d.code,message:ts.flattenDiagnosticMessageText(d.messageText,'\n').slice(0,2048)};
});
process.stdout.write(JSON.stringify(result));
'''


def java_diagnostics(raw, text):
    result = []
    lines = text.splitlines() or ['']
    for line in raw.decode('utf-8', errors='replace').splitlines():
        match = re.match(r'(?:.*[/\\])?Main.java:(\d+):(\d+): (compiler\.(?:err|warn)\.[^: ]+)(?:: (.*))?', line)
        if not match:
            continue
        row, column = max(0, int(match[1]) - 1), max(0, int(match[2]) - 1)
        if row >= len(lines):
            continue
        column = min(column, len(lines[row].encode('utf-16-le')) // 2)
        result.append({'range': {'start': {'line': row, 'character': column},
                                 'end': {'line': row, 'character': min(column + 1, len(lines[row].encode('utf-16-le')) // 2)}},
                       'severity': 1 if match[3].startswith('compiler.err') else 2,
                       'source': 'Java', 'code': match[3], 'message': (match[3] + (': ' + match[4] if match[4] else ''))[:2048]})
        if len(result) == 100:
            break
    return result


async def snapshot_diagnostics(profile, root, text):
    c = configuration(profile.id)
    process = None
    with tempfile.TemporaryDirectory(prefix='zoj-diagnostics-', dir='/tmp') as directory:
        source = Path(directory) / profile.source_name
        source.write_text(text)
        if profile.engine == 'jdtls':
            release = '8' if profile.id == 'java8' else c['release']
            args = [c['jdk'] + '/bin/javac', '-J-Xmx256m', '-J-XX:+UseSerialGC', '-J-XX:ActiveProcessorCount=1',
                    '--release', release, '-proc:none', '-XDrawDiagnostics', '-Xmaxerrs', '100', '-Xmaxwarns', '100',
                    '-encoding', 'UTF-8', '-d', directory, str(source)]
        elif profile.engine == 'kotlin':
            args = [c['compiler'] + '/bin/kotlinc-jvm', '-J-Xmx256m', '-J-XX:+UseSerialGC',
                    '-J-XX:ActiveProcessorCount=1', '-J-Dkotlin.colors.enabled=false',
                    '-language-version', c['languageVersion'], '-api-version', c['apiVersion'],
                    '-jvm-target', c['jvmTarget'], '-d', str(Path(directory) / 'classes'), str(source)]
        elif profile.engine == 'rust-analyzer':
            args = [c['sysroot'] + '/bin/rustc', '--edition', '2024', '--emit=metadata', '--error-format=json',
                    '--crate-name', 'zoj_submission', '-o', str(Path(directory) / 'check.rmeta'), str(source)]
        else:
            args = [c['node'], '--max-old-space-size=256', '-e', TS_DIAGNOSTICS, str(source), str(root)]
        try:
            process = await asyncio.create_subprocess_exec(*args, cwd=root, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=524288,
                env=({**os.environ, 'JAVA_HOME': c['jdk'], 'JAVA_OPTS': '-Xmx256m -XX:+UseSerialGC -XX:ActiveProcessorCount=1'} if profile.engine == 'kotlin' else None))
            async def output():
                async def read(stream):
                    chunks, size = [], 0
                    while chunk := await stream.read(16384):
                        size += len(chunk)
                        if size > 524288:
                            raise ValueError('Compiler diagnostic budget exceeded')
                        chunks.append(chunk)
                    return b"".join(chunks)
                stdout, stderr = await asyncio.gather(read(process.stdout), read(process.stderr))
                await process.wait()
                return stdout, stderr
            stdout, stderr = await asyncio.wait_for(output(), 18 if profile.engine == "kotlin" else 10)
            if profile.engine == 'jdtls':
                if process.returncode not in (0, 1):
                    raise ValueError('Compiler diagnostic request failed')
                return java_diagnostics(stderr, text)
            if profile.engine == 'kotlin':
                diagnostics = []
                for line in (stdout + stderr).decode('utf-8', errors='replace').splitlines():
                    match = re.match(r'^(?:(e|w): )?(?:file://)?(?:.*[/\\])?Main.kt:(\d+):(\d+):? ?(?:(error|warning): )?(.*)$', line)
                    if not match:
                        continue
                    row, column = max(0, int(match[2]) - 1), max(0, int(match[3]) - 1)
                    lines = text.splitlines() or ['']
                    if row >= len(lines):
                        continue
                    end = min(column + 1, len(lines[row].encode('utf-16-le')) // 2)
                    diagnostics.append({'range': {'start': {'line': row, 'character': column}, 'end': {'line': row, 'character': end}},
                        'severity': 2 if match[1] == 'w' or match[4] == 'warning' else 1,
                        'source': 'Kotlin ' + c['languageVersion'], 'message': match[5][:2048]})
                    if len(diagnostics) == 100:
                        break
                if process.returncode not in (0, 1):
                    raise ValueError('Compiler diagnostic request failed')
                return diagnostics
            if profile.engine == 'rust-analyzer':
                diagnostics = []
                for line in stderr.decode('utf-8', errors='replace').splitlines():
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    spans = [p for p in item.get('spans', []) if p.get('is_primary') and p.get('file_name') == str(source)]
                    if not spans or item.get('level') not in {'error', 'warning'}:
                        continue
                    span = spans[0]
                    # rustc columns count Unicode scalar values; Monaco uses UTF-16.
                    lines = text.splitlines() or ['']
                    def position(row, col):
                        row = max(0, min(row - 1, len(lines) - 1))
                        return {'line': row, 'character': len(lines[row][:max(0, col - 1)].encode('utf-16-le')) // 2}
                    diagnostics.append({'range': {'start': position(span['line_start'], span['column_start']),
                                                   'end': position(span['line_end'], span['column_end'])},
                        'severity': 1 if item['level'] == 'error' else 2, 'source': 'Rust 1.90.0',
                        'code': (item.get('code') or {}).get('code'), 'message': item.get('message', '')[:2048]})
                    if len(diagnostics) == 100:
                        break
                if process.returncode not in (0, 1):
                    raise ValueError('Compiler diagnostic request failed')
                return diagnostics
            if process.returncode != 0:
                raise ValueError('Compiler diagnostic request failed')
            result = json.loads(stdout)
            if not isinstance(result, list) or len(result) > 100:
                raise ValueError('Invalid compiler diagnostics')
            return result
        finally:
            if process is not None:
                async def reap():
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    async def discard(stream):
                        while await stream.read(16384):
                            pass
                    await asyncio.gather(discard(process.stdout), discard(process.stderr))
                    await process.wait()
                cleanup = asyncio.create_task(reap())
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        # Repeated cancellation cannot leave a compiler child alive.
                        continue
                cleanup.result()


async def main():
    profile_id, directory, separator, *command = sys.argv[1:]
    if separator != '--' or not command:
        raise ValueError('Invalid trusted server command')
    profile, root = REGISTRY[profile_id], Path(directory)
    document = Document(profile.uri(root.name), profile.language_id)
    child = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=8192)
    reader = asyncio.StreamReader(limit=8192)
    protocol = asyncio.StreamReaderProtocol(reader)
    await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    lock = asyncio.Lock()
    initialize_id, pending = None, {}

    async def emit(value):
        async with lock:
            sys.stdout.buffer.write(encode_frame(value)); sys.stdout.buffer.flush()

    async def pull(item, text):
        request_id = item['id']
        try:
            diagnostics = await snapshot_diagnostics(profile, root, text)
            await emit({'jsonrpc': '2.0', 'id': request_id, 'result': {'kind': 'full', 'items': diagnostics}})
        except asyncio.CancelledError:
            raise
        except Exception:
            await emit({'jsonrpc': '2.0', 'id': request_id, 'error': {'code': -32603, 'message': 'Compiler diagnostics unavailable'}})
        finally:
            pending.pop(request_id, None)

    async def from_client():
        nonlocal initialize_id
        while True:
            item = await read_frame(reader)
            method = item.get('method')
            if method == 'initialize':
                initialize_id = item.get('id')
            elif method == 'textDocument/didOpen':
                document.open(item['params'])
            elif method == 'textDocument/didChange':
                document.change(item['params'])
            elif method == 'textDocument/didClose':
                document.opened = False
            elif method == 'textDocument/diagnostic':
                if not document.opened or item.get('params', {}).get('textDocument', {}).get('uri') != document.uri or pending:
                    await emit({'jsonrpc': '2.0', 'id': item['id'], 'error': {'code': -32800, 'message': 'Diagnostic request unavailable'}})
                else:
                    pending[item['id']] = asyncio.create_task(pull(item, document.text))
                continue
            elif method == '$/cancelRequest' and item.get('params', {}).get('id') in pending:
                pending[item['params']['id']].cancel()
                continue
            child.stdin.write(encode_frame(item)); await child.stdin.drain()

    async def from_server():
        while True:
            item = await read_frame(child.stdout)
            if initialize_id is not None and item.get('id') == initialize_id and isinstance(item.get('result'), dict):
                item['result']['capabilities']['diagnosticProvider'] = {'interFileDependencies': False, 'workspaceDiagnostics': False}
            if item.get('method') == 'textDocument/publishDiagnostics' and not isinstance(item.get('params', {}).get('version'), int):
                continue
            await emit(item)

    tasks = [asyncio.create_task(from_client()), asyncio.create_task(from_server())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in [*tasks, *pending.values()]:
            task.cancel()
        await asyncio.gather(*tasks, *list(pending.values()), return_exceptions=True)
        if child.returncode is None:
            child.kill()
        await child.wait()


if __name__ == '__main__':
    asyncio.run(main())

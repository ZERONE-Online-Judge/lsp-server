"""Development-only real-server stdio smoke; it never qualifies a runtime image.

Commands point to explicitly supplied, checksum-verified local tools. Fixture
projects contain only this tool's own text. Application/user code is not loaded.
"""
import argparse
import asyncio
from contextlib import suppress
import json
from pathlib import Path
import shutil
import tempfile

from zoj_lsp.profiles import REGISTRY, prepare_workspace
from zoj_lsp.protocol import PeerPolicy, encode_frame, parse_message, read_frame


class Stdio:
    def __init__(self, process, configuration, policy):
        self.process, self.configuration, self.policy = process, configuration, policy
        self.next_id = 0
        self.pending, self.diagnostics = {}, []
        self.reader = asyncio.create_task(self.receive())
        self.stderr = asyncio.create_task(self.discard_stderr())

    async def discard_stderr(self):
        while await self.process.stderr.read(4096):
            pass

    async def write(self, value):
        self.process.stdin.write(encode_frame(value))
        await asyncio.wait_for(self.process.stdin.drain(), 5)

    async def send(self, value):
        forwarded, immediate = self.policy.from_client(parse_message(json.dumps(value)))
        if immediate is not None:
            self.deliver(immediate)
        if forwarded is not None:
            await self.write(forwarded)

    def deliver(self, value):
        if value.get("method") == "textDocument/publishDiagnostics":
            self.diagnostics.append(value["params"])
        elif value.get("id") in self.pending:
            future = self.pending[value["id"]]
            if not future.done():
                if "error" in value:
                    future.set_exception(RuntimeError("Language-server request failed"))
                else:
                    future.set_result(value.get("result"))

    async def notify(self, method, params):
        await self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def request(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, 20)
        finally:
            self.pending.pop(request_id, None)

    async def receive(self):
        try:
            while True:
                value = await read_frame(self.process.stdout)
                forwarded, reply = self.policy.from_server(value)
                if reply is not None:
                    await self.write(reply)
                if forwarded is not None:
                    self.deliver(forwarded)
        except (asyncio.IncompleteReadError, EOFError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Language server exited"))

    async def close(self):
        with suppress(Exception):
            await asyncio.wait_for(self.request("shutdown", None), 2)
            await self.notify("exit", None)
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 3)
        except asyncio.TimeoutError:
            self.process.kill()
            await self.process.wait()
        for task in (self.reader, self.stderr):
            task.cancel()
        await asyncio.gather(self.reader, self.stderr, return_exceptions=True)


async def wait_diagnostics(client, uri, version, *, errors):
    deadline = asyncio.get_running_loop().time() + 20
    while asyncio.get_running_loop().time() < deadline:
        for item in reversed(client.diagnostics):
            if item.get("uri") != uri or item.get("version") != version:
                continue
            found = any(x.get("severity") == 1 for x in item.get("diagnostics", []))
            if found == errors:
                return len(item.get("diagnostics", []))
        await asyncio.sleep(0.05)
    raise AssertionError("Expected versioned diagnostics were not published")


async def check(profile, clangd, node, pyright):
    with tempfile.TemporaryDirectory(prefix="zoj-lsp-smoke-") as temporary:
        root, _ = prepare_workspace(profile, "a" * 32, base=Path(temporary))
        language = REGISTRY[profile]
        source = root / language.source_name
        uri = source.as_uri()
        if language.engine == "clangd":
            # Local SDK differs from production; this verifies wire/standard
            # behaviour only. The image qualification must use catalogue GCC.
            config_path = root / "compile_commands.json"
            compile_commands = json.loads(config_path.read_text())
            compile_commands[0]["arguments"][0] = shutil.which("g++" if language.language_id == "cpp" else "gcc")
            config_path.write_text(json.dumps(compile_commands))
            command = [clangd, "--enable-config=false", "--background-index=false", "--clang-tidy=false",
                       "--pch-storage=memory", "--log=error", "-j=1"]
            configuration = {}
            prefix = "#if !defined(ONLINE_JUDGE) || !defined(BOJ)\n#error Missing judge profile macros\n#endif\n"
            text = prefix + "struct ZojPoint { int coordinate; };\nint main(void) { struct ZojPoint point; point. }\n"
            completion_position = {"line": 4, "character": len("int main(void) { struct ZojPoint point; point.")}
            hover_position = {"line": 4, "character": len("int main(void) { struct ") + 2}
            expected = "coordinate"
            corrected = prefix + "struct ZojPoint { int coordinate; };\nint main(void) { struct ZojPoint point; point.coordinate = 3; return 0; }\n"
        else:
            command = [node, "--max-old-space-size=384", pyright, "--stdio"]
            configuration = {"python": {"pythonPath": shutil.which("python3"), "analysis": {
                "autoSearchPaths": False, "diagnosticMode": "openFilesOnly", "typeCheckingMode": "basic"}}}
            configuration["python.analysis"] = configuration["python"]["analysis"]
            text = "import math\ndef zoj_square(value: int) -> int:\n    return value * value\nresult = zoj_square(3)\nmath.sq\nbad: str = 1\n"
            completion_position = {"line": 4, "character": 7}
            hover_position = {"line": 3, "character": 15}
            expected = "sqrt"
            corrected = text.replace("math.sq\n", "math.sqrt(4)\n").replace("bad: str = 1", 'bad: str = "ok"')
        environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": temporary, "LANG": "C.UTF-8",
                       "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        process = await asyncio.create_subprocess_exec(*command, cwd=root, env=environment,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=8192)
        policy = PeerPolicy(REGISTRY[profile], "a" * 32)
        # The policy is exercised with a local fixture root; production uses
        # the container-private /workspace/<session> namespace instead.
        policy.document.uri, policy.root_uri = uri, root.as_uri()
        client = Stdio(process, configuration, policy)
        try:
            initialized = await client.request("initialize", {"processId": None, "rootUri": root.as_uri(),
                "workspaceFolders": [{"uri": root.as_uri(), "name": "smoke"}],
                "capabilities": {"workspace": {"configuration": True}, "textDocument": {
                    "publishDiagnostics": {"versionSupport": True},
                    "completion": {"completionItem": {"snippetSupport": False}}}}})
            assert initialized.get("capabilities")
            await client.notify("initialized", {})
            await client.notify("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": language.language_id, "version": 1, "text": text}})
            count = await wait_diagnostics(client, uri, 1, errors=True)
            result = await client.request("textDocument/completion", {"textDocument": {"uri": uri}, "position": completion_position})
            items = result.get("items", []) if isinstance(result, dict) else result
            assert any(expected in item.get("label", "") for item in items), "Expected semantic completion was missing"
            hover = await client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": hover_position})
            assert hover and hover.get("contents"), "Semantic hover was missing"
            definition = await client.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": hover_position})
            assert definition, "Current-document definition was missing"
            await client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": 2},
                "contentChanges": [{"text": corrected}]})
            await wait_diagnostics(client, uri, 2, errors=False)
            boundaries = []
            if language.engine == "clangd":
                if language.language_id == "cpp":
                    standards = [(201703, profile == "cpp14"),
                                 (202002, profile in {"cpp14", "cpp17"}),
                                 (202302, profile != "cpp23")]
                    expressions = [(f'static_assert(__cplusplus >= {value}L, "standard boundary");\n', errors)
                                   for value, errors in standards]
                else:
                    expressions = [(f'_Static_assert(__STDC_VERSION__ >= {value}L, "standard boundary");\n', errors)
                                   for value, errors in [(201112, profile == "c99"), (201710, profile != "c17")]]
            else:
                expressions = [("type ZojAlias = int\n", profile in {"python311", "pypy3"}),
                               ('template = t"{1}"\n', profile != "python314")]
            for version, (boundary_text, should_error) in enumerate(expressions, start=3):
                await client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                    "contentChanges": [{"text": boundary_text}]})
                await wait_diagnostics(client, uri, version, errors=should_error)
                boundaries.append({"source": boundary_text.strip(), "expected_error": should_error, "passed": True})
            await client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            return {"profile": profile, "initialize": True, "completion": expected, "hover": True,
                    "definition": True, "versioned_diagnostics": True, "diagnostics_cleared_after_edit": True,
                    "initial_diagnostic_count": count, "local_sdk_surrogate": True,
                    "production_peer_policy": True, "language_standard_boundaries": boundaries,
                    "runtime_image_qualified": False, "passed": True}
        finally:
            await client.close()


async def main(args):
    results = []
    for profile in ("c99", "c11", "c17", "cpp14", "cpp17", "cpp20", "cpp23",
                    "python311", "python313", "python314", "pypy3"):
        results.append(await check(profile, args.clangd, args.node, args.pyright))
    report = {"scope": "Local real-server stdio fixtures; not VM isolation, exact SDK or capacity qualification",
              "passed": True, "fixtures": results, "production_changes": 0}
    text = json.dumps(report, indent=2) + "\n"
    if args.report:
        Path(args.report).write_text(text)
    print(text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clangd", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--pyright", required=True)
    parser.add_argument("--report")
    asyncio.run(main(parser.parse_args()))

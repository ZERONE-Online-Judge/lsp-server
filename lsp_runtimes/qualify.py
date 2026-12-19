"""Explicit, bounded image smoke checks; never enable a production profile.

Without --execute this module only prints a plan. Real checks require a dedicated
Docker daemon with runsc and operator-imported immutable SDK/analysis images.
Only built-in fixtures are sent; application accounts, source and keys are absent.
"""
import argparse
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import time
from uuid import uuid4

from zoj_judge_formats.catalog import CATALOG_DIGEST
from zoj_lsp_auth import ANALYSIS_PROFILE_IDS
from zoj_lsp.profiles import IMAGE, REGISTRY, configuration_digest
from zoj_lsp.protocol import PeerPolicy, parse_message
from zoj_lsp.runtime import DockerRuntime, RuntimeUnavailable
from zoj_lsp.settings import Settings
from zoj_lsp.server_entrypoint import MULTI_ROOT
from zoj_lsp.warmup import prime

ROOT = Path(__file__).resolve().parents[1]
PROFILES = tuple(REGISTRY)
SOURCES = ("zoj_lsp/profiles.py", "zoj_lsp/protocol.py", "zoj_lsp/server_entrypoint.py", "zoj_lsp/languages_extra.py", "zoj_lsp/engine_launch.py", "zoj_lsp/diagnostics_proxy.py",
           "zoj_judge_formats/catalog.py", "zoj_judge_formats/languages.py")
IMAGE_RECEIPT = (
    "import hashlib,json;from pathlib import Path;"
    "root=Path('/opt/zoj-lsp/python');"
    "print(json.dumps({'installed':json.loads(Path('/opt/zoj-lsp/installed.json').read_text()),"
    "'sources':{name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in " + repr(SOURCES) + "}}))"
)


def plan(images, sdk_image):
    if not set(images).issubset({item.engine for item in REGISTRY.values()}) or not images or any(not IMAGE.fullmatch(value) for value in [sdk_image, *images.values()]):
        raise ValueError("Supply immutable SDK and both language-engine image references")
    return {"schemaVersion": 1, "catalogDigest": CATALOG_DIGEST, "sdkImage": sdk_image,
            "images": images, "profiles": [key for key in PROFILES if REGISTRY[key].engine in images], "runtime": "runsc", "maximumConcurrentSessions": 1,
            "maximumFunctionalSeconds": 240, "source": "built-in-fixtures-only", "automaticActivation": False,
            "maximumConfiguredMemoryReservationMiB": max(REGISTRY[key].memory_mb for key in PROFILES),
            "memoryUsageMeasurement": "not_run", "admissionAndIdleCleanupMeasurement": "not_run",
            "qualification": {"functional": "not_run", "isolation": "not_run", "concurrentLoad": "not_run"},
            "runtimeImageQualified": False,
            "serverLockSha256": hashlib.sha256((ROOT / "lsp_runtimes/servers.lock.json").read_bytes()).hexdigest()}


def configuration_evidence(item, profile):
    """Check actual Docker metadata, never copy environment/source to reports."""
    host, config = item["HostConfig"], item["Config"]
    tmpfs = host.get("Tmpfs", {})
    nproc = [limit for limit in (host.get("Ulimits") or []) if limit.get("Name") == "nproc"]
    checks = {
        "runtime": host.get("Runtime") == "runsc",
        "networkNone": host.get("NetworkMode") == "none",
        "readOnlyRoot": host.get("ReadonlyRootfs") is True,
        "unprivileged": not host.get("Privileged") and config.get("User") == "10001:10001",
        "capabilitiesDropped": "ALL" in host.get("CapDrop", []),
        "noNewPrivileges": bool(set(host.get("SecurityOpt", [])).intersection({
            "no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"})),
        "memory": host.get("Memory") == profile.memory_mb * 1024**2,
        "noExtraSwap": host.get("MemorySwap") == host.get("Memory"),
        "cpu": host.get("NanoCpus") == int(profile.cpu * 10**9),
        "pids": host.get("PidsLimit") == profile.pids,
        "virtualProcessLimit": len(nproc) == 1 and all(type(nproc[0].get(key)) is int
            and nproc[0][key] == profile.pids for key in ("Soft", "Hard")),
        "analysisOutputNotPersisted": host.get("LogConfig", {}).get("Type") == "none",
        "openFileLimit": any(limit.get("Name") == "nofile" and limit.get("Soft") == profile.open_files
                             and limit.get("Hard") == profile.open_files for limit in (host.get("Ulimits") or [])),
        "privateNamespaces": host.get("PidMode", "") != "host" and host.get("IpcMode", "private") != "host",
        "noHostMounts": not host.get("Binds") and all(mount.get("Type") == "tmpfs"
            and mount.get("Destination") in {"/workspace", "/tmp"} for mount in item.get("Mounts", [])),
        "boundedTemporaryStorage": set(tmpfs) == {"/workspace", "/tmp"} and all(
            all(option in tmpfs[path].split(",") for option in ("noexec", "nosuid", "nodev", "mode=0700"))
            and f"size={size}m" in tmpfs[path].split(",")
            for path, size in (("/workspace", profile.workspace_mb), ("/tmp", profile.temporary_mb))),
    }
    if not all(checks.values()):
        raise RuntimeUnavailable("Analysis container configuration did not match its resource boundary")
    return {"checks": checks, "memoryBytes": host["Memory"], "nanoCpus": host["NanoCpus"], "pids": host["PidsLimit"]}


def image_receipt_evidence(value, engine):
    lock_bytes = (ROOT / "lsp_runtimes/servers.lock.json").read_bytes()
    specification = json.loads(lock_bytes)["engines"][engine]
    installed = value.get("installed", {})
    expected_sources = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCES}
    if (installed.get("engine") != engine or installed.get("engineVersion") != specification["version"]
            or installed.get("catalogDigest") != CATALOG_DIGEST
            or installed.get("serverLockSha256") != hashlib.sha256(lock_bytes).hexdigest()
            or installed.get("archiveChecksum") != specification["checksum"]
            or value.get("sources") != expected_sources):
        raise RuntimeUnavailable("Analysis image source and server-lock receipt mismatch")
    return {"engine": engine, "version": specification["version"], "sources": expected_sources,
            "serverLockSha256": installed["serverLockSha256"]}


class Client:
    def __init__(self, session, policy):
        self.session, self.policy = session, policy
        self.next_id, self.pending, self.diagnostics = 0, {}, []
        self.capabilities = {}
        self.reader = asyncio.create_task(self.receive())

    async def receive(self):
        try:
            while True:
                forwarded, reply = self.policy.from_server(await self.session.read())
                if reply is not None:
                    await self.session.send(reply)
                if forwarded is None:
                    continue
                if forwarded.get("method") == "textDocument/publishDiagnostics":
                    self.diagnostics.append(forwarded["params"])
                    del self.diagnostics[:-16]
                elif forwarded.get("id") in self.pending:
                    future = self.pending[forwarded["id"]]
                    if not future.done():
                        if "error" in forwarded:
                            future.set_exception(RuntimeUnavailable("Fixture language request failed"))
                        else:
                            future.set_result(forwarded.get("result"))
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeUnavailable("Fixture language server stopped"))

    async def send(self, value):
        forwarded, immediate = self.policy.from_client(parse_message(json.dumps(value)))
        if (immediate is not None and value["method"] == "initialize" and "result" in immediate
                and immediate.get("id") in self.pending):
            self.pending[immediate["id"]].set_result(immediate["result"])
            return
        if immediate is not None:
            raise RuntimeUnavailable("Fixture was rejected by production peer policy")
        if forwarded is not None:
            await self.session.send(forwarded)

    async def notify(self, method, params):
        await self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def request(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self.pending[request_id] = asyncio.get_running_loop().create_future()
        try:
            await self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(self.pending[request_id], 60 if method == "initialize" else 20)
        finally:
            self.pending.pop(request_id, None)

    async def diagnostics_for(self, version, *, errors):
        deadline = time.monotonic() + 35
        for attempt in range(600):
            if time.monotonic() >= deadline:
                break
            if self.capabilities.get("diagnosticProvider") and attempt % 10 == 0:
                report = await self.request("textDocument/diagnostic", {"textDocument": {"uri": self.policy.document.uri}})
                if isinstance(report, dict) and report.get("kind") == "full":
                    self.diagnostics.append({"uri": self.policy.document.uri, "version": version, "diagnostics": report.get("items", [])})
            for item in reversed(self.diagnostics):
                if item.get("uri") == self.policy.document.uri and item.get("version") == version:
                    found = any(entry.get("severity") == 1 for entry in item.get("diagnostics", []))
                    if found == errors:
                        return
            await asyncio.sleep(0.05)
        raise RuntimeUnavailable("Expected versioned fixture diagnostics were missing")

    async def close(self):
        with suppress(Exception):
            await asyncio.wait_for(self.request("shutdown", None), 2)
            await self.notify("exit", None)
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)


async def exercise(session, profile, session_id, policy=None):
    client = Client(session, policy or PeerPolicy(profile, session_id))
    uri = profile.uri(session_id)
    try:
        initialized = await client.request("initialize", {"processId": None, "capabilities": {
            "workspace": {"configuration": True}, "textDocument": {"publishDiagnostics": {"versionSupport": True}}}})
        if not initialized or not initialized.get("capabilities"):
            raise RuntimeUnavailable("Language server did not initialize")
        client.capabilities = initialized["capabilities"]
        await client.notify("initialized", {})
        if profile.engine == "clangd":
            prefix = "#if !defined(ONLINE_JUDGE) || !defined(BOJ)\n#error Missing profile macros\n#endif\n"
            prefix += "#include <vector>\n" if profile.language_id == "cpp" else "#include <stdio.h>\n"
            text = prefix + "struct ZojPoint { int coordinate; };\nint main(void) { struct ZojPoint point; point. }\n"
            completion = {"line": 5, "character": len("int main(void) { struct ZojPoint point; point.")}
            hover = {"line": 5, "character": len("int main(void) { struct ") + 2}
            corrected = text.replace("point. }", "point.coordinate = 3; return 0; }")
            expected = "coordinate"
        elif profile.engine == "pyright":
            text = "import math\ndef zoj_square(value: int) -> int:\n    return value * value\nresult = zoj_square(3)\nmath.sq\nbad: str = 1\n"
            completion, hover, expected = {"line": 4, "character": 7}, {"line": 3, "character": 15}, "sqrt"
            corrected = text.replace("math.sq\n", "math.sqrt(4)\n").replace("bad: str = 1", 'bad: str = "ok"')
        else:
            from .fixtures_extra import fixture
            text, corrected, completion, hover, expected = fixture(profile)
        await client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": profile.language_id, "version": 1, "text": text}})
        await client.diagnostics_for(1, errors=True)
        completion_deadline = time.monotonic() + 15
        while True:
            value = await client.request("textDocument/completion", {"textDocument": {"uri": uri}, "position": completion})
            entries = value.get("items", []) if isinstance(value, dict) else value
            if entries and any(expected in entry.get("label", "") for entry in entries):
                break
            if time.monotonic() >= completion_deadline:
                raise RuntimeUnavailable("Expected fixture completion was missing")
            await asyncio.sleep(0.25)
        if profile.engine == "kotlin":
            candidate = next(entry for entry in entries if expected in entry.get("label", ""))
            resolved = await client.request("completionItem/resolve", candidate)
            if not isinstance(resolved, dict) or resolved.get("label") != candidate.get("label"):
                raise RuntimeUnavailable("Deferred completion did not resolve")
            # Kotlin can return an empty edit even after resolve with snippets
            # disabled. The shared editor's tested fallback inserts this symbol
            # over the typed word; it never applies an empty cursor-only edit.
            name = resolved["label"].split("(", 1)[0].strip()
            if not resolved.get("textEdit", {}).get("newText") and not name.isidentifier():
                raise RuntimeUnavailable("Deferred completion has no safe symbol fallback")
        value = await client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": hover})
        if not value or not value.get("contents"):
            raise RuntimeUnavailable("Fixture hover was missing")
        value = await client.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": hover})
        if not value:
            raise RuntimeUnavailable("Current-document fixture definition was missing")
        await client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": 2},
                                                     "contentChanges": [{"text": corrected}]})
        await client.diagnostics_for(2, errors=False)
        if profile.language_id == "cpp":
            boundaries = [(f'static_assert(__cplusplus >= {value}L, "profile standard");\n', errors)
                          for value, errors in [(201703, profile.id == "cpp14"),
                                                (202002, profile.id in {"cpp14", "cpp17"}),
                                                (202302, profile.id != "cpp23")]]
        elif profile.language_id == "c":
            boundaries = [(f'_Static_assert(__STDC_VERSION__ >= {value}L, "profile standard");\n', errors)
                          for value, errors in [(201112, profile.id == "c99"), (201710, profile.id != "c17")]]
        elif profile.engine == "pyright":
            boundaries = [("type ZojAlias = int\n", profile.id in {"python311", "pypy3"}),
                          ('template = t"{1}"\n', profile.id != "python314")]
        else:
            from .fixtures_extra import boundaries as extra_boundaries
            boundaries = extra_boundaries(profile)
        for version, (text, errors) in enumerate(boundaries, start=3):
            await client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                                                         "contentChanges": [{"text": text}]})
            await client.diagnostics_for(version, errors=errors)
        from .fixtures_extra import standard_fixture
        standard = standard_fixture(profile)
        if standard:
            text, at, expected = standard
            await client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": 20},
                                                         "contentChanges": [{"text": text}]})
            deadline = time.monotonic() + 15
            while True:
                value = await client.request("textDocument/completion", {"textDocument": {"uri": uri}, "position": at})
                values = value.get("items", []) if isinstance(value, dict) else value
                if values and any(expected in entry.get("label", "") for entry in values):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeUnavailable("Standard library completion was missing")
                await asyncio.sleep(0.25)
        await client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        return {"initialize": True, "completion": True, "hover": True, "definition": True,
                "versionedDiagnostics": True, "diagnosticsClearAfterEdit": True, "standardLibraryCompletion": True,
                "languageStandardBoundaryCount": len(boundaries)}
    finally:
        await client.close()


async def run_trial(runtime, profile_id, image, *, cross_profile=False):
    profile, sid = REGISTRY[profile_id], uuid4().hex
    if cross_profile:
        peers = tuple(k for k, p in REGISTRY.items() if p.engine == profile.engine)
        if profile.engine not in MULTI_ROOT or len(peers) < 2:
            raise ValueError("Cross-profile qualification requires a multi-root engine")
        seed = REGISTRY[peers[0] if profile_id != peers[0] else peers[-1]]
        policy = PeerPolicy(seed, sid, peers=peers)
        session = await runtime.start(seed, sid, image, peers=peers)
    else:
        session = await runtime.start(profile, sid, image)
    result = {"profileId": profile_id, "image": image, "sessionId": sid, "containerName": session.name,
              "configurationDigest": configuration_digest(profile_id), "passed": False, "cleanupConfirmed": False}
    started = time.monotonic()
    try:
        item = None
        for _ in range(20):
            item = await runtime.inspect(session.name)
            if item is not None:
                break
            await asyncio.sleep(0.1)
        if item is None:
            raise RuntimeUnavailable("Analysis container did not start")
        result["configuration"] = configuration_evidence(item, profile)
        raw = await runtime.command("exec", "--user", "10001:10001", session.name, "python", "-c", IMAGE_RECEIPT)
        result["imageReceipt"] = image_receipt_evidence(json.loads(raw), profile.engine)
        if cross_profile:
            result["seed"] = seed.id
            initialized = await asyncio.wait_for(prime(session, policy), 75)
            public = uuid4().hex
            policy.bind_prepared(public, initialized, profile_id)
            trial = exercise(session, profile, public, policy)
        else:
            trial = exercise(session, profile, sid)
        result["functional"] = await asyncio.wait_for(trial, 240)
        result["passed"] = True
    except Exception as error:
        # Neither compiler diagnostics, source nor raw daemon output enters a receipt.
        result["failure"] = type(error).__name__
        known = {"Expected versioned fixture diagnostics were missing", "Expected fixture completion was missing",
                 "Fixture hover was missing", "Current-document fixture definition was missing", "Language server did not initialize",
                 "Language server did not start", "Fixture language server stopped", "Fixture language request failed",
                 "Analysis image source and server-lock receipt mismatch", "Analysis container configuration did not match its resource boundary"}
        if str(error) in known:
            result["failureStage"] = str(error)
    finally:
        try:
            if await session.close() and await runtime.inspect(session.name) is None:
                result["cleanupConfirmed"] = True
        except Exception as error:
            result["cleanupFailure"] = type(error).__name__
        result["elapsedSeconds"] = round(time.monotonic() - started, 6)
        result["passed"] = result["passed"] and result["cleanupConfirmed"]
    return result


async def execute(images, sdk_image, *, report=None, record=None):
    report = report if report is not None else plan(images, sdk_image)
    report.setdefault("instanceId", uuid4().hex)
    record = record or (lambda value: None)
    record(report)
    cross_profile = report.get("crossProfile", False)
    settings = Settings(env="production", enabled=False, issuer_keys={}, issuer_origins={},
        warm_engines={k: 1 for k in images} if cross_profile else {},
        container_runtime="runsc", docker_binary="/usr/bin/docker", state_dir=Path("/var/lib/zoj-lsp-qualification"))
    runtime = DockerRuntime(settings, report["instanceId"])
    # No image pulls, daemon changes, VM provisioning or application sessions.
    runtimes = json.loads(await runtime.command("info", "--format", "{{json .Runtimes}}"))
    if "runsc" not in runtimes:
        raise RuntimeUnavailable("The dedicated Docker daemon has no runsc runtime")
    selected = report["profiles"]
    manifest = {profile: {"engine": REGISTRY[profile].engine, "image": images[REGISTRY[profile].engine]} for profile in selected}
    await runtime.verify_profiles(manifest)
    for engine, reference in images.items():
        metadata = json.loads(await runtime.command("image", "inspect", reference))[0]
        if metadata["Config"].get("Labels", {}).get("kr.zoj.lsp.toolchain-image") != sdk_image:
            raise RuntimeUnavailable("Analysis image SDK pin does not match the reviewed toolchain")
    report["trials"] = []
    for profile in selected:
        report["pendingProfileId"] = profile
        record(report)
        trial = await run_trial(runtime, profile, images[REGISTRY[profile].engine], cross_profile=cross_profile)
        report["trials"].append(trial)
        report.pop("pendingProfileId", None)
        record(report)
        if not trial["passed"]:
            break
    passed = len(report["trials"]) == len(selected) and all(trial["passed"] for trial in report["trials"])
    report["qualification"] = {"functional": "passed" if passed else "failed",
        "isolation": "configuration_verified_only" if passed else "incomplete", "concurrentLoad": "not_run"}
    report["passed"] = passed
    return report


def reserve_report(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(descriptor, "w")


def record_report(output, report):
    output.seek(0)
    output.truncate()
    json.dump(report, output, indent=2, sort_keys=True)
    output.write("\n")
    output.flush()
    os.fsync(output.fileno())


def write_report(path, report):
    with reserve_report(path) as output:
        record_report(output, report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--toolchain-image", required=True)
    for engine in {item.engine for item in REGISTRY.values()}:
        parser.add_argument("--" + engine + "-image")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--cross-profile", action="store_true",
                        help="Prime a different profile before every clangd or Pyright trial")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    images = {engine: value for engine in {item.engine for item in REGISTRY.values()}
              if (value := getattr(args, engine.replace("-", "_") + "_image"))}
    report = plan(images, args.toolchain_image)
    if args.cross_profile:
        if set(images) - MULTI_ROOT:
            parser.error("Cross-profile checks require multi-root engines")
        report.update(crossProfile=True, maximumFunctionalSeconds=315)
    if args.execute:
        if args.report is None or args.report.exists():
            parser.error("Execution requires a new private report path")
        report["instanceId"] = uuid4().hex
        # Reserve the private receipt before contacting Docker. Keeping this
        # descriptor open avoids path replacement and preserves recovery labels
        # and completed trials even if a later preflight or fixture fails.
        with reserve_report(args.report) as output:
            record_report(output, report)
            try:
                report = asyncio.run(execute(images, args.toolchain_image, report=report,
                    record=lambda value: record_report(output, value)))
            except Exception as error:
                report.update(passed=False, failure=type(error).__name__)
            record_report(output, report)
        print(json.dumps({"passed": report.get("passed", False), "runtimeImageQualified": False,
                          "trialCount": len(report.get("trials", []))}))
        return 0 if report.get("passed") else 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

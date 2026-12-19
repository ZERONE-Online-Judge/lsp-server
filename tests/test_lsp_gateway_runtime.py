import ast
import asyncio
from dataclasses import replace
import json
from pathlib import Path

import pytest

from zoj_judge_formats.catalog import CATALOG_DIGEST, PROFILES
from zoj_lsp.profiles import REGISTRY, configuration, configuration_digest, load_manifest, prepare_workspace
from zoj_lsp.runtime import DockerRuntime, LABEL_INSTANCE, LABEL_MANAGED, RuntimeUnavailable
from zoj_lsp.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("body", [b"", b"Content-Length: 12\r\n\r\n{", b"Content-Len"])
def test_analyzer_eof_is_runtime_unavailable_instead_of_client_protocol_error(body):
    from types import SimpleNamespace
    from zoj_lsp.runtime import ContainerSession
    async def run():
        reader = asyncio.StreamReader();reader.feed_data(body);reader.feed_eof()
        session = ContainerSession.__new__(ContainerSession)
        session.process = SimpleNamespace(stdout=reader)
        with pytest.raises(RuntimeUnavailable, match="ended its output stream"):
            await session.read()
    asyncio.run(run())


def test_live_malformed_frame_stays_a_protocol_error_and_valid_final_frame_is_delivered():
    from types import SimpleNamespace
    from zoj_lsp.protocol import ProtocolError, encode_frame
    from zoj_lsp.runtime import ContainerSession
    async def run():
        reader = asyncio.StreamReader();reader.feed_data(b"Broken header\r\n")
        session = ContainerSession.__new__(ContainerSession)
        session.process = SimpleNamespace(stdout=reader)
        with pytest.raises(ProtocolError):await session.read()
        reader = asyncio.StreamReader()
        message = {"jsonrpc": "2.0", "id": 1, "result": None}
        reader.feed_data(encode_frame(message));reader.feed_eof()
        session.process = SimpleNamespace(stdout=reader)
        assert await session.read() == message
        with pytest.raises(RuntimeUnavailable):await session.read()
    asyncio.run(run())


def test_catalogue_registry_and_disabled_manifest_are_complete_but_not_advertised():
    assert set(REGISTRY) == set(PROFILES) and len(REGISTRY) == 22
    assert len({item.engine for item in REGISTRY.values()}) == 8
    path = ROOT / "deploy/lsp/profiles.disabled.json"
    assert load_manifest(path) == {}
    data = json.loads(path.read_text())
    assert set(data["profiles"]) == set(REGISTRY)
    for key, entry in data["profiles"].items():
        assert entry["qualified"] is False and entry["configurationDigest"] == configuration_digest(key)


@pytest.mark.parametrize("profile,standard,compiler", [
    ("c99", "-std=gnu99", "gcc-11.1.0/bin/gcc"), ("c11", "-std=gnu11", "gcc-11.1.0/bin/gcc"),
    ("c17", "-std=gnu17", "gcc-11.1.0/bin/gcc"), ("cpp14", "-std=gnu++14", "gcc-11.1.0/bin/g++"),
    ("cpp17", "-std=gnu++17", "gcc-11.1.0/bin/g++"), ("cpp20", "-std=gnu++20", "gcc-11.1.0/bin/g++"),
    ("cpp23", "-std=gnu++23", "/usr/bin/g++"),
])
def test_clangd_workspace_keeps_exact_catalogue_standard_driver_and_macros(tmp_path, profile, standard, compiler):
    directory, command = prepare_workspace(profile, "b" * 32, base=tmp_path)
    database = json.loads((directory / "compile_commands.json").read_text())
    args = database[0]["arguments"]
    assert args[0].endswith(compiler) and standard in args
    assert "-DONLINE_JUDGE" in args and "-DBOJ" in args
    assert database[0]["file"] == str(directory / PROFILES[profile]["sourceName"])
    assert "--enable-config=false" in command and "--background-index=false" in command
    assert "--query-driver=" + args[0] in command
    assert (directory / PROFILES[profile]["sourceName"]).read_text() == ""


@pytest.mark.parametrize("profile,version", [("python311", "3.11"), ("python313", "3.13"),
                                             ("python314", "3.14"), ("pypy3", "3.10")])
def test_python_workspace_separates_grammar_interpreter_and_library_search(tmp_path, profile, version):
    directory, command = prepare_workspace(profile, "c" * 32, base=tmp_path)
    settings = json.loads((directory / "pyrightconfig.json").read_text())
    assert settings["pythonVersion"] == version and settings["include"] == ["Main.py"]
    assert command[0] == PROFILES["javascript"]["run"][0]
    assert configuration(profile)["pythonPath"] == PROFILES[profile]["run"][0]
    assert configuration(profile)["analysis"]["autoSearchPaths"] is False


def manifest(tmp_path, **changes):
    entry = {"qualified": True, "engine": "clangd", "image": "sha256:" + "a" * 64,
             "configurationDigest": configuration_digest("cpp17"), "qualificationReportSha256": "b" * 64}
    entry.update(changes)
    path = tmp_path / "qualified.json"
    path.write_text(json.dumps({"schemaVersion": 1, "catalogDigest": CATALOG_DIGEST, "profiles": {"cpp17": entry}}))
    return path


@pytest.mark.parametrize("changes", [{"image": "runtime:latest"}, {"engine": "pyright"},
    {"configurationDigest": "0" * 64}, {"qualificationReportSha256": None}])
def test_stale_unpinned_or_unqualified_images_fail_closed(tmp_path, changes):
    with pytest.raises(ValueError):
        load_manifest(manifest(tmp_path, **changes))


def test_docker_command_has_no_host_mounts_network_secrets_or_user_command_path():
    runtime = DockerRuntime(Settings(), "d" * 32)
    profile = REGISTRY["cpp17"]
    args = runtime.arguments(profile, "e" * 32, "sha256:" + "a" * 64, "zoj-lsp-exact")
    assert args[:3] == ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
    assert args[args.index("--network") + 1] == "none" and "--read-only" in args
    assert args[args.index("--user") + 1] == "10001:10001"
    assert args[args.index("--runtime") + 1] == "runsc"
    assert args[args.index("--log-driver") + 1] == "none"
    assert args[args.index("--memory") + 1] == args[args.index("--memory-swap") + 1] == "1024m"
    assert args[args.index("--pids-limit") + 1] == "96" and "--cpus" in args
    assert "--mount" not in args and "-v" not in args and "--privileged" not in args
    assert len([x for x in args if x.startswith(("/workspace:rw,noexec,nosuid,nodev,size=", "/tmp:rw,noexec,nosuid,nodev,size="))]) == 2
    assert args[-3:] == ["sha256:" + "a" * 64, "-m", "zoj_lsp.server_entrypoint"]
    assert "SSO_" not in str(args) and "ISSUER_KEYS" not in str(args) and "JUDGE_" not in str(args)


def test_runtime_image_attestation_rejects_a_moving_identity_or_wrong_catalogue(tmp_path):
    async def run():
        runtime = DockerRuntime(Settings(), "d" * 32)
        item = load_manifest(manifest(tmp_path))
        image = {"Id": "sha256:" + "a" * 64, "Config": {"Labels": {
            "kr.zoj.lsp.engine": "clangd", "kr.zoj.lsp.catalog-digest": CATALOG_DIGEST}}}
        async def command(*args, **kwargs):
            return json.dumps([image]).encode()
        runtime.command = command
        await runtime.verify_profiles(item)
        image["Id"] = "sha256:" + "c" * 64
        with pytest.raises(RuntimeUnavailable):
            await runtime.verify_profiles(item)
        image["Id"] = "sha256:" + "a" * 64
        image["Config"]["Labels"]["kr.zoj.lsp.catalog-digest"] = "0" * 64
        with pytest.raises(RuntimeUnavailable):
            await runtime.verify_profiles(item)
    asyncio.run(run())


@pytest.mark.parametrize("profile_id,pids", [("cpp17", 96), ("python314", 96), ("python311", 48)])
def test_virtual_nproc_and_host_pid_budget_use_the_same_profile_limit(profile_id, pids):
    runtime = DockerRuntime(Settings(), "d" * 32)
    profile = replace(REGISTRY[profile_id], pids=pids)
    args = runtime.arguments(profile, "e" * 32, "sha256:" + "a" * 64, "zoj-lsp-exact")
    limits = [args[index + 1] for index, value in enumerate(args[:-1]) if value == "--ulimit"]
    assert args[args.index("--pids-limit") + 1] == str(pids)
    assert limits.count(f"nproc={pids}:{pids}") == 1
    assert "nofile=128:128" in limits and "core=0:0" in limits
    assert args[args.index("--user") + 1] == "10001:10001"
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges=true" in args


def test_cleanup_only_removes_the_exact_persistent_instance_owned_container():
    async def run():
        runtime = DockerRuntime(Settings(), "d" * 32)
        calls = []
        present = [True]
        item = {"Id": "a" * 64, "Name": "/zoj-lsp-owned", "Config": {"Labels": {
            LABEL_INSTANCE: "d" * 32, LABEL_MANAGED: "v1"}}}
        async def command(*args, **kwargs):
            calls.append(args)
            if args[0] == "inspect":
                return json.dumps([item]).encode() if present[0] else None
            if args[0] == "rm":
                present[0] = False
            return b""
        runtime.command = command
        await runtime.remove_owned("zoj-lsp-owned")
        assert [call for call in calls if call[0] == "rm"] == [("rm", "--force", "a" * 64)]
        assert ("ps", "-aq", "--filter", "id=" + "a" * 64) in calls
        assert ("ps", "-aq", "--filter", "name=^/zoj-lsp-owned$") in calls
        calls.clear()
        present[0] = True
        item["Config"]["Labels"][LABEL_INSTANCE] = "another-instance"
        with pytest.raises(RuntimeUnavailable):
            await runtime.remove_owned("zoj-lsp-owned")
        assert all(call[0] != "rm" for call in calls)
    asyncio.run(run())


def test_daemon_failure_is_not_misclassified_as_successful_container_cleanup():
    async def run():
        runtime = DockerRuntime(Settings(), "d" * 32)
        async def command(*args, **kwargs):
            if args[0] == "inspect":
                return None
            raise RuntimeUnavailable("daemon unavailable")
        runtime.command = command
        with pytest.raises(RuntimeUnavailable):
            await runtime.remove_owned("zoj-lsp-owned")
    asyncio.run(run())


def test_deployment_is_separate_disabled_single_owner_and_strips_browser_cookies():
    compose = (ROOT / "compose.lsp.yml").read_text()
    dockerfile = (ROOT / "Dockerfile.lsp").read_text()
    nginx = (ROOT / "deploy/lsp/nginx.conf").read_text()
    assert "--workers\", \"1" in dockerfile and "--ws-max-size\", \"2097152" in dockerfile
    assert "--ws-max-queue\", \"4" in dockerfile and "lsp-state:/data" in compose
    assert "LSP_ENABLED=false" in (ROOT / "deploy/lsp/gateway.env.example").read_text()
    assert "proxy_set_header Upgrade $http_upgrade" in nginx
    assert "proxy_set_header Cookie \"\"" in nginx and "access_log off" in nginx
    assert not (ROOT / "zoj_sso").exists()
    assert not (ROOT / "zoj_shared_judge").exists()


def test_standalone_runtime_imports_do_not_require_product_service_packages():
    packages = {"zoj_lsp", "zoj_lsp_auth", "zoj_judge_formats", "lsp_runtimes"}
    dependencies = set()
    for package in packages:
        for path in (ROOT / package).glob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if isinstance(node, ast.Import):
                    dependencies.update(item.name.split(".")[0] for item in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    dependencies.add(node.module.split(".")[0])
    assert {name for name in dependencies if name.startswith("zoj_")} <= packages
    assert {path.name for path in ROOT.glob("zoj_*") if path.is_dir()} == packages - {"lsp_runtimes"}


def test_multi_root_uses_only_qualified_compilers_and_distinct_source_files(tmp_path):
    from zoj_lsp.server_entrypoint import prepare_roots, workspace_ids
    sid = "e" * 32
    keys = ("c11", "cpp14", "cpp23")
    root, command = prepare_roots("cpp14", sid, keys, base=tmp_path)
    assert root == tmp_path / sid
    drivers = sorted({configuration(k)["compiler"] for k in keys})
    assert "--query-driver=" + ",".join(drivers) in command
    for key, directory in workspace_ids("cpp14", sid, keys).items():
        project = tmp_path / directory
        entry, = json.loads((project / "compile_commands.json").read_text())
        assert entry["file"] == str(project / REGISTRY[key].source_name)
        assert [a for a in entry["arguments"] if a.startswith("-std=")] == [
            a for a in PROFILES[key]["compile"] if a.startswith("-std=")]
    with pytest.raises(ValueError, match="Incompatible"):
        workspace_ids("c11", sid, ("c11", "pypy3"))
    with pytest.raises(ValueError, match="Incompatible"):
        workspace_ids("java8", sid, ("java8", "java21"))


def test_interpreter_configuration_scoped_to_private_folder(tmp_path):
    from zoj_lsp.protocol import PeerPolicy, ProtocolError
    keys = ("python311", "python314", "pypy3")
    policy = PeerPolicy(REGISTRY["python311"], "c" * 32, peers=keys)
    policy.initialized = True
    policy.document.version = 0
    with pytest.raises(ProtocolError):
        policy.bind_prepared("a" * 32, {}, "python313")
    policy.bind_prepared("a" * 32, {}, "pypy3")
    query = [{"section": "python.pythonPath", "scopeUri": f["uri"] + "/Main.py"} for f in policy.folders]
    _, reply = policy.from_server({"jsonrpc": "2.0", "id": 4, "method": "workspace/configuration",
                                   "params": {"items": query + [{"section": "python.pythonPath"}]}})
    assert reply["result"] == [configuration(key)["pythonPath"] for key in (*keys, "pypy3")]


def test_engine_mode_rejects_legacy_images_without_layout_marker():
    runtime = DockerRuntime(Settings(warm_engines={"clangd": 1}), "b" * 32)
    image = "sha256:" + "f" * 64
    labels = {"kr.zoj.lsp.engine": "clangd", "kr.zoj.lsp.catalog-digest": CATALOG_DIGEST}

    async def inspect_image(*args):
        return json.dumps([{"Id": image, "Config": {"Labels": labels}}]).encode()

    runtime.command = inspect_image
    manifest = {"cpp17": {"engine": "clangd", "image": image}}
    with pytest.raises(RuntimeUnavailable, match="workspace layout"):
        asyncio.run(runtime.verify_profiles(manifest))
    labels["kr.zoj.lsp.pool-layout"] = "v1"
    asyncio.run(runtime.verify_profiles(manifest))

"""Qualification preparation is inert by default and cannot enable profiles."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import stat

import pytest

from lsp_runtimes import qualify
from zoj_lsp.profiles import REGISTRY
from zoj_lsp.runtime import RuntimeUnavailable

IMAGES = {"clangd": "sha256:" + "a" * 64, "pyright": "sha256:" + "b" * 64}
SDK = "sha256:" + "c" * 64


def metadata(profile):
    return {"HostConfig": {"Runtime": "runsc", "NetworkMode": "none", "ReadonlyRootfs": True,
        "Privileged": False, "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges=true"],
        "Memory": profile.memory_mb * 1024**2, "MemorySwap": profile.memory_mb * 1024**2,
        "NanoCpus": int(profile.cpu * 10**9), "PidsLimit": profile.pids, "Binds": None, "LogConfig": {"Type": "none"},
        "Ulimits": [{"Name": "nproc", "Soft": profile.pids, "Hard": profile.pids},
                    {"Name": "nofile", "Soft": profile.open_files, "Hard": profile.open_files}],
        "Tmpfs": {"/workspace": f"rw,noexec,nosuid,nodev,size={profile.workspace_mb}m,mode=0700",
                  "/tmp": f"rw,noexec,nosuid,nodev,size={profile.temporary_mb}m,mode=0700"}},
        "Config": {"User": "10001:10001"}, "Mounts": []}


def receipt(engine="clangd"):
    lock = (qualify.ROOT / "lsp_runtimes/servers.lock.json").read_bytes()
    spec = json.loads(lock)["engines"][engine]
    return {"installed": {"engine": engine, "engineVersion": spec["version"],
        "catalogDigest": qualify.CATALOG_DIGEST, "archiveChecksum": spec["checksum"],
        "serverLockSha256": hashlib.sha256(lock).hexdigest()},
        "sources": {name: hashlib.sha256((qualify.ROOT / name).read_bytes()).hexdigest() for name in qualify.SOURCES}}


def test_default_cli_only_plans_and_never_contacts_runtime_or_qualifies(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(qualify, "DockerRuntime", lambda *a: pytest.fail("Default planning must be inert"))
    report = tmp_path / "unused.json"
    assert qualify.main(["--toolchain-image", SDK, "--clangd-image", IMAGES["clangd"],
                         "--pyright-image", IMAGES["pyright"], "--report", str(report)]) == 0
    value = json.loads(capsys.readouterr().out)
    assert len(value["profiles"]) == 11 and value["maximumConcurrentSessions"] == 1
    assert set(value["qualification"].values()) == {"not_run"}
    assert value["runtimeImageQualified"] is False and value["automaticActivation"] is False
    assert not report.exists()
    for changed in ("latest", "sdk:stable", "sha256:" + "0" * 63):
        with pytest.raises(ValueError):
            qualify.plan(IMAGES, changed)


@pytest.mark.parametrize("field,value", [("Runtime", "runc"), ("NetworkMode", "host"),
    ("ReadonlyRootfs", False), ("Privileged", True), ("SecurityOpt", ["no-new-privileges=false"]),
    ("MemorySwap", -1), ("PidsLimit", 0), ("Binds", ["/private:/workspace"]),
    ("Tmpfs", {"/tmp": "rw,size=1g"})])
def test_weakened_configured_isolation_never_passes(field, value):
    profile = REGISTRY["cpp17"]
    item = metadata(profile)
    assert all(qualify.configuration_evidence(item, profile)["checks"].values())
    item["HostConfig"][field] = value
    with pytest.raises(RuntimeUnavailable):
        qualify.configuration_evidence(item, profile)


def test_stale_server_lock_or_changed_image_sources_fail_closed():
    value = receipt()
    assert qualify.image_receipt_evidence(value, "clangd")["version"]
    for area, key in (("installed", "serverLockSha256"), ("installed", "archiveChecksum"),
                      ("sources", "zoj_lsp/profiles.py")):
        changed = deepcopy(value)
        changed[area][key] = "0" * 64
        with pytest.raises(RuntimeUnavailable):
            qualify.image_receipt_evidence(changed, "clangd")


@pytest.mark.parametrize("limits", [None, [], [{"Name": "nproc", "Soft": 0, "Hard": 96}],
    [{"Name": "nproc", "Soft": 96, "Hard": 97}],
    [{"Name": "nproc", "Soft": 96.0, "Hard": 96}],
    [{"Name": "nproc", "Soft": 96, "Hard": 96}] * 2])
def test_missing_or_weakened_virtual_process_limit_fails_configuration(limits):
    profile = REGISTRY["python314"]
    item = metadata(profile)
    item["HostConfig"]["Ulimits"] = limits
    with pytest.raises(RuntimeUnavailable):
        qualify.configuration_evidence(item, profile)


class Session:
    name = "zoj-lsp-fixture-owned"
    closed = False

    async def close(self):
        self.closed = True
        return True


class Runtime:
    def __init__(self):
        self.session = Session()
        self.session.closed = False
        self.commands = []

    async def start(self, profile, sid, image):
        assert profile.id == "cpp17" and image == IMAGES["clangd"]
        return self.session

    async def inspect(self, name):
        assert name == self.session.name
        return None if self.session.closed else metadata(REGISTRY["cpp17"])

    async def command(self, *args):
        self.commands.append(args)
        assert args == ("exec", "--user", "10001:10001", self.session.name, "python", "-c", qualify.IMAGE_RECEIPT)
        return json.dumps(receipt()).encode()


def test_fixture_failure_is_sanitized_and_always_cleans_exact_owned_session(monkeypatch):
    async def exercise(*args):
        raise RuntimeError("PRIVATE SOURCE OR DIAGNOSTIC MUST NOT ENTER REPORT")
    monkeypatch.setattr(qualify, "exercise", exercise)
    runtime = Runtime()
    report = asyncio.run(qualify.run_trial(runtime, "cpp17", IMAGES["clangd"]))
    assert runtime.session.closed and report["cleanupConfirmed"] is True
    assert report["passed"] is False and report["failure"] == "RuntimeError"
    assert "PRIVATE" not in json.dumps(report)


def test_unconfirmed_cleanup_never_reports_a_passing_trial(monkeypatch):
    async def exercise(*args):
        return {"initialize": True}
    async def unconfirmed_close():
        return False
    monkeypatch.setattr(qualify, "exercise", exercise)
    runtime = Runtime()
    runtime.session.close = unconfirmed_close
    report = asyncio.run(qualify.run_trial(runtime, "cpp17", IMAGES["clangd"]))
    assert report["passed"] is False and report["cleanupConfirmed"] is False


def test_report_is_private_exclusive_and_never_overwrites_an_existing_receipt(tmp_path):
    report = tmp_path / "private" / "report.json"
    qualify.write_report(report, qualify.plan(IMAGES, SDK))
    assert stat.S_IMODE(report.stat().st_mode) == 0o600
    assert stat.S_IMODE(report.parent.stat().st_mode) == 0o700
    with pytest.raises(FileExistsError):
        qualify.write_report(report, {"replacement": True})
    link = tmp_path / "receipt-link"
    link.symlink_to(report)
    with pytest.raises(FileExistsError):
        qualify.write_report(link, {"replacement": True})


def test_missing_runsc_aborts_before_any_analysis_container(monkeypatch):
    class MissingRuntime:
        def __init__(self, *args):
            pass
        async def command(self, *args):
            assert args == ("info", "--format", "{{json .Runtimes}}")
            return b'{"runc": {}}'
        async def start(self, *args):
            pytest.fail("An unqualified runtime must never start a container")
    monkeypatch.setattr(qualify, "DockerRuntime", MissingRuntime)
    with pytest.raises(RuntimeUnavailable):
        asyncio.run(qualify.execute(IMAGES, SDK))

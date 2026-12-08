import io
import json
from pathlib import Path
import tarfile
import zipfile
from types import SimpleNamespace

import pytest

from lsp_runtimes import build, install


def test_tar_traversal_and_links_are_rejected_before_writing(tmp_path):
    for name, kind in [("package/../../escaped.py", tarfile.REGTYPE),
                       ("package/link", tarfile.SYMTYPE),
                       ("package/pipe", tarfile.FIFOTYPE)]:
        source = io.BytesIO()
        with tarfile.open(fileobj=source, mode="w") as archive:
            good = tarfile.TarInfo("package/good.py")
            good.size = 2
            archive.addfile(good, io.BytesIO(b"ok"))
            bad = tarfile.TarInfo(name)
            bad.type = kind
            bad.linkname = "/etc/passwd"
            archive.addfile(bad)
        source.seek(0)
        with pytest.raises(ValueError):
            install.extract(source, {"archive": "tar", "prefix": "package/"}, tmp_path)
        assert list(tmp_path.iterdir()) == []


def test_zip_expansion_and_unsafe_path_are_rejected(tmp_path, monkeypatch):
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("clangd/bin/clangd", b"x" * 32)
    source.seek(0)
    monkeypatch.setattr(install, "MAX_EXPANDED", 31)
    with pytest.raises(ValueError, match="budget"):
        install.extract(source, {"archive": "zip", "prefix": "clangd/"}, tmp_path)
    assert list(tmp_path.iterdir()) == []
    for name in ["/etc/passwd", "clangd/../outside", "clangd/dir\\escape", "other/file"]:
        with pytest.raises(ValueError):
            install.destination(name, "clangd/", tmp_path)


def test_download_checksum_mismatch_does_not_extract(tmp_path, monkeypatch):
    from zoj_judge_formats.catalog import CATALOG_DIGEST

    lock = {"schemaVersion": 1, "catalogDigest": CATALOG_DIGEST,
            "engines": {"pyright": {"algorithm": "sha256", "checksum": "0" * 64,
                                    "url": "https://registry.npmjs.org/pyright.tgz",
                                    "destination": "pyright", "prefix": "package/", "archive": "tar"}}}
    lock_path = tmp_path / "lock.json"
    lock_path.write_text(json.dumps(lock))
    monkeypatch.setattr(install.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"tampered"))
    with pytest.raises(ValueError, match="checksum"):
        install.install("pyright", tmp_path / "installed", lock_path)
    assert list((tmp_path / "installed/pyright").iterdir()) == []


def test_node_registry_integrity_is_preserved_in_server_lock():
    import base64

    lock = json.loads((Path(__file__).parents[1] / "lsp_runtimes/servers.lock.json").read_text())
    npm_sri = "FPZZb51jepDX4eP7TEYDeNFtmE3WgwkkEcJpvH3/QmUSsj0EAy3LXu+xB4T/FWDejtsXlCfFr/rbWFjwuwuXww=="
    assert lock["engines"]["pyright"]["checksum"] == base64.b64decode(npm_sri).hex()


def test_mutable_sdk_and_wrong_catalogue_never_start_a_build(monkeypatch):
    calls = []
    monkeypatch.setattr(build.subprocess, "run", lambda *a, **kw: calls.append(a))
    with pytest.raises(ValueError):
        build.build("clangd", "judge:latest", "lsp:clangd")
    assert calls == []

    class Response:
        stdout = json.dumps([{"Config": {"Labels": {"org.zoj.judge.catalog.digest": "wrong"}}}]).encode()

    monkeypatch.setattr(build.subprocess, "run", lambda *a, **kw: (calls.append(a), Response())[1])
    with pytest.raises(ValueError, match="catalogue"):
        build.build("clangd", "sha256:" + "a" * 64, "lsp:clangd")
    assert len(calls) == 1 and calls[0][0][1:3] == ["image", "inspect"]


class BuildDaemon:
    image_id = "sha256:" + "a" * 64
    alias = "zoj-lsp-sdk:sha256-" + "a" * 64

    def __init__(self, alias_id=None, move_during_build=False):
        self.alias_id = alias_id
        self.move_during_build = move_during_build
        self.calls = []

    def run(self, args, **kwargs):
        from zoj_judge_formats.catalog import CATALOG_DIGEST

        self.calls.append(args)
        if args[1:3] == ["image", "inspect"]:
            identity = self.alias_id if args[3] == self.alias else self.image_id
            value = [{"Id": identity, "Config": {"Labels": {
                "org.zoj.judge.catalog.digest": CATALOG_DIGEST}}}]
            return SimpleNamespace(stdout=json.dumps(value).encode())
        if args[1:3] == ["image", "ls"]:
            return SimpleNamespace(stdout=((self.alias_id or "") + "\n").encode())
        if args[1:3] == ["image", "tag"]:
            self.alias_id = args[3]
        elif args[1] == "build" and self.move_during_build:
            self.alias_id = "sha256:" + "b" * 64
        return SimpleNamespace(stdout=b"")


@pytest.mark.parametrize("already_bound", [False, True])
def test_buildkit_uses_owned_alias_and_preserves_immutable_sdk_label(monkeypatch, already_bound):
    daemon = BuildDaemon(alias_id=BuildDaemon.image_id if already_bound else None)
    monkeypatch.setattr(build.subprocess, "run", daemon.run)
    build.build("clangd", daemon.image_id, "lsp:clangd")
    actual = next(args for args in daemon.calls if args[1] == "build")
    assert "TOOLCHAIN_BASE=" + daemon.alias in actual
    assert "TOOLCHAIN_IMAGE=" + daemon.image_id in actual
    assert "--pull=false" in actual
    assert sum(args[1:3] == ["image", "tag"] for args in daemon.calls) == (0 if already_bound else 1)
    assert daemon.calls[-1] == ["docker", "image", "inspect", daemon.alias]
    dockerfile = (Path(__file__).parents[1] / "lsp_runtimes/Dockerfile").read_text()
    assert "FROM ${TOOLCHAIN_BASE}" in dockerfile
    assert 'kr.zoj.lsp.toolchain-image="${TOOLCHAIN_IMAGE}"' in dockerfile


def test_conflicting_sdk_alias_is_never_overwritten_or_built(monkeypatch):
    daemon = BuildDaemon(alias_id="sha256:" + "b" * 64)
    monkeypatch.setattr(build.subprocess, "run", daemon.run)
    with pytest.raises(ValueError, match="different image"):
        build.build("clangd", daemon.image_id, "lsp:clangd")
    assert not any(args[1] == "build" or args[1:3] == ["image", "tag"] for args in daemon.calls)


def test_alias_identity_change_after_build_fails_closed(monkeypatch):
    daemon = BuildDaemon(move_during_build=True)
    monkeypatch.setattr(build.subprocess, "run", daemon.run)
    with pytest.raises(ValueError, match="no longer matches"):
        build.build("pyright", daemon.image_id, "lsp:pyright")


def test_inspected_sdk_identity_mismatch_never_creates_alias(monkeypatch):
    daemon = BuildDaemon()
    monkeypatch.setattr(build.subprocess, "run", daemon.run)
    with pytest.raises(ValueError, match="immutable identity"):
        build.build("clangd", "sha256:" + "c" * 64, "lsp:clangd")
    assert len(daemon.calls) == 1

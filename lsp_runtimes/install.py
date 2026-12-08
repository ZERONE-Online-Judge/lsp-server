"""Build-time installer. Only checksum-pinned, non-link regular files are used.

Run while building a dedicated LSP image, never in an application API or judge.
No profile is marked qualified by downloading a server successfully.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import os
import tarfile
import tempfile
import urllib.request
import zipfile

MAX_ARCHIVE = 160 * 1024**2
MAX_EXPANDED = 900 * 1024**2
MAX_FILES = 30000


def destination(name, prefix, root):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or "\0" in name:
        raise ValueError("Unsafe language server archive path")
    if name == prefix.rstrip("/"):
        return root
    if prefix == "./" and not name.startswith("./"):
        name = "./" + name
    if not name.startswith(prefix):
        raise ValueError("Unexpected language server archive prefix")
    relative = PurePosixPath(name[len(prefix):])
    if str(relative) == ".":
        return root
    target = root.joinpath(*relative.parts)
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("Language server archive escaped its destination")
    return target


def extract(archive, specification, root):
    """Reject links/devices and budget expansion before writing any file."""
    root = Path(root)
    prefix = specification["prefix"]
    if specification["archive"] == "zip":
        with zipfile.ZipFile(archive) as package:
            members = package.infolist()
            if len(members) > MAX_FILES or sum(x.file_size for x in members) > specification.get("maxExpandedMiB", MAX_EXPANDED / 1024**2) * 1024**2:
                raise ValueError("Language server archive exceeds its extraction budget")
            targets = []
            for item in members:
                mode = item.external_attr >> 16
                if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) and not (stat.S_ISDIR(mode) or stat.S_ISREG(mode))):
                    raise ValueError("Language server archive contains a non-regular entry")
                targets.append((item, destination(item.filename, prefix, root)))
            for item, target in targets:
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.open(item) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(0o444)
    elif specification["archive"] == "tar":
        with tarfile.open(fileobj=archive, mode="r:*") as package:
            members = package.getmembers()
            if len(members) > MAX_FILES or sum(x.size for x in members) > specification.get("maxExpandedMiB", MAX_EXPANDED / 1024**2) * 1024**2:
                raise ValueError("Language server archive exceeds its extraction budget")
            targets = []
            for item in members:
                # Kotlin bundles a JBR; use the catalogue JDK 25 instead. Skip
                # that exact component before validating its internal symlinks.
                if any(item.name.startswith(prefix + part) for part in specification.get("excludePrefixes", [])):
                    continue
                if not (item.isdir() or item.isfile()):
                    raise ValueError("Language server archive contains a non-regular entry")
                targets.append((item, destination(item.name, prefix, root)))
            for item, target in targets:
                if item.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.extractfile(item) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(0o444)
    else:
        raise ValueError("Unknown language server archive format")


def install_archive(spec, target):
    if spec["algorithm"] not in {"sha256", "sha512"} or not spec["url"].startswith("https://"):
        raise ValueError("Invalid language server download lock")
    root = target / spec["destination"]
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.new(spec["algorithm"])
    with tempfile.TemporaryFile() as archive:
        request = urllib.request.Request(spec["url"], headers={"User-Agent": "ZOJ-LSP-build"})
        cache = Path(os.environ.get("ZOJ_LSP_ARCHIVE_CACHE", "/nonexistent")) / (spec["algorithm"] + "-" + spec["checksum"])
        with (cache.open("rb") if cache.is_file() else urllib.request.urlopen(request, timeout=90)) as response:
            total = 0
            while block := response.read(1024 * 1024):
                total += len(block)
                if total > spec.get("maxArchiveMiB", MAX_ARCHIVE / 1024**2) * 1024**2:
                    raise ValueError("Language server download exceeds its byte budget")
                digest.update(block)
                archive.write(block)
        if digest.hexdigest() != spec["checksum"]:
            raise ValueError("Language server archive checksum mismatch")
        archive.seek(0)
        extract(archive, spec, root)
    for name in [*spec.get("executables", []), *([spec["executable"]] if spec.get("executable") else [])]:
        (root / name).chmod(0o555)
    # Managed SDK components include native hosts with names not known ahead of
    # time. Retain their original executable bit only within locked components.
    for prefix in spec.get("executablePrefixes", []):
        for path in (root / prefix).rglob("*"):
            if path.is_file() and path.read_bytes()[:4] == b"\x7fELF":
                path.chmod(0o555)
    return {"url": spec["url"], "checksum": spec["checksum"], "version": spec["version"]}


def install(engine, target, lock_path):
    from zoj_judge_formats.catalog import CATALOG_DIGEST

    lock_path = Path(lock_path)
    lock_bytes = lock_path.read_bytes()
    lock = json.loads(lock_bytes)
    if lock.get("schemaVersion") != 1 or lock.get("catalogDigest") != CATALOG_DIGEST:
        raise ValueError("Language server lock does not match the submission catalogue")
    spec = lock["engines"][engine]
    target = Path(target).resolve()
    receipts = []
    for part in [spec, *spec.get("components", [])]:
        receipts.append(install_archive(part, target))
    root = target / spec["destination"]
    if engine == "gopls":
        environment = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "GOTOOLCHAIN": "local",
                       "GOSUMDB": "sum.golang.org", "GOPROXY": "https://proxy.golang.org",
                       "GOBIN": str(target / "bin"), "GOMODCACHE": "/tmp/zoj-go-modules",
                       "GOCACHE": "/tmp/zoj-go-build", "CGO_ENABLED": "0"}
        (target / "bin").mkdir(exist_ok=True)
        subprocess.run(["/opt/zoj/toolchains/go-1.25.1/bin/go", "build", "-mod=readonly",
                        "-trimpath", "-o", str(target / "bin/gopls"), "."], cwd=root,
                       env=environment, check=True, timeout=1200)
        (target / "bin/gopls").chmod(0o555)
        for cache in ("/tmp/zoj-go-modules", "/tmp/zoj-go-build"):
            shutil.rmtree(cache)
    if engine == "pyright":
        package = json.loads((root / "package.json").read_text())
        if package.get("name") != "pyright" or package.get("version") != spec["version"]:
            raise ValueError("Installed Pyright metadata does not match its lock")
    for directory in sorted(root.rglob("*"), reverse=True):
        if directory.is_dir():
            directory.chmod(0o555)
    receipt = {"engine": engine, "engineVersion": spec["version"],
               "serverLockSha256": hashlib.sha256(lock_bytes).hexdigest(),
               "archiveChecksum": spec["checksum"], "components": receipts, "catalogDigest": CATALOG_DIGEST,
               "qualification": "required-before-enabling"}
    (target / "installed.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
    (target / "installed.json").chmod(0o444)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=tuple(json.loads(Path(__file__).with_name("servers.lock.json").read_text())["engines"]))
    parser.add_argument("--target", default="/opt/zoj-lsp")
    parser.add_argument("--lock", default=str(Path(__file__).with_name("servers.lock.json")))
    args = parser.parse_args()
    install(args.engine, args.target, args.lock)

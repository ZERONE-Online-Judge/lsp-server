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
            if len(members) > MAX_FILES or sum(x.file_size for x in members) > MAX_EXPANDED:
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
            if len(members) > MAX_FILES or sum(x.size for x in members) > MAX_EXPANDED:
                raise ValueError("Language server archive exceeds its extraction budget")
            targets = []
            for item in members:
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


def install(engine, target, lock_path):
    from zoj_judge_formats.catalog import CATALOG_DIGEST

    lock_path = Path(lock_path)
    lock_bytes = lock_path.read_bytes()
    lock = json.loads(lock_bytes)
    if lock.get("schemaVersion") != 1 or lock.get("catalogDigest") != CATALOG_DIGEST:
        raise ValueError("Language server lock does not match the submission catalogue")
    spec = lock["engines"][engine]
    if spec["algorithm"] not in {"sha256", "sha512"} or not spec["url"].startswith("https://"):
        raise ValueError("Invalid language server download lock")
    target = Path(target).resolve()
    root = target / spec["destination"]
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.new(spec["algorithm"])
    with tempfile.TemporaryFile() as archive:
        request = urllib.request.Request(spec["url"], headers={"User-Agent": "ZOJ-LSP-build"})
        with urllib.request.urlopen(request, timeout=60) as response:
            total = 0
            while block := response.read(1024 * 1024):
                total += len(block)
                if total > MAX_ARCHIVE:
                    raise ValueError("Language server download exceeds its byte budget")
                digest.update(block)
                archive.write(block)
        if digest.hexdigest() != spec["checksum"]:
            raise ValueError("Language server archive checksum mismatch")
        archive.seek(0)
        extract(archive, spec, root)
    if spec.get("executable"):
        (root / spec["executable"]).chmod(0o555)
    if engine == "pyright":
        package = json.loads((root / "package.json").read_text())
        if package.get("name") != "pyright" or package.get("version") != spec["version"]:
            raise ValueError("Installed Pyright metadata does not match its lock")
    for directory in sorted(root.rglob("*"), reverse=True):
        if directory.is_dir():
            directory.chmod(0o555)
    receipt = {"engine": engine, "engineVersion": spec["version"],
               "serverLockSha256": hashlib.sha256(lock_bytes).hexdigest(),
               "archiveChecksum": digest.hexdigest(), "catalogDigest": CATALOG_DIGEST,
               "qualification": "required-before-enabling"}
    (target / "installed.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
    (target / "installed.json").chmod(0o444)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("clangd", "pyright"))
    parser.add_argument("--target", default="/opt/zoj-lsp")
    parser.add_argument("--lock", default=str(Path(__file__).with_name("servers.lock.json")))
    args = parser.parse_args()
    install(args.engine, args.target, args.lock)

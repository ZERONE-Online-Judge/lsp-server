"""Build the same dependency-free wheel for all ticket issuers, deterministically."""
from pathlib import Path
import argparse
import ast
import base64
import csv
import hashlib
import io
import re
import zipfile

ROOT = Path(__file__).resolve().parents[2]
VERSION = next(node.value.value for node in ast.parse((ROOT / "zoj_lsp_auth/__init__.py").read_text()).body
               if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets))
if not isinstance(VERSION, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", VERSION):
    raise ValueError("A canonical package version is required")
NAME = "zoj_lsp_auth-" + VERSION


def build(directory):
    directory.mkdir(parents=True, exist_ok=True)
    info = NAME + ".dist-info/"
    files = {"zoj_lsp_auth/__init__.py": (ROOT / "zoj_lsp_auth/__init__.py").read_bytes(),
             info + "METADATA": ("Metadata-Version: 2.1\nName: zoj-lsp-auth\nVersion: " + VERSION
                 + "\nSummary: ZOJ bounded language-service ticket contract\nRequires-Python: >=3.11\n\n").encode(),
             info + "WHEEL": b"Wheel-Version: 1.0\nGenerator: zoj-lsp-auth\nRoot-Is-Purelib: true\nTag: py3-none-any\n\n"}
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    for name, data in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        writer.writerow((name, "sha256=" + digest, len(data)))
    writer.writerow((info + "RECORD", "", ""))
    files[info + "RECORD"] = buffer.getvalue().encode()
    target = directory / (NAME + "-py3-none-any.whl")
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
    (directory / "zoj_lsp_auth.sha256").write_text(hashlib.sha256(target.read_bytes()).hexdigest() + "  " + target.name + "\n")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(build(args.out))

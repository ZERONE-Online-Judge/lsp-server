"""Build LSP images from an operator-pinned catalogue toolchain image.

Building is not qualification and never enables a gateway language profile.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
PINNED = re.compile(r"(?:sha256:[0-9a-f]{64}|[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64})\Z")
TAG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]{0,200}\Z")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


def inspect_image(reference):
    result = subprocess.run(["docker", "image", "inspect", reference], check=True,
                            capture_output=True, timeout=30)
    items = json.loads(result.stdout)
    if len(items) != 1:
        raise ValueError("An exact SDK image is required")
    return items[0]


def check_alias(alias, image_id):
    if inspect_image(alias).get("Id") != image_id:
        raise ValueError("SDK local alias no longer matches its immutable image")


def sdk_alias(image_id):
    """Bind a BuildKit-compatible name on the dedicated, serialized daemon."""
    alias = "zoj-lsp-sdk:sha256-" + image_id.removeprefix("sha256:")
    existing = subprocess.run(["docker", "image", "ls", "--no-trunc", "--quiet",
                               "--filter", "reference=" + alias], check=True,
                              capture_output=True, timeout=30)
    ids = set(existing.stdout.decode().split())
    if ids and ids != {image_id}:
        raise ValueError("SDK local alias belongs to a different image")
    if not ids:
        subprocess.run(["docker", "image", "tag", image_id, alias], check=True,
                       capture_output=True, timeout=30)
    check_alias(alias, image_id)
    return alias


def build(engine, base_image, tag):
    from zoj_judge_formats.catalog import CATALOG_DIGEST

    if engine not in {"clangd", "pyright", "jdtls", "kotlin", "typescript", "roslyn", "gopls", "rust-analyzer"} or not PINNED.fullmatch(base_image) or not TAG.fullmatch(tag):
        raise ValueError("An implemented engine, immutable SDK image and explicit tag are required")
    image = inspect_image(base_image)
    if image["Config"].get("Labels", {}).get("org.zoj.judge.catalog.digest") != CATALOG_DIGEST:
        raise ValueError("SDK image does not match the active submission catalogue")
    image_id = image.get("Id", "")
    if not IMAGE_ID.fullmatch(image_id) or (base_image.startswith("sha256:") and image_id != base_image):
        raise ValueError("SDK image does not match its immutable identity")
    if "@" in base_image and not any(ref.rsplit("@", 1)[-1] == base_image.rsplit("@", 1)[-1]
                                     for ref in image.get("RepoDigests", [])):
        raise ValueError("SDK distribution digest is not present on its image")
    alias = sdk_alias(image_id)
    try:
        subprocess.run(["docker", "build", "--pull=false", "--build-arg", "TOOLCHAIN_BASE=" + alias,
                        "--build-arg", "TOOLCHAIN_IMAGE=" + base_image,
                        "--build-arg", "ENGINE=" + engine, "-f", str(ROOT / "lsp_runtimes/Dockerfile"),
                        "-t", tag, str(ROOT)], check=True)
    finally:
        check_alias(alias, image_id)
    print("Built language server image; isolated profile qualification is still required.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("clangd", "pyright", "jdtls", "kotlin", "typescript", "roslyn", "gopls", "rust-analyzer"))
    parser.add_argument("--toolchain-image", required=True)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    build(args.engine, args.toolchain_image, args.tag)

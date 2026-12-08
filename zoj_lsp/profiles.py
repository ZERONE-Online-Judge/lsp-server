"""Trusted analysis configuration derived from the submission catalogue.

Registry membership is not qualification: only an explicit, pinned deployment
manifest can enable a profile. This module also runs in secret-free LS images.
"""
from dataclasses import dataclass, asdict
import hashlib
import json
from pathlib import Path
import re

from zoj_judge_formats.catalog import CATALOG_DIGEST, PROFILES


ENGINES = ("clangd", "pyright", "jdtls", "kotlin", "typescript", "roslyn", "gopls", "rust-analyzer")
FAMILIES = {
    "c": "clangd", "cpp": "clangd", "python": "pyright", "java": "jdtls",
    "kotlin": "kotlin", "javascript": "typescript", "typescript": "typescript",
    "csharp": "roslyn", "go": "gopls", "rust": "rust-analyzer",
}
IMPLEMENTED_ENGINES = set(ENGINES)
IMAGE = re.compile(r"(?:sha256:[0-9a-f]{64}|[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64})\Z")
SESSION = re.compile(r"[0-9a-f]{32}\Z")


@dataclass(frozen=True)
class Profile:
    id: str
    engine: str
    source_name: str
    language_id: str
    memory_mb: int
    cpu: float = 0.5
    pids: int = 96
    workspace_mb: int = 16
    temporary_mb: int = 64
    open_files: int = 128

    def uri(self, session_id):
        if not SESSION.fullmatch(session_id):
            raise ValueError("Invalid session identity")
        return f"file:///workspace/{session_id}/{self.source_name}"


def make_profile(key, item):
    language = item["monacoLanguage"]
    if FAMILIES[language] in {"clangd", "pyright"}:
        return Profile(key, FAMILIES[language], item["sourceName"], language, 512 if language == "python" else 1024)
    heavy = language in {"java", "kotlin", "csharp"}
    return Profile(key, FAMILIES[language], item["sourceName"], language,
                   2048 if language == "kotlin" else 1536 if heavy else 512 if language == "python" else 1024,
                   cpu=2.0 if language == "kotlin" else 1.0, pids=192 if heavy else 128,
                   workspace_mb=128 if heavy else 32, temporary_mb=512 if language in {"kotlin", "csharp", "go"} else 192 if heavy else 128,
                   open_files=1024 if heavy else 256)


REGISTRY = {key: make_profile(key, item) for key, item in PROFILES.items()}


def configuration(profile_id):
    """Stable configuration identity; never accepts caller-provided arguments."""
    profile = REGISTRY[profile_id]
    item = PROFILES[profile_id]
    if profile.engine == "clangd":
        return {
            "engine": "clangd", "sourceName": profile.source_name,
            "compile": item["compile"], "compiler": item["compile"][0],
            "arguments": ["/opt/zoj-lsp/bin/clangd", "--enable-config=false", "--background-index=false",
                          "--clang-tidy=false", "--header-insertion=never", "--pch-storage=memory",
                          "--function-arg-placeholders=false",
                          "--limit-results=100", "-j=1", "--log=error",
                          "--query-driver=" + item["compile"][0]],
        }
    if profile.engine == "pyright":
        minor = {"python311": "3.11", "python313": "3.13", "python314": "3.14", "pypy3": "3.10"}[profile_id]
        return {
            "engine": "pyright", "sourceName": profile.source_name,
            "arguments": [PROFILES["javascript"]["run"][0], "--max-old-space-size=384",
                          "/opt/zoj-lsp/pyright/dist/pyright-langserver.js", "--stdio"],
            "pythonPath": item["run"][0], "pythonVersion": minor,
            "analysis": {"autoSearchPaths": False, "autoImportCompletions": True,
                         "diagnosticMode": "openFilesOnly", "typeCheckingMode": "basic",
                         "extraPaths": [], "useLibraryCodeForTypes": True},
        }
    from .languages_extra import configuration as extra_configuration
    return extra_configuration(profile)


def configuration_digest(profile_id):
    content = {"catalogDigest": CATALOG_DIGEST, "profileId": profile_id,
               "configuration": configuration(profile_id), "limits": asdict(REGISTRY[profile_id])}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_manifest(path):
    """A disabled, missing or stale profile is never advertised as available."""
    data = json.loads(Path(path).read_text())
    if data.get("schemaVersion") != 1 or data.get("catalogDigest") != CATALOG_DIGEST:
        raise ValueError("LSP manifest catalogue mismatch")
    entries = data.get("profiles")
    if not isinstance(entries, dict) or set(entries) - set(REGISTRY):
        raise ValueError("Unknown language profile")
    result = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise ValueError("Invalid language profile manifest")
        if entry.get("qualified") is not True:
            continue
        if (REGISTRY[name].engine not in IMPLEMENTED_ENGINES
                or entry.get("engine") != REGISTRY[name].engine
                or not isinstance(entry.get("image"), str) or not IMAGE.fullmatch(entry["image"])
                or entry.get("configurationDigest") != configuration_digest(name)
                or not isinstance(entry.get("qualificationReportSha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["qualificationReportSha256"])):
            raise ValueError("Unqualified or stale language image")
        result[name] = dict(entry)
    return result


def server_settings(profile_id):
    config = configuration(profile_id)
    if REGISTRY[profile_id].engine == "pyright":
        return {"python": {"pythonPath": config["pythonPath"], "analysis": config["analysis"]},
                "python.analysis": config["analysis"]}
    from .languages_extra import settings
    return settings(REGISTRY[profile_id])


def prepare_workspace(profile_id, session_id, *, base=Path("/workspace")):
    """Generate a fixed single-file project inside a per-container tmpfs."""
    profile = REGISTRY[profile_id]
    if profile.engine not in IMPLEMENTED_ENGINES or not SESSION.fullmatch(session_id):
        raise ValueError("Language server is not implemented")
    root = Path(base) / session_id
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    source = root / profile.source_name
    source.write_text("")
    config = configuration(profile_id)
    if profile.engine == "clangd":
        args = [part.replace("{source}", str(source)).replace("{output}", str(root / "Main"))
                .replace("{workdir}", str(root)) for part in config["compile"]]
        (root / "compile_commands.json").write_text(json.dumps([
            {"directory": str(root), "file": str(source), "arguments": args}
        ]))
    elif profile.engine == "pyright":
        (root / "pyrightconfig.json").write_text(json.dumps({
            "include": [profile.source_name], "pythonVersion": config["pythonVersion"],
            "pythonPlatform": "Linux", "typeCheckingMode": "basic", "extraPaths": [],
            "executionEnvironments": [{"root": ".", "pythonVersion": config["pythonVersion"], "extraPaths": []}],
        }))
    else:
        from .languages_extra import prepare
        prepare(profile, root)
    return root, tuple(config["arguments"]) + ((str(root),) if profile.engine not in {"clangd", "pyright"} else ())


def initialization_options(profile_id):
    settings = server_settings(profile_id)
    engine = REGISTRY[profile_id].engine
    if engine == "jdtls":
        return {"settings": settings}
    if engine == "rust-analyzer":
        return settings["rust-analyzer"]
    if engine == "gopls":
        return settings["gopls"]
    return settings

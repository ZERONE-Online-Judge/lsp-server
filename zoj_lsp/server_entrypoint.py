"""Trusted container entry point. It has no application credentials or network."""
import os
from pathlib import Path
import resource

from uuid import UUID, uuid5

from .profiles import REGISTRY, configuration, prepare_workspace


MULTI_ROOT = {"clangd", "pyright"}


def workspace_ids(profile_id, session_id, peers):
    # Only per-directory configurations may be switched after initialize.
    engine = REGISTRY[profile_id].engine
    if not peers:
        return {profile_id: session_id}
    if (engine not in MULTI_ROOT or profile_id not in peers
            or any(REGISTRY[key].engine != engine for key in peers)):
        raise ValueError("Incompatible analysis workspaces")
    return {key: session_id if key == profile_id else uuid5(UUID(session_id), key).hex
            for key in peers}


def prepare_roots(profile_id, session_id, peers, *, base=Path("/workspace")):
    roots = workspace_ids(profile_id, session_id, peers)
    root, command = prepare_workspace(profile_id, session_id, base=base)
    for key, sid in roots.items():
        if key != profile_id:
            prepare_workspace(key, sid, base=base)
    if peers and REGISTRY[profile_id].engine == "clangd":
        drivers = sorted({configuration(key)["compiler"] for key in roots})
        command = tuple("--query-driver=" + ",".join(drivers) if arg.startswith("--query-driver=")
                        else arg for arg in command)
    return root, command


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    peers = os.environ.get("ZOJ_LSP_POOL_PROFILES", "")
    root, command = prepare_roots(os.environ["ZOJ_LSP_PROFILE_ID"], os.environ["ZOJ_LSP_SESSION_ID"],
                                  peers.split(",") if peers else ())
    for path in (Path("/tmp/home"), Path("/tmp/cache")):
        path.mkdir(mode=0o700, exist_ok=True)
    environment = {
        "PATH": "/opt/zoj-lsp/bin:/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp/home",
        "PYTHONPATH": "/opt/zoj-lsp/python", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_CACHE_HOME": "/tmp/cache", "TMPDIR": "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off", "GOWORK": "off",
    }
    os.chdir(root)
    os.execvpe(command[0], command, environment)


if __name__ == "__main__":
    main()

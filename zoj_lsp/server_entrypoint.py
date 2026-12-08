"""Trusted container entry point. It has no application credentials or network."""
import os
from pathlib import Path
import resource

from .profiles import prepare_workspace


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    root, command = prepare_workspace(os.environ["ZOJ_LSP_PROFILE_ID"], os.environ["ZOJ_LSP_SESSION_ID"])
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

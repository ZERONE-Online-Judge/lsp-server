#!/usr/bin/env python3
"""Generate a disabled catalogue template; never qualify or enable an image."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from zoj_judge_formats.catalog import CATALOG_DIGEST
from zoj_lsp.profiles import REGISTRY, configuration_digest


def disabled_manifest():
    return {"schemaVersion": 1, "catalogDigest": CATALOG_DIGEST, "profiles": {
        key: {"engine": profile.engine, "qualified": False, "image": None,
              "configurationDigest": configuration_digest(key), "qualificationReportSha256": None}
        for key, profile in REGISTRY.items()
    }}


if __name__ == "__main__":
    print(json.dumps(disabled_manifest(), indent=2, sort_keys=True))

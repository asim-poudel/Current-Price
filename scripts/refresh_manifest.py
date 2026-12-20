"""Re-hash the production bundle after a JSON or RAG asset changes.

The backend refuses to run if any file in backend/assets differs from the
SHA-256 recorded in production_manifest.json. ``export_model.py`` writes the
manifest when the model is exported; this script only refreshes the hashes,
without TensorFlow, after a configuration or documentation change.

    python scripts/refresh_manifest.py
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


ASSETS = Path(__file__).resolve().parents[1] / "backend" / "assets"
MANIFEST = ASSETS / "production_manifest.json"


def main() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for name in manifest["artifacts_sha256"]:
        path = ASSETS / name
        # Hash the bytes exactly as they will be committed. Text assets are
        # stored with LF line endings; keep them that way when editing.
        manifest["artifacts_sha256"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"Refreshed {len(manifest['artifacts_sha256'])} hashes in {MANIFEST.name}")


if __name__ == "__main__":
    main()

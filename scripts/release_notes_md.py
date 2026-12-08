#!/usr/bin/env python3
"""Print the release notes for one version as Markdown (used by the release workflow).

    python3 scripts/release_notes_md.py 0.5.1  > notes.md

Reads app/release_notes.py (stdlib only), so it runs without installing the app.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.release_notes import RELEASES  # noqa: E402

REPO = "https://github.com/gkhairallah/coldbook/blob/main"


def main(version: str) -> int:
    rel = next((r for r in RELEASES if r["version"] == version), None)
    if rel is None:
        print(f"No entry for {version} in app/release_notes.py", file=sys.stderr)
        return 1
    out = [f"## {rel['title']}", ""]
    out += [f"- **{t}.** {x}" for t, x in rel["highlights"]]
    if rel.get("fixes"):
        out += ["", "### Fixes", ""] + [f"- {f}" for f in rel["fixes"]]
    out += [
        "",
        "### Install or update",
        "",
        f"Download **Coldbook_{version}.build{rel['build']}.zip** below, unzip it, and double-click "
        "**Install Coldbook.command** (Mac) or **Install Coldbook.cmd** (Windows 10/11). "
        "Running it again over an existing install updates it; your data folder is never touched. "
        f"Step by step: [GETTING_STARTED.md]({REPO}/GETTING_STARTED.md).",
        "",
        f"Free software, used at your own risk. Not financial, tax or legal advice. "
        f"Read the [disclaimer]({REPO}/DISCLAIMER.md).",
    ]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1].lstrip("v")))

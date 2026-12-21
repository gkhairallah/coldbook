"""While an update is replacing the app's files (services/update_helper.py), a start would load half of each version:
an icon click or launchd then ends here, quietly, and the update starts the server itself when it's done."""


def _hold_for_update() -> None:
    import json
    import sys
    import time
    from pathlib import Path

    try:
        p = Path(__file__).resolve().parent.parent / "data" / "updates" / "pending.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        if d["phase"] == "swapping" and time.time() - d["at"] < 600:
            print("Coldbook is being updated; it starts again by itself.", file=sys.stderr)
            sys.exit(0)
    except (OSError, ValueError, KeyError, TypeError):
        pass


_hold_for_update()

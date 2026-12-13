"""What's New in Help reads every release's highlights and fixes lists."""
import tomllib
from pathlib import Path

from app import release_notes


def test_every_release_has_highlights_and_fixes_lists():
    info = release_notes.about()
    assert info["releases"], "no releases"
    for r in info["releases"]:
        assert isinstance(r["highlights"], list), r["version"]
        assert isinstance(r["fixes"], list), r["version"]
        for h in r["highlights"]:
            assert len(h) == 2, r["version"]


def test_top_release_matches_the_version():
    py = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    assert release_notes.RELEASES[0]["version"] == py["project"]["version"]

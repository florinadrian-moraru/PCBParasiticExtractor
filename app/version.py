"""The application's version, and the commit an installed copy was built from.

__version__ is raised by hand for every release (a GitHub release tagged v<version>). The installer
writes version.json next to main.py with the commit it was built from, so that a copy installed from a
commit between releases can still tell whether the repository moved on."""
import json
import os

__version__ = "1.0.11"
REPO = "florinadrian-moraru/PCBParasiticExtractor"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def installed() -> dict:
    """{"version", "commit", "date"}: from version.json (installed copy) or the git checkout (development)."""
    out = {"version": __version__, "commit": "", "date": ""}
    try:
        with open(os.path.join(ROOT, "version.json"), encoding="utf-8-sig") as fh:
            out.update({k: v for k, v in json.load(fh).items() if v})
        return out
    except (OSError, ValueError):
        pass
    head = os.path.join(ROOT, ".git", "HEAD")             # a git checkout: read the commit without git itself
    try:
        ref = open(head).read().strip()
        if ref.startswith("ref:"):
            p = os.path.join(ROOT, ".git", *ref[5:].split("/"))
            out["commit"] = open(p).read().strip() if os.path.exists(p) else ""
        else:
            out["commit"] = ref
    except OSError:
        pass
    return out

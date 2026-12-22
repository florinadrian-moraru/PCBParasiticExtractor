"""Check GitHub for a newer version, and fetch the installer of a newer release.

Order: the latest release (tag v<major>.<minor>.<patch>, compared with app.version.__version__); when the
repository has no release, the latest commit of the default branch is compared with the installed one.
Only public GitHub API calls are made (no token, no data about the user is sent)."""
import json
import os
import re
import tempfile
import urllib.error
import urllib.request

from .version import REPO, installed

API = f"https://api.github.com/repos/{REPO}"
PAGE = f"https://github.com/{REPO}"
HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "PCBParasiticExtractor-update-check"}


class UpdateError(Exception):
    pass


def _get(url: str, timeout: float = 10.0):
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise UpdateError(f"GitHub answered {exc.code} ({exc.reason})") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"GitHub could not be reached: {getattr(exc, 'reason', exc)}") from exc


def _vtuple(tag: str):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", tag or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def check() -> dict:
    """{"newer": bool, "current": str, "latest": str, "url": page to open, "asset": installer URL or "",
    "asset_name", "notes": release text, "kind": "release" | "commit"}. Raises UpdateError."""
    me = installed()
    rel = _get(f"{API}/releases/latest")
    if rel:
        latest, cur = _vtuple(rel.get("tag_name", "")), _vtuple(me["version"])
        asset = next((a for a in rel.get("assets", []) if a.get("name", "").lower().endswith(".exe")), None)
        return dict(kind="release", newer=bool(latest and cur and latest > cur), current=me["version"],
                    latest=rel.get("tag_name", ""), url=rel.get("html_url", PAGE + "/releases"),
                    asset=asset["browser_download_url"] if asset else "", asset_name=asset["name"] if asset else "",
                    asset_size=asset.get("size", 0) if asset else 0, notes=rel.get("body") or "")
    repo = _get(API)
    if not repo:
        raise UpdateError(f"the repository {REPO} was not found (private or renamed?)")
    c = _get(f"{API}/commits/{repo.get('default_branch', 'main')}")
    if not c:
        raise UpdateError("the repository has no commits")
    sha = c.get("sha", "")
    msg = (c.get("commit", {}).get("message") or "").splitlines()
    date = (c.get("commit", {}).get("committer", {}) or {}).get("date", "")
    newer = bool(me["commit"]) and not sha.startswith(me["commit"]) and not me["commit"].startswith(sha)
    return dict(kind="commit", newer=newer, known=bool(me["commit"]), current=(me["commit"] or "")[:7] or me["version"],
                latest=f"{sha[:7]} ({date[:10]}): {msg[0] if msg else ''}", url=PAGE, asset="", asset_name="",
                asset_size=0, notes="")


def download(url: str, name: str, progress=None) -> str:
    """Fetch the installer to the temp folder; progress(done, total) is called while it loads."""
    out = os.path.join(tempfile.gettempdir(), os.path.basename(name) or "PCBParasiticExtractor-Setup.exe")
    req = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"]})
    try:
        with urllib.request.urlopen(req, timeout=30) as r, open(out + ".part", "wb") as fh:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                b = r.read(1 << 16)
                if not b:
                    break
                fh.write(b)
                done += len(b)
                if progress:
                    progress(done, total)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"the download failed: {getattr(exc, 'reason', exc)}") from exc
    os.replace(out + ".part", out)
    return out

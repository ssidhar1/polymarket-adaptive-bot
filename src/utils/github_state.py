
"""Optional GitHub state backup. Activates only if GH_TOKEN and GH_REPO are set.
On startup, pulls the latest state file if present. Periodically pushes updates.
"""
from __future__ import annotations
import base64, json, logging, os
from pathlib import Path

logger = logging.getLogger("astf.github_state")

def _gh_headers():
    tok = os.getenv("GH_TOKEN", "")
    return {"Authorization": f"token {tok}", "Accept": "application/vnd.github+json"} if tok else {}

def enabled() -> bool:
    return bool(os.getenv("GH_TOKEN") and os.getenv("GH_REPO"))

def pull_state(dest: Path) -> bool:
    if not enabled():
        return False
    try:
        import urllib.request
        repo = os.getenv("GH_REPO")
        path = "state/runtime_state.json"
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        req = urllib.request.Request(url, headers=_gh_headers())
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        content = base64.b64decode(data["content"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        logger.info("GITHUB STATE | pulled %s", path)
        return True
    except Exception as e:
        logger.debug("GITHUB STATE pull skipped: %s", e)
        return False

def push_state(src: Path) -> bool:
    if not enabled() or not src.exists():
        return False
    try:
        import urllib.request
        repo = os.getenv("GH_REPO")
        path = "state/runtime_state.json"
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        # Get current sha if file exists
        sha = None
        try:
            req = urllib.request.Request(url, headers=_gh_headers())
            with urllib.request.urlopen(req, timeout=8) as r:
                sha = json.loads(r.read().decode()).get("sha")
        except Exception:
            pass
        body = {
            "message": "bot state backup",
            "content": base64.b64encode(src.read_bytes()).decode(),
            "branch": "main",
        }
        if sha:
            body["sha"] = sha
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=_gh_headers(), method="PUT")
        with urllib.request.urlopen(req, timeout=15) as r:
            pass
        logger.info("GITHUB STATE | pushed")
        return True
    except Exception as e:
        logger.debug("GITHUB STATE push skipped: %s", e)
        return False

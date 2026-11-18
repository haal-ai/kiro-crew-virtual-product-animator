"""Publish a content item to the shared SharePoint folder.

Rules (from the product owner):
- Each package goes to ``<shared folder>/<YYYY-MM-DD>-<descriptive-slug>/``.
- Copy the PRESENTATION, never the deck JSON that produced it.
- A deck keeps its PPTX and also gets an HTML version. When only one of the
  two exists and the deck JSON is there, the missing one is rendered with the
  Presentation Forge toolchain (its own virtualenv, run as a subprocess).
- A video is added ONLY when the item asks for one (``make_video``): an existing
  MP4 is reused, otherwise it is rendered from the HTML deck's embedded voice.

The link used in the message is the PPTX (opens in PowerPoint for the web with
the normal company sign-in), else the video, else the folder. SharePoint does not
render .html files in the browser by default (it downloads them), so the HTML
version is in the folder for people who want the animated deck, not the link.

Dry run stages the package under ``data/staging/<folder>/`` and uploads nothing.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

from .db import STAGING_DIR
from .util import now_utc, slugify

logger = logging.getLogger("kirocrew.app.virtual-product-animator.content")

FORGE_DIR = Path.home() / ".kiro/crew/apps/presentation-forge/data/vendor/presentation-forge"
FORGE_PY = FORGE_DIR / ".venv/bin/python"
FORGE_TOOLS = FORGE_DIR / "render-presentation-slide/tools"
WILLIAM = "en-AU-WilliamMultilingualNeural"
RENDER_TIMEOUT_SECS = 900


def folder_name(item: dict, day: str | None = None) -> str:
    day = day or now_utc().strftime("%Y-%m-%d")
    return f"{day}-{slugify(item.get('title') or item.get('slug'), 70)}"


def _deck_json(local: dict) -> Path | None:
    if local.get("json"):
        p = Path(local["json"])
        return p if p.is_file() else None
    for key in ("html", "pptx"):
        if local.get(key):
            p = Path(local[key]).with_name("deck.json")
            if p.is_file():
                return p
    return None


def _run(args: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=RENDER_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, type(exc).__name__
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
    return proc.returncode == 0, tail[0][:300]


def plan_files(item: dict) -> dict:
    """What the package will hold, without building anything:
    {"files": [{"name", "source"|None, "render"|None}], "problems": [...]}."""
    local = item.get("local") or {}
    files, problems = [], []
    base = slugify(item.get("title") or item.get("slug"), 60)
    deck_json = _deck_json(local)
    is_deck = item.get("kind") == "presentation" or local.get("pptx") or local.get("html")
    if is_deck:
        for ext in ("pptx", "html"):
            src = local.get(ext)
            if src and Path(src).is_file():
                files.append({"name": f"{base}.{ext}", "source": src, "render": None})
            elif deck_json:
                files.append({"name": f"{base}.{ext}", "source": None, "render": ext})
            else:
                problems.append(f"no {ext.upper()} and no deck JSON to render it from")
    if item.get("make_video") or (item.get("kind") == "video"):
        src = local.get("video")
        if local.get("videos"):
            # A series: every video keeps its own file name, one folder for the whole set.
            for v in local["videos"]:
                if Path(v).is_file():
                    files.append({"name": Path(v).name, "source": v, "render": None})
                else:
                    problems.append(f"video missing: {Path(v).name}")
        elif src and Path(src).is_file():
            files.append({"name": f"{base}.mp4", "source": src, "render": None})
        elif deck_json or local.get("html"):
            files.append({"name": f"{base}.mp4", "source": None, "render": "mp4"})
        else:
            problems.append("a video was asked for but there is nothing to render it from")
    if not files:
        problems.append("nothing to publish")
    return {"files": files, "problems": problems, "deck_json": str(deck_json) if deck_json else None}


def _render(kind: str, deck_json: Path | None, html: Path | None, out: Path) -> tuple[bool, str]:
    if not FORGE_PY.is_file():
        return False, "Presentation Forge toolchain not installed"
    if kind == "html" and deck_json:
        return _run([str(FORGE_PY), str(FORGE_TOOLS / "render_html.py"), str(deck_json), "-o", str(out),
                     "--theme", os.environ.get("PRESENTATION_THEME", "light").strip() or "light", "--voice", WILLIAM])
    if kind == "pptx" and deck_json:
        return _run([str(FORGE_PY), str(FORGE_TOOLS / "render_pptx.py"), str(deck_json), "-o", str(out),
                     "--narrate", "--voice", WILLIAM])
    if kind == "mp4" and deck_json:
        args = [str(FORGE_PY), str(FORGE_TOOLS / "render_video.py"), str(deck_json), "-o", str(out)]
        args += ["--html", str(html), "--tts", "html"] if html else ["--tts", "edge", "--voice", WILLIAM]
        return _run(args)
    return False, f"cannot render {kind}"


def build_package(item: dict, *, day: str | None = None) -> dict:
    """Copy/render the package into data/staging/<folder>/. Blocking (subprocesses).
    Returns {"folder", "dir", "files": [{name, path, size, rendered}], "errors": [...]}."""
    plan = plan_files(item)
    folder = folder_name(item, day)
    target = STAGING_DIR / folder
    target.mkdir(parents=True, exist_ok=True)
    deck_json = Path(plan["deck_json"]) if plan["deck_json"] else None
    out, errors = [], list(plan["problems"]) if not plan["files"] else []
    # Copies first, so a rendered video can reuse the staged HTML's voice.
    for f in sorted(plan["files"], key=lambda f: f["render"] == "mp4"):
        dest = target / f["name"]
        if f["source"]:
            shutil.copy2(f["source"], dest)
            ok, why = True, ""
        else:
            html = next((target / g["name"] for g in plan["files"] if g["name"].endswith(".html")
                         and (target / g["name"]).is_file()), None)
            ok, why = _render(f["render"], deck_json, html, dest)
        if ok and dest.is_file():
            out.append({"name": f["name"], "path": str(dest), "size": dest.stat().st_size,
                        "rendered": not f["source"]})
        else:
            errors.append(f"{f['name']}: {why or 'not produced'}")
    return {"folder": folder, "dir": str(target), "files": out, "errors": errors}


def upload_package(sharepoint_url: str, package: dict) -> dict:
    """Upload a staged package. Returns package + {"uploads", "link", "folder_url"}. Blocking."""
    from . import sharepoint

    files = [{"name": f["name"], "data": Path(f["path"]).read_bytes()} for f in package["files"]]
    uploads = sharepoint.upload_files(sharepoint_url, files, subfolder=package["folder"])
    ok = {u["name"]: u.get("web_url") for u in uploads if u.get("ok")}
    link = next((ok[n] for ext in (".pptx", ".mp4", ".html") for n in ok if n.endswith(ext) and ok[n]), None)
    folder_url = sharepoint.folder_web_url(sharepoint_url, package["folder"]) if ok else None
    if sum(1 for n in ok if n.endswith(".mp4")) > 1:
        link = folder_url  # a video series: link the folder that holds all of them
    return {**package, "uploads": uploads, "link": link or folder_url, "folder_url": folder_url}

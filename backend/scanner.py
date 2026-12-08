"""Library scanner: walks the configured roots, reconciles files with the DB.

Existing films are seeded from the legacy ``movies_library.json`` (keyed by filename),
so nothing curated earlier is lost.  Unknown files are parsed with ``guessit`` and
flagged for review when the parse looks shaky.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from . import db

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".flv"}
SKIP_DIRS = {"$recycle.bin", "system volume information"}
DEFAULT_RUNTIME = 105


def normalize_label(label: str | None) -> str | None:
    if not label:
        return None
    up = label.upper()
    for key, bucket in (("MUST", "MUST WATCH"), ("WATCH", "WATCH"), ("KEEP", "KEEP"), ("DELETE", "DELETE")):
        if up.startswith(key):
            return bucket
    return None


def load_legacy(root: Path) -> dict[str, dict]:
    """filename -> legacy record, from ``movies_library.json`` next to the films."""
    path = root / "movies_library.json"
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    for m in data.get("active_movies", []):
        out[m["filename"]] = {**m, "_seen": False}
    for m in data.get("seen_movies", []):
        out.setdefault(m["filename"], {**m, "_seen": True})
    return out


def probe_runtime(path: str) -> int | None:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=8,
        )
        return round(float(res.stdout.strip()) / 60)
    except Exception:
        return None


def parse_filename(filename: str, folder: str) -> dict:
    """Best-effort title/year/quality from a release-style filename."""
    from guessit import guessit

    g = guessit(filename)
    title = g.get("title")
    year = g.get("year")
    if isinstance(title, list):
        title = " ".join(title)
    conf = 0.9 if (title and year) else 0.55 if title else 0.2
    quality = " ".join(str(x) for x in (g.get("screen_size"), g.get("source")) if x) or "Video"
    return {
        "title": str(title) if title else Path(filename).stem.replace("_", " ").replace(".", " "),
        "year": int(year) if isinstance(year, int) else None,
        "quality": quality,
        "confidence": conf,
    }


def _is_seen_dir(name: str, seen_names: set[str]) -> bool:
    return name.lower() in seen_names


def _iter_videos(root: Path, seen_names: set[str]):
    """Yield (full_path, top_folder, is_seen) for every video under root's subfolders."""
    for top in sorted(os.listdir(root)):
        tpath = root / top
        if not tpath.is_dir() or top.startswith(("_", ".")) or top.lower() in SKIP_DIRS:
            continue
        top_seen = _is_seen_dir(top, seen_names)
        for dirpath, _dirs, files in os.walk(tpath):
            for f in files:
                if Path(f).suffix.lower() in VIDEO_EXTS:
                    # a "seen" folder at ANY depth (e.g. 2010/Seen/...) marks the film as watched
                    rel = Path(dirpath).relative_to(root).parts
                    yield Path(dirpath) / f, top, top_seen or any(_is_seen_dir(x, seen_names) for x in rel)


def scan(roots: list[str] | None = None, probe: bool = True, progress=None) -> dict:
    """Reconcile the DB with what is on disk. Returns a summary dict."""
    settings = db.get_settings()
    roots = [Path(r) for r in (roots or settings["library_roots"])]
    seen_names = {n.lower() for n in settings["seen_folder_names"]}
    stats = {"new": 0, "updated": 0, "missing": 0, "review": 0, "files": 0}
    found_paths: set[str] = set()

    with db.session() as c:
        for root in roots:
            if not root.is_dir():
                continue
            legacy = load_legacy(root)
            dir_root = str(root).lower() in {r.lower() for r in settings.get("director_roots", [str(db.APP_DIR.parent)])}
            for fpath, top, is_seen in _iter_videos(root, seen_names):
                stats["files"] += 1
                path = str(fpath)
                found_paths.add(path)
                size_mb = round(fpath.stat().st_size / (1024 * 1024), 1)
                status = "seen" if is_seen else "active"

                row = c.execute("SELECT id, film_id FROM files WHERE path = ?", (path,)).fetchone()
                if row:
                    c.execute("UPDATE files SET size_mb=?, present=1, folder=? WHERE id=?",
                              (size_mb, top, row["id"]))
                    c.execute("UPDATE films SET status=? WHERE id=?", (status, row["film_id"]))
                    stats["updated"] += 1
                    continue

                # A file moved between folders keeps its film: match on filename.
                moved = c.execute("SELECT id, film_id FROM files WHERE filename = ? AND present = 0",
                                  (fpath.name,)).fetchone()
                if moved:
                    c.execute("UPDATE files SET path=?, folder=?, size_mb=?, present=1 WHERE id=?",
                              (path, top, size_mb, moved["id"]))
                    c.execute("UPDATE films SET status=? WHERE id=?", (status, moved["film_id"]))
                    stats["updated"] += 1
                    continue

                leg = legacy.get(fpath.name)
                if leg:
                    runtime = leg.get("runtime_min")
                    film = {
                        "title": leg.get("title") or fpath.stem,
                        "year": leg.get("year"),
                        "director": leg.get("original_director") or leg.get("director") or (top if dir_root else None),
                        "runtime_min": runtime,
                        "rt_critics": leg.get("rt_critics"), "rt_audience": leg.get("rt_audience"),
                        "metacritic": leg.get("metacritic"), "imdb": leg.get("imdb"),
                        "letterboxd": leg.get("letterboxd"),
                        "tspdt_rank": leg.get("tspdt_rank"), "ss_2022": leg.get("bfi_ss_2022"),
                        "legacy_label": leg.get("recommendation"),
                        "legacy_verdict": leg.get("verdict"),
                        "match_confidence": 1.0, "needs_review": 0,
                    }
                    quality = leg.get("quality") or "Video"
                else:
                    parsed = parse_filename(fpath.name, top)
                    film = {
                        "title": parsed["title"], "year": parsed["year"],
                        "director": None if (is_seen or not dir_root) else top, "runtime_min": None,
                        "match_confidence": parsed["confidence"],
                        "needs_review": int(parsed["confidence"] < 0.8),
                    }
                    quality = parsed["quality"]
                    stats["review"] += film["needs_review"]

                if film.get("runtime_min") is None and probe and not is_seen:
                    film["runtime_min"] = probe_runtime(path) or DEFAULT_RUNTIME
                film["status"] = status
                cols = ", ".join(film)
                cur = c.execute(f"INSERT INTO films ({cols}) VALUES ({', '.join('?' * len(film))})",
                                list(film.values()))
                c.execute("INSERT INTO files(film_id, path, filename, folder, size_mb, quality) "
                          "VALUES (?,?,?,?,?,?)", (cur.lastrowid, path, fpath.name, top, size_mb, quality))
                stats["new"] += 1
                if progress and stats["new"] % 25 == 0:
                    progress(stats)

        # Anything we did not see on this pass is gone (moved out / deleted).
        for r in c.execute("SELECT id, path FROM files WHERE present = 1").fetchall():
            if r["path"] not in found_paths and any(r["path"].startswith(str(x)) for x in roots):
                c.execute("UPDATE files SET present = 0 WHERE id = ?", (r["id"],))
                stats["missing"] += 1
        c.execute("""UPDATE films SET status = 'missing'
                     WHERE status != 'missing' AND id IN (
                       SELECT film_id FROM files GROUP BY film_id HAVING SUM(present) = 0)""")
    return stats

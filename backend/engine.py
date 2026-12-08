"""Service layer: assembles films, (re)scores them, runs the LLM judge, Tonight mode, file actions."""
from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

from . import db, llm, scoring

_FILM_SQL = """
SELECT f.*, fl.path, fl.filename, fl.folder, fl.size_mb, fl.quality,
       v.score, v.bucket, v.breakdown, v.decision, v.confidence, v.note, v.why_for_you,
       v.pair_with, v.source, v.facts_hash,
       r.rating AS my_rating
FROM films f
LEFT JOIN files fl ON fl.id = (SELECT id FROM files WHERE film_id = f.id ORDER BY present DESC, id LIMIT 1)
LEFT JOIN verdicts v ON v.film_id = f.id
LEFT JOIN ratings r ON r.film_id = f.id
"""


def _row(r) -> dict:
    d = dict(r)
    if d.get("breakdown"):
        d["breakdown"] = json.loads(d["breakdown"])
    return d


def group_of(f: dict) -> str:
    """Dynamic grouping: your own category, else the director, else the folder it lives in."""
    return f.get("category") or f.get("director") or f.get("folder") or "Uncategorised"


def list_films(conn, status: str = "active") -> list[dict]:
    where, args = "", []
    if status == "review":
        where = "WHERE f.needs_review = 1 AND f.status != 'missing'"
    elif status != "all":
        where, args = "WHERE f.status = ?", [status]
    films = [_row(r) for r in conn.execute(_FILM_SQL + where + " ORDER BY f.director, f.year", args)]
    counts: dict[str, int] = {}
    for r in conn.execute("SELECT fl.folder, COUNT(*) n FROM files fl JOIN films f ON f.id = fl.film_id "
                          "WHERE fl.present = 1 AND f.status = 'active' GROUP BY fl.folder"):
        counts[r["folder"]] = r["n"]
    gcounts: dict[str, int] = {}
    for r in conn.execute(_FILM_SQL + "WHERE f.status = 'active'"):
        g = group_of(dict(r))
        gcounts[g] = gcounts.get(g, 0) + 1
    for f in films:
        f["group"] = group_of(f)                    # what the UI shows/filters by
        f["affinity_key"] = f.get("category") or f.get("director")  # what taste is learned per
        f["folder_film_count"] = gcounts.get(f["group"], 0) if f["status"] == "active" else None
    return films


def get_film(conn, film_id: int) -> dict | None:
    r = conn.execute(_FILM_SQL + "WHERE f.id = ?", (film_id,)).fetchone()
    if not r:
        return None
    f = _row(r)
    f["folder_film_count"] = None
    f["group"] = group_of(f)
    f["affinity_key"] = f.get("category") or f.get("director")
    return f


def list_categories(conn) -> list[dict]:
    out: dict[str, int] = {}
    for f in list_films(conn, "all"):
        if f["status"] != "missing":
            out[f["group"]] = out.get(f["group"], 0) + 1
    return [{"name": k, "films": v} for k, v in sorted(out.items())]


def director_stats(conn) -> dict:
    out: dict[str, dict] = {}
    key = "COALESCE(NULLIF(f.category, ''), f.director)"
    for r in conn.execute(f"SELECT {key} k, SUM(r.rating) s, COUNT(*) n FROM ratings r "
                          f"JOIN films f ON f.id = r.film_id WHERE {key} IS NOT NULL GROUP BY k"):
        out[r["k"]] = {"sum": r["s"], "n": r["n"]}
    return out


def profile_summary(conn) -> dict:
    loved = [r["title"] for r in conn.execute(
        "SELECT f.title FROM ratings r JOIN films f ON f.id=r.film_id WHERE r.rating >= 4 "
        "ORDER BY r.rating DESC LIMIT 10")]
    disliked = [r["title"] for r in conn.execute(
        "SELECT f.title FROM ratings r JOIN films f ON f.id=r.film_id WHERE r.rating <= 2 LIMIT 6")]
    return {"loved": loved, "disliked": disliked}


def build_facts(f: dict, scored: dict, dstats: dict) -> dict:
    """Verified, film-specific facts only (this is what gets hashed)."""
    st = dstats.get(f.get("affinity_key") or f["director"])
    facts = {
        "title": f["title"], "year": f["year"], "director": f["director"], "category": f.get("category"), "runtime_min": f["runtime_min"],
        "rt_critics_pct": f["rt_critics"], "metacritic": f["metacritic"], "imdb": f["imdb"],
        "letterboxd": f["letterboxd"], "tspdt_rank": f["tspdt_rank"], "sight_and_sound_2022": f["ss_2022"],
        "engine_score": scored["score"], "engine_bucket": scored["bucket"],
        "score_breakdown": {b["label"]: b["value"] for b in scored["breakdown"] if b["value"] is not None},
        "folder_films_left": f.get("folder_film_count"),
        "user_ratings_of_this_director": None if not st else {"films_rated": st["n"], "avg_stars": round(st["sum"] / st["n"], 1)},
        "prior_notes_unverified": f["legacy_verdict"],
    }
    return {k: v for k, v in facts.items() if v is not None}


def rescore(conn=None) -> int:
    """Recompute Layer-A scores for all active films; keep still-valid LLM verdicts."""
    own = conn is None
    conn = conn or db.connect()
    try:
        settings = db.get_settings()
        dstats = director_stats(conn)
        films = list_films(conn, "active")
        for f in films:
            scored = scoring.score_film(f, dstats, settings)
            facts = build_facts(f, scored, dstats)
            h = scoring.facts_hash(facts)
            keep_llm = f["facts_hash"] == h and (f["source"] or "").startswith("llm")
            if keep_llm:
                conn.execute("UPDATE verdicts SET score=?, bucket=?, breakdown=? WHERE film_id=?",
                             (scored["score"], scored["bucket"], json.dumps(scored["breakdown"]), f["id"]))
                continue
            v = llm.template_verdict(f, scored)
            conn.execute(
                "INSERT INTO verdicts(film_id, score, bucket, breakdown, decision, confidence, note, why_for_you,"
                " pair_with, source, facts_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(film_id) DO UPDATE SET score=excluded.score, bucket=excluded.bucket,"
                " breakdown=excluded.breakdown, decision=excluded.decision, confidence=excluded.confidence,"
                " note=excluded.note, why_for_you=excluded.why_for_you, pair_with=excluded.pair_with,"
                " source=excluded.source, facts_hash=excluded.facts_hash, updated_at=CURRENT_TIMESTAMP",
                (f["id"], scored["score"], scored["bucket"], json.dumps(scored["breakdown"]), v["decision"],
                 v["confidence"], v["note"], v["why_for_you"], v["pair_with"], v["source"], h))
        conn.commit()
        return len(films)
    finally:
        if own:
            conn.close()


# ------------------------------------------------------------------ background jobs
JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()


def start_job(name: str, fn) -> dict:
    with _LOCK:
        if JOBS.get(name, {}).get("running"):
            return JOBS[name]
        JOBS[name] = {"name": name, "running": True, "done": 0, "total": 0, "message": "", "error": None}
    job = JOBS[name]

    def run():
        try:
            fn(job)
        except Exception as e:  # surface to the UI instead of dying silently
            job["error"] = f"{type(e).__name__}: {e}"
        finally:
            job["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return job


def scan_job(job: dict) -> None:
    from . import scanner
    job["message"] = "Scanning library…"
    stats = scanner.scan(progress=lambda s: job.update(done=s["new"], message=f"Found {s['new']} new files…"))
    n = rescore()
    job["message"] = (f"Scan complete: {stats['new']} new, {stats['missing']} missing, "
                      f"{stats['review']} need review. Scored {n} films.")


def judge_job(job: dict, force: bool = False, ids: list[int] | None = None) -> None:
    settings = db.get_settings()
    st = llm.status(settings)
    if not (st["online"] and st["model_ready"]):
        job["error"] = (f"Ollama model '{settings['ollama_model']}' is not available. "
                        f"Start Ollama and run: ollama pull {settings['ollama_model']}")
        return
    with db.session() as conn:
        rescore(conn)
        dstats = director_stats(conn)
        prof = profile_summary(conn)
        seen_titles = [r["title"] for r in conn.execute("SELECT title FROM films WHERE status='seen'")]
        films = [f for f in list_films(conn, "active")
                 if (ids is None or f["id"] in ids) and (force or not (f["source"] or "").startswith("llm"))]
        films.sort(key=lambda f: -(f["score"] or 0))
        job["total"] = len(films)
        for i, f in enumerate(films, 1):
            scored = {"score": f["score"], "bucket": f["bucket"], "breakdown": f["breakdown"]}
            facts = build_facts(f, scored, dstats)
            h = scoring.facts_hash(facts)
            prompt_facts = {**facts, "user_taste_profile": prof, "films_user_has_seen": seen_titles[:40]}
            job["message"] = f"Judging {f['title']} ({i}/{len(films)})"
            v = llm.judge(prompt_facts, f, scored, settings)
            conn.execute(
                "UPDATE verdicts SET decision=?, confidence=?, note=?, why_for_you=?, pair_with=?, source=?,"
                " facts_hash=?, updated_at=CURRENT_TIMESTAMP WHERE film_id=?",
                (v["decision"], v["confidence"], v["note"], v["why_for_you"], v["pair_with"], v["source"], h, f["id"]))
            conn.commit()
            job["done"] = i
        job["message"] = f"Judged {len(films)} films with {settings['ollama_model']}."


# ------------------------------------------------------------------ Tonight mode
def tonight(prompt: str, minutes: int | None) -> dict:
    settings = db.get_settings()
    filters = llm.parse_filters(prompt, settings) if prompt.strip() else {"keywords": []}
    max_rt = min([x for x in (minutes, filters.get("max_runtime")) if x] or [None]) if (minutes or filters.get("max_runtime")) else None
    with db.session() as conn:
        films = list_films(conn, "active")
    kws = [k.lower() for k in filters.get("keywords", []) if k]
    dirs = [d.lower() for d in filters.get("directors", []) if d]
    ranked = []
    for f in films:
        if (f["decision"] or f["bucket"]) == "DELETE":
            continue
        rt = f["runtime_min"] or 105
        if max_rt and rt > max_rt:
            continue
        if filters.get("min_runtime") and rt < filters["min_runtime"]:
            continue
        if filters.get("year_from") and (f["year"] or 0) < filters["year_from"]:
            continue
        if filters.get("year_to") and (f["year"] or 9999) > filters["year_to"]:
            continue
        if dirs and not any(d in (f["director"] or "").lower() for d in dirs):
            continue
        hay = " ".join(str(f.get(k) or "") for k in ("title", "overview", "legacy_verdict", "note", "genres")).lower()
        hits = sum(1 for k in kws if k in hay)
        rank = (f["score"] or 0) + min(20, hits * 8) + (6 if f.get("folder_film_count") == 1 else 0)
        ranked.append((rank, f))
    ranked.sort(key=lambda t: -t[0])
    picks = [f for _, f in ranked[:3]]
    return {"filters": {**filters, "max_runtime": max_rt}, "picks": picks,
            "summary": llm.explain_picks(prompt, picks, settings), "matched": len(ranked)}


# ------------------------------------------------------------------ file actions
def _require_actions() -> None:
    if not db.get_settings().get("allow_file_actions"):
        raise PermissionError("File actions are disabled. Enable them in Settings first.")


def _root_of(path: str) -> Path:
    for r in db.get_settings()["library_roots"]:
        if Path(path).resolve().is_relative_to(Path(r).resolve()):
            return Path(r)
    raise ValueError("File is outside every configured library root")


def open_file(path: str) -> None:
    _require_actions()
    os.startfile(path)  # noqa: S606 - local player launch, Windows only


def mark_seen(film_id: int) -> str:
    _require_actions()
    with db.session() as conn:
        fl = conn.execute("SELECT * FROM files WHERE film_id=? AND present=1", (film_id,)).fetchall()
        if not fl:
            raise FileNotFoundError("No file on disk for this film")
        cfg = db.get_settings()
        seen_names = cfg["seen_folder_names"]
        director_roots = {str(Path(r)).lower() for r in cfg.get("director_roots", [])}
        seen_name = seen_names[0]
        for row in fl:
            root = _root_of(row["path"])
            if str(root).lower() in director_roots or row["folder"] is None:
                dest_dir = root / seen_names[0]          # one shared seen folder for the whole root
            else:
                # per-folder seen: reuse this folder's own Seen subfolder (any spelling), else create one
                top = root / row["folder"]
                existing = [d for d in top.iterdir() if d.is_dir() and d.name.lower() in {n.lower() for n in seen_names}] if top.is_dir() else []
                seen_name = existing[0].name if existing else "Seen"
                dest_dir = top / seen_name
            dest_dir.mkdir(exist_ok=True)
            dest = dest_dir / row["filename"]
            if dest.exists():
                raise FileExistsError(f"{dest} already exists")
            shutil.move(row["path"], dest)
            conn.execute("UPDATE files SET path=?, folder=? WHERE id=?",
                         (str(dest), seen_name if str(root).lower() in director_roots else row["folder"], row["id"]))
        conn.execute("UPDATE films SET status='seen' WHERE id=?", (film_id,))
    return "moved"


def trash_film(film_id: int) -> str:
    _require_actions()
    from send2trash import send2trash
    with db.session() as conn:
        for row in conn.execute("SELECT * FROM files WHERE film_id=? AND present=1", (film_id,)).fetchall():
            send2trash(row["path"])
            conn.execute("UPDATE files SET present=0 WHERE id=?", (row["id"],))
        conn.execute("UPDATE films SET status='missing' WHERE id=?", (film_id,))
    return "recycled"

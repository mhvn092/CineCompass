"""FastAPI app. Run:  python -m backend.main   (opens a native window if pywebview is installed)."""
from __future__ import annotations

import sys
import threading
import webbrowser
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, engine, llm

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
app = FastAPI(title="CineCompass")


@app.on_event("startup")
def _startup() -> None:
    db.init_db()
    with db.session() as c:
        empty = c.execute("SELECT COUNT(*) FROM films").fetchone()[0] == 0
    if empty:  # first run: import everything found on disk (+ legacy library JSON) automatically
        engine.start_job("scan", engine.scan_job)


# --------------------------------------------------------------------- models
class RatingIn(BaseModel):
    rating: float | None  # None clears the rating


class FilmPatch(BaseModel):
    title: str | None = None
    year: int | None = None
    director: str | None = None
    category: str | None = None   # "" clears it


class BulkCategoryIn(BaseModel):
    ids: list[int]
    category: str                  # "" clears it


class TonightIn(BaseModel):
    prompt: str = ""
    minutes: int | None = None


class JudgeIn(BaseModel):
    force: bool = False
    ids: list[int] | None = None


# --------------------------------------------------------------------- routes
@app.get("/api/status")
def status():
    with db.session() as c:
        n = lambda sql: c.execute(sql).fetchone()[0]  # noqa: E731
        counts = {
            "active": n("SELECT COUNT(*) FROM films WHERE status='active'"),
            "seen": n("SELECT COUNT(*) FROM films WHERE status='seen'"),
            "review": n("SELECT COUNT(*) FROM films WHERE needs_review=1 AND status!='missing'"),
            "rated": n("SELECT COUNT(*) FROM ratings"),
            "llm_judged": n("SELECT COUNT(*) FROM verdicts WHERE source LIKE 'llm:%'"),
        }
    return {"counts": counts, "ollama": llm.status(db.get_settings()), "jobs": engine.JOBS}


@app.get("/api/films")
def films(status: str = "active"):
    with db.session() as c:
        return engine.list_films(c, status)


@app.get("/api/films/{film_id}")
def film(film_id: int):
    with db.session() as c:
        f = engine.get_film(c, film_id)
    if not f:
        raise HTTPException(404, "Film not found")
    return f


@app.patch("/api/films/{film_id}")
def patch_film(film_id: int, body: FilmPatch):
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(400, "Nothing to update")
    if "category" in fields:
        fields["category"] = fields["category"].strip() or None
    sets = ", ".join(f"{k}=?" for k in fields)
    reviewed = ", needs_review=0, match_confidence=1.0" if set(fields) - {"category"} else ""
    with db.session() as c:
        c.execute(f"UPDATE films SET {sets}{reviewed} WHERE id=?", [*fields.values(), film_id])
    engine.rescore()
    return {"ok": True}


@app.post("/api/categories/assign")
def assign_category(body: BulkCategoryIn):
    cat = body.category.strip() or None
    with db.session() as c:
        c.executemany("UPDATE films SET category=? WHERE id=?", [(cat, i) for i in body.ids])
    engine.rescore()
    return {"ok": True, "updated": len(body.ids)}


@app.get("/api/categories")
def categories():
    with db.session() as c:
        return engine.list_categories(c)


@app.post("/api/films/{film_id}/rate")
def rate(film_id: int, body: RatingIn):
    with db.session() as c:
        if body.rating is None:
            c.execute("DELETE FROM ratings WHERE film_id=?", (film_id,))
        else:
            if not 0.5 <= body.rating <= 5:
                raise HTTPException(400, "Rating must be between 0.5 and 5")
            c.execute("INSERT INTO ratings(film_id, rating) VALUES(?,?) ON CONFLICT(film_id) "
                      "DO UPDATE SET rating=excluded.rating, updated_at=CURRENT_TIMESTAMP", (film_id, body.rating))
    engine.rescore()
    return {"ok": True}


def _action(fn, *a):
    try:
        return {"ok": True, "result": fn(*a)}
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except (FileNotFoundError, FileExistsError, ValueError) as e:
        raise HTTPException(409, str(e))


@app.post("/api/films/{film_id}/open")
def open_film(film_id: int):
    with db.session() as c:
        f = engine.get_film(c, film_id)
    if not f or not f["path"]:
        raise HTTPException(404, "No file for this film")
    return _action(engine.open_file, f["path"])


@app.post("/api/films/{film_id}/seen")
def seen(film_id: int):
    res = _action(engine.mark_seen, film_id)
    engine.rescore()
    return res


@app.post("/api/films/{film_id}/trash")
def trash(film_id: int):
    res = _action(engine.trash_film, film_id)
    engine.rescore()
    return res


@app.post("/api/scan")
def scan():
    return engine.start_job("scan", engine.scan_job)


@app.post("/api/rescore")
def rescore():
    return {"films": engine.rescore()}


@app.post("/api/judge")
def judge(body: JudgeIn):
    return engine.start_job("judge", lambda job: engine.judge_job(job, body.force, body.ids))


@app.post("/api/tonight")
def tonight(body: TonightIn):
    return engine.tonight(body.prompt, body.minutes)


@app.get("/api/settings")
def get_settings():
    return db.get_settings()


@app.put("/api/settings")
def put_settings(patch: dict):
    s = db.set_settings(patch)
    engine.rescore()
    return s


app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="ui")


# --------------------------------------------------------------------- launcher
def main(port: int = 8765) -> None:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    try:
        import webview  # optional: native window

        webview.create_window("CineCompass", url, width=1360, height=880, background_color="#07090e")
        webview.start()
    except ImportError:
        print(f"CineCompass running at {url}  (Ctrl+C to quit)")
        webbrowser.open(url)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            sys.exit(0)


if __name__ == "__main__":
    main()

import json
import os

import pytest

from backend import db, engine, llm, scanner, scoring

SETTINGS = {"weights": {"critics": .35, "canon": .30, "taste": 0, "director": .25, "practical": .10},
            "bucket_cuts": {"must": 65, "watch": 53, "keep": 46}}


@pytest.fixture()
def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    db.init_db()
    return tmp_path


# ---------------------------------------------------------------- scoring
def film(**kw):
    base = {"director": "X", "runtime_min": 100, "quality": "720p"}
    return {**base, **kw}


def test_great_film_beats_weak_film():
    great = scoring.score_film(film(rt_critics=98, metacritic=95, imdb=8.6, tspdt_rank=20), {}, SETTINGS)
    weak = scoring.score_film(film(rt_critics=55, metacritic=48, imdb=6.0, tspdt_rank=None, ss_2022="Unranked"), {}, SETTINGS)
    assert great["bucket"] == "MUST WATCH" and weak["bucket"] == "DELETE"
    assert great["score"] > weak["score"] + 30


def test_missing_data_is_skipped_not_punished():
    s = scoring.score_film(film(rt_critics=90), {}, SETTINGS)
    keys = {b["key"]: b for b in s["breakdown"]}
    assert keys["canon"]["value"] is None and keys["canon"]["weight"] == 0
    assert abs(sum(b["weight"] for b in s["breakdown"]) - 1) < 0.01


def test_director_affinity_moves_score():
    f = film(rt_critics=80, metacritic=75, imdb=7.5)
    loved = scoring.score_film(f, {"X": {"sum": 10.0, "n": 2}}, SETTINGS)["score"]
    hated = scoring.score_film(f, {"X": {"sum": 3.0, "n": 2}}, SETTINGS)["score"]
    assert loved > hated


def test_fast_clear_bonus():
    assert scoring.practical_component(film(folder_film_count=1)) > scoring.practical_component(film(folder_film_count=4))


def test_no_data_at_all_is_neutral():
    s = scoring.score_film({"director": None}, {}, SETTINGS)
    assert 0 <= s["score"] <= 100


@pytest.mark.parametrize("bucket,req,expect", [
    ("KEEP", "MUST WATCH", "WATCH"), ("WATCH", "DELETE", "KEEP"),
    ("WATCH", "MUST WATCH", "MUST WATCH"), ("DELETE", "WATCH", "KEEP"), ("KEEP", "nonsense", "KEEP")])
def test_llm_can_move_at_most_one_level(bucket, req, expect):
    assert scoring.shift_bucket(bucket, req) == expect


# ---------------------------------------------------------------- llm guardrails
def test_numbers_guard():
    facts = {"year": 1960, "runtime_min": 143, "imdb": 8.4}
    assert llm.numbers_ok("A 1960 film running 143 minutes.", facts)
    assert not llm.numbers_ok("Won 7 Oscars.", facts)


def test_judge_falls_back_when_ollama_down():
    scored = {"score": 70.0, "bucket": "MUST WATCH", "breakdown": [{"key": "critics", "label": "Critical consensus", "value": 80, "contribution": 28}]}
    v = llm.judge({"title": "T"}, {"legacy_verdict": None}, scored, {"ollama_url": "http://127.0.0.1:1", "ollama_model": "x"})
    assert v["source"] == "template" and v["decision"] == "MUST WATCH"


def test_judge_rejects_hallucinated_numbers(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda *a, **k: {"decision": "DELETE", "confidence": .9,
                                                       "note": "Won 9 Oscars.", "why_for_you": "x"})
    scored = {"score": 70.0, "bucket": "MUST WATCH", "breakdown": []}
    v = llm.judge({"title": "T", "year": 1950}, {"legacy_verdict": None}, scored, {"ollama_model": "m"})
    assert "Oscars" not in v["note"]          # invented claim dropped
    assert v["decision"] == "WATCH"           # DELETE clamped to one level below MUST WATCH->WATCH


def test_heuristic_filters():
    assert llm.heuristic_filters("something under 90 minutes")["max_runtime"] == 90
    assert llm.heuristic_filters("less than 2 hours")["max_runtime"] == 120
    f = llm.heuristic_filters("a 1970s drama")
    assert (f["year_from"], f["year_to"]) == (1970, 1979)


# ---------------------------------------------------------------- scanner
def make_lib(root):
    for d, files in {"Akira Kurosawa": ["Drunken_Angel_1948_720p.mkv"], "Billy Wilder": ["Some.New.Movie.1959.1080p.BluRay.mkv"],
                     "#SEEN": ["Black_Swan_2010.mkv"], "_cinecompass": ["ignored.mkv"]}.items():
        (root / d).mkdir()
        for f in files:
            (root / d / f).write_bytes(b"x" * 2048)
    (root / "movies_library.json").write_text(json.dumps({"active_movies": [{
        "filename": "Drunken_Angel_1948_720p.mkv", "title": "Drunken Angel", "director": "Akira Kurosawa",
        "original_director": "Akira Kurosawa", "year": 1948, "runtime_min": 98, "rt_critics": 97, "recommendation": "MUST WATCH"}],
        "seen_movies": []}), encoding="utf-8")


def test_scan_seeds_legacy_parses_new_and_skips_underscore(tmpdb):
    lib = tmpdb / "lib"; lib.mkdir(); make_lib(lib)
    db.set_settings({"library_roots": [str(lib)], "director_roots": [str(lib)]})
    st = scanner.scan(probe=False)
    assert st["files"] == 3 and st["new"] == 3
    with db.session() as c:
        by = {f["title"]: f for f in engine.list_films(c, "all")}
    assert by["Drunken Angel"]["rt_critics"] == 97 and by["Drunken Angel"]["needs_review"] == 0
    assert by["Some New Movie"]["year"] == 1959 and by["Some New Movie"]["director"] == "Billy Wilder"
    assert any(f["status"] == "seen" for f in by.values())
    assert scanner.scan(probe=False)["new"] == 0     # idempotent


def test_missing_file_is_flagged(tmpdb):
    lib = tmpdb / "lib"; lib.mkdir(); make_lib(lib)
    db.set_settings({"library_roots": [str(lib)], "director_roots": [str(lib)]})
    scanner.scan(probe=False)
    os.remove(lib / "Billy Wilder" / "Some.New.Movie.1959.1080p.BluRay.mkv")
    assert scanner.scan(probe=False)["missing"] == 1
    with db.session() as c:
        assert not any(f["title"] == "Some New Movie" for f in engine.list_films(c, "active"))


def test_rating_changes_scores_and_llm_verdict_survives_unrelated_rescore(tmpdb):
    lib = tmpdb / "lib"; lib.mkdir(); make_lib(lib)
    db.set_settings({"library_roots": [str(lib)], "director_roots": [str(lib)]})
    scanner.scan(probe=False); engine.rescore()
    with db.session() as c:
        f = next(x for x in engine.list_films(c, "active") if x["title"] == "Drunken Angel")
        c.execute("UPDATE verdicts SET source='llm:m', note='AI note' WHERE film_id=?", (f["id"],))
    engine.rescore()
    with db.session() as c:
        assert engine.get_film(c, f["id"])["note"] == "AI note"       # same facts -> kept
        c.execute("INSERT INTO ratings(film_id, rating) VALUES (?, 5)", (f["id"],))
    engine.rescore()
    with db.session() as c:
        assert engine.get_film(c, f["id"])["note"] != "AI note"       # facts changed -> invalidated


def test_file_actions_disabled_by_default(tmpdb):
    with pytest.raises(PermissionError):
        engine.mark_seen(1)


def test_tonight_respects_runtime(tmpdb):
    lib = tmpdb / "lib"; lib.mkdir(); make_lib(lib)
    db.set_settings({"library_roots": [str(lib)], "director_roots": [str(lib)]})
    scanner.scan(probe=False); engine.rescore()
    r = engine.tonight("under 100 minutes", None)
    assert all((p["runtime_min"] or 105) <= 100 for p in r["picks"])


def test_per_folder_seen_and_user_category(tmpdb):
    root = tmpdb / "annual"
    for rel in ["2010/A_2010_720p.mkv", "2010/Seen/B_2010_720p.mkv", "2011/C_2011_720p.mkv"]:
        p = root / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"x")
    db.set_settings({"library_roots": [str(root)], "director_roots": []})
    scanner.scan(probe=False); engine.rescore()
    with db.session() as c:
        by = {f["title"]: f for f in engine.list_films(c, "all")}
        assert by["B"]["status"] == "seen" and by["A"]["status"] == "active"
        assert by["A"]["director"] is None and by["A"]["group"] == "2010"
        assert by["A"]["folder_film_count"] == 1
        c.execute("UPDATE films SET category='Noir' WHERE title IN ('A','C')")
    with db.session() as c:
        a = next(f for f in engine.list_films(c, "active") if f["title"] == "A")
        assert a["group"] == "Noir" and a["folder_film_count"] == 2
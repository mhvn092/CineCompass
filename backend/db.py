"""SQLite storage for CineCompass (stdlib sqlite3 — no ORM needed at this scale)."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = APP_DIR / "data"
DB_PATH = Path(os.environ.get("CINECOMPASS_DB", DATA_DIR / "cinecompass.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS films (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    year INTEGER,
    director TEXT,
    runtime_min INTEGER,
    tmdb_id INTEGER,
    overview TEXT,
    genres TEXT,
    country TEXT,
    poster_url TEXT,
    rt_critics INTEGER,
    rt_audience INTEGER,
    metacritic INTEGER,
    imdb REAL,
    letterboxd REAL,
    tspdt_rank INTEGER,
    ss_2022 TEXT,
    legacy_label TEXT,
    legacy_verdict TEXT,
    status TEXT NOT NULL DEFAULT 'active',      -- active | seen | missing
    match_confidence REAL NOT NULL DEFAULT 1.0, -- <0.8 shows up in the review queue
    needs_review INTEGER NOT NULL DEFAULT 0,
    category TEXT,                              -- user-chosen category (overrides director/folder grouping)
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    film_id INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    folder TEXT,
    size_mb REAL,
    quality TEXT,
    present INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS ratings (
    film_id INTEGER PRIMARY KEY REFERENCES films(id) ON DELETE CASCADE,
    rating REAL NOT NULL,                       -- 0.5 .. 5
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS verdicts (
    film_id INTEGER PRIMARY KEY REFERENCES films(id) ON DELETE CASCADE,
    score REAL,
    bucket TEXT,
    breakdown TEXT,                             -- json
    decision TEXT,                              -- final (post-LLM) bucket
    confidence REAL,
    note TEXT,
    why_for_you TEXT,
    pair_with TEXT,
    source TEXT,                                -- 'llm:<model>' | 'template'
    facts_hash TEXT,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_film ON files(film_id);
CREATE INDEX IF NOT EXISTS idx_films_status ON films(status);
"""

DEFAULT_SETTINGS = {
    "library_roots": [str(APP_DIR.parent)],
    "seen_folder_names": ["#SEEN", "SEEN"],
    "director_roots": [str(APP_DIR.parent)],
    "ollama_url": "http://localhost:11434",
    "ollama_model": "qwen3:8b",
    "allow_file_actions": False,
    "tmdb_key": "",
    "omdb_key": "",
    "weights": {"critics": 0.35, "canon": 0.30, "taste": 0.0, "director": 0.25, "practical": 0.10},
    "bucket_cuts": {"must": 65, "watch": 53, "keep": 46},
}


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with session() as c:
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(films)")}
        if "category" not in cols:  # migrate older databases
            c.execute("ALTER TABLE films ADD COLUMN category TEXT")


def get_settings() -> dict:
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    with session() as c:
        for row in c.execute("SELECT key, value FROM settings"):
            out[row["key"]] = json.loads(row["value"])
    return out


def set_settings(patch: dict) -> dict:
    with session() as c:
        for k, v in patch.items():
            if k in DEFAULT_SETTINGS:
                c.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, json.dumps(v)),
                )
    return get_settings()

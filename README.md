# CineCompass

A local cinephile recommender: scans your movie folders, scores every unwatched film
(explainable maths), and optionally asks a local LLM (Ollama) for a cinephile verdict.

## Run
Double-click `run.bat` (or `.venv\Scripts\python -m backend.main`). First launch auto-imports
the library, seeding from the legacy `movies_library.json` so curated data is kept.

## Local AI (optional)
```
ollama pull qwen3:8b      # or gemma3:12b — change in Settings
```
Then click **✨ Judge with AI**. Without Ollama everything still works with auto notes.

## How scoring works
`critics 35% · canon 30% · director affinity 25% · practical 10%` (editable). Components with no
data are skipped. Rate films in *Seen & Taste* to activate director affinity.
The LLM may move a bucket by at most one level and any verdict containing a number that is not in the
input facts is discarded.

## Libraries, groups & seen folders
Add any number of library roots in Settings. Each top-level sub-folder is a *group* (a director, a year…).
A sub-folder named `Seen` / `#SEEN` at **any depth** marks its films as watched (e.g. `2010/Seen/…`).
Roots listed in `director_roots` treat folders as directors; elsewhere the director is left blank.
Per film you can set your own **Category** (drawer → Category); it overrides director/folder for grouping,
the Fast-Clear queue and taste affinity.

## Safety
Play / Mark seen / Recycle are **off** until enabled in Settings. Recycle uses the Recycle Bin.

## Tests
`.venv\Scripts\python -m pytest -q`

## Layout
`backend/` db · scanner · scoring · llm · engine · main (FastAPI) — `frontend/` vanilla JS — `data/` SQLite (git-ignored)

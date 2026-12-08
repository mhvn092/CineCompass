"""Layer B — local LLM judge via Ollama, with strict guardrails and a template fallback."""
from __future__ import annotations

import json
import re

import httpx

from .scoring import BUCKETS, shift_bucket

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": BUCKETS},
        "confidence": {"type": "number"},
        "note": {"type": "string"},
        "why_for_you": {"type": "string"},
        "pair_with": {"type": "string"},
        "reason_if_changed": {"type": "string"},
    },
    "required": ["decision", "confidence", "note", "why_for_you"],
}

FILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "max_runtime": {"type": ["integer", "null"]},
        "min_runtime": {"type": ["integer", "null"]},
        "year_from": {"type": ["integer", "null"]},
        "year_to": {"type": ["integer", "null"]},
        "keywords": {"type": "array", "items": {"type": "string"}},
        "directors": {"type": "array", "items": {"type": "string"}},
        "prefer_light": {"type": "boolean"},
    },
    "required": ["keywords"],
}

SYSTEM_VERDICT = (
    "You are a film-literate curator advising one cinephile on whether to watch a film from their "
    "personal backlog. You are given VERIFIED FACTS and a preliminary decision from a scoring engine.\n"
    "Rules:\n"
    "1. Use ONLY the facts provided. Never invent ratings, awards, cast or plot details.\n"
    "2. Do not write any number that is not present in the facts (years/runtimes/scores given are fine).\n"
    "3. You may move the decision at most ONE level from the engine's bucket "
    "(DELETE < KEEP < WATCH < MUST WATCH). If you change it, say why in reason_if_changed.\n"
    "4. 'note' is 1-2 sentences of cinephile judgement. 'why_for_you' ties it to the user's taste profile "
    "(or says what is unknown). 'pair_with' is optionally ONE film title from the user's seen list.\n"
    "Reply with JSON only."
)


def _client(settings: dict, timeout: float) -> httpx.Client:
    return httpx.Client(base_url=settings["ollama_url"], timeout=timeout, trust_env=False)  # local service: never via system proxy


def status(settings: dict) -> dict:
    try:
        with _client(settings, 2.0) as c:
            models = [m["name"] for m in c.get("/api/tags").json().get("models", [])]
        return {"online": True, "models": models, "model": settings["ollama_model"],
                "model_ready": any(m.split(":")[0] == settings["ollama_model"].split(":")[0] and
                                   (":" not in settings["ollama_model"] or m == settings["ollama_model"])
                                   for m in models)}
    except Exception:
        return {"online": False, "models": [], "model": settings["ollama_model"], "model_ready": False}


def _chat(settings: dict, system: str, user: str, schema: dict, timeout: float = 120.0) -> dict:
    body = {
        "model": settings["ollama_model"],
        "stream": False,
        "think": False,
        "format": schema,
        "options": {"temperature": 0.3, "num_ctx": 4096},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    with _client(settings, timeout) as c:
        r = c.post("/api/chat", json=body)
        r.raise_for_status()
        return json.loads(r.json()["message"]["content"])


_NUM = re.compile(r"\d+(?:\.\d+)?")


def numbers_ok(text: str, facts: dict) -> bool:
    """True if every number in ``text`` also appears in the facts."""
    allowed = set(_NUM.findall(json.dumps(facts, ensure_ascii=False)))
    return all(n in allowed for n in _NUM.findall(text or ""))


def template_verdict(film: dict, scored: dict) -> dict:
    top = max((b for b in scored["breakdown"] if b["value"] is not None),
              key=lambda b: b["contribution"], default=None)
    note = film.get("legacy_verdict") or (
        f"Scores {scored['score']:.0f}/100 overall" + (f", driven mainly by {top['label'].lower()}." if top else "."))
    why = "Not enough rated films yet to personalise — rate a few you have seen." \
        if not any(b["key"] == "director" and b["value"] is not None for b in scored["breakdown"]) \
        else "Your ratings of this director's other films feed this score."
    return {"decision": scored["bucket"], "confidence": 0.5, "note": note, "why_for_you": why,
            "pair_with": "", "source": "template"}


def judge(facts: dict, film: dict, scored: dict, settings: dict) -> dict:
    """LLM verdict for one film; always returns a valid verdict dict."""
    user = "FACTS:\n" + json.dumps(facts, ensure_ascii=False, indent=1)
    try:
        out = _chat(settings, SYSTEM_VERDICT, user, VERDICT_SCHEMA)
        decision = shift_bucket(scored["bucket"], out.get("decision", scored["bucket"]))
        note = (out.get("note") or "").strip()
        why = (out.get("why_for_you") or "").strip()
        if not note or not numbers_ok(note + " " + why, facts):
            fb = template_verdict(film, scored)
            note, why = fb["note"], fb["why_for_you"]
            src = "template+llm-decision"
        else:
            src = f"llm:{settings['ollama_model']}"
        return {"decision": decision, "confidence": max(0.0, min(1.0, float(out.get("confidence", 0.6)))),
                "note": note, "why_for_you": why, "pair_with": (out.get("pair_with") or "").strip(),
                "source": src}
    except Exception:
        return template_verdict(film, scored)


# ---------------------------------------------------------------- Tonight mode

def heuristic_filters(prompt: str) -> dict:
    """Regex fallback so Tonight mode works with no LLM."""
    p = prompt.lower()
    f: dict = {"keywords": [], "directors": [], "max_runtime": None, "min_runtime": None,
               "year_from": None, "year_to": None, "prefer_light": any(w in p for w in ("light", "fun", "easy", "comedy"))}
    m = re.search(r"(?:under|less than|max(?:imum)?|within|<)\s*(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|min|minutes)?", p) \
        or re.search(r"(\d+)\s*(min|minutes)", p)
    if m:
        n = float(m.group(1))
        unit = (m.group(2) or "min")
        f["max_runtime"] = int(n * 60) if unit.startswith("h") else int(n)
    m = re.search(r"(19|20)\d0s", p)
    if m:
        f["year_from"] = int(m.group(0)[:4]); f["year_to"] = f["year_from"] + 9
    if "silent" in p or "pre-war" in p:
        f["year_to"] = 1935
    return f


def parse_filters(prompt: str, settings: dict) -> dict:
    base = heuristic_filters(prompt)
    try:
        out = _chat(settings,
                    "Convert the user's movie-night request into JSON filters. Only fill fields the user "
                    "implied; use null/[] otherwise. keywords are words likely to appear in a film description.",
                    prompt, FILTER_SCHEMA, timeout=60.0)
        for k, v in out.items():
            if v not in (None, [], ""):
                base[k] = v
    except Exception:
        pass
    return base


def explain_picks(prompt: str, picks: list[dict], settings: dict) -> str:
    facts = [{"title": p["title"], "year": p["year"], "director": p["director"], "runtime_min": p["runtime_min"],
              "score": p["score"], "note": p.get("note", "")} for p in picks]
    try:
        out = _chat(settings,
                    "You recommend tonight's film. Given the request and 1-3 candidate films (facts only), write 2-3 "
                    "sentences saying which to start with and why. Use no numbers except those given. JSON only.",
                    json.dumps({"request": prompt, "candidates": facts}, ensure_ascii=False),
                    {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
                    timeout=60.0)
        s = (out.get("summary") or "").strip()
        if s and numbers_ok(s, facts):
            return s
    except Exception:
        pass
    if not picks:
        return "Nothing in your backlog matches that. Try loosening the time limit."
    return f"Start with {picks[0]['title']} ({picks[0]['runtime_min']} min) — it ranks highest for your request."

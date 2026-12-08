"""Layer A — deterministic, explainable scoring (no LLM needed).

Each component yields 0-100 or ``None`` (no data).  The final score is the weighted
mean over the components that *have* data, so missing metadata never drags a film down.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

LABELS = {
    "critics": "Critical consensus",
    "canon": "Canon standing",
    "taste": "Taste similarity",
    "director": "Director affinity",
    "practical": "Practical fit",
}
BUCKETS = ["DELETE", "KEEP", "WATCH", "MUST WATCH"]  # ordered low -> high


def critics_component(f: dict) -> float | None:
    # Scales are stretched to the band where real library films live (a 60% RT film is already weak).
    parts = []  # (value 0-100, weight)
    if f.get("rt_critics") is not None:
        parts.append(((f["rt_critics"] - 50) * 2, 1.0))            # 50 -> 0, 100 -> 100
    if f.get("metacritic") is not None:
        parts.append(((f["metacritic"] - 40) / 60 * 100, 1.0))    # 40 -> 0, 100 -> 100
    if f.get("imdb") is not None:
        parts.append(((f["imdb"] - 5.5) / 3.5 * 100, 1.0))         # 5.5 -> 0, 9.0 -> 100
    if f.get("letterboxd") is not None:
        parts.append(((f["letterboxd"] - 2.8) / 2.2 * 100, 1.0))   # 2.8 -> 0, 5.0 -> 100
    if not parts:
        return None
    total_w = sum(w for _, w in parts)
    return max(0.0, min(100.0, sum(v * w for v, w in parts) / total_w))


def canon_component(f: dict) -> float | None:
    tspdt, ss = f.get("tspdt_rank"), (f.get("ss_2022") or "")
    if tspdt is None and not ss:
        return None
    cands = [35.0]  # a real film that simply isn't canonised: neutral-low, not punished hard
    if tspdt:
        # rank 1-50 -> 100 ... rank 1000 -> ~55
        cands.append(100.0 if tspdt <= 50 else 100 - 45 * math.log(tspdt / 50) / math.log(20))
    m = re.match(r"#(\d+)", ss)
    if m:
        cands.append(100 - int(m.group(1)) * 0.15)           # #250 -> 62
    elif ss.startswith("Top 250"):
        cands.append(70.0)
    elif ss.startswith("Voted"):
        cands.append(50.0)
    return max(cands)


def director_component(f: dict, director_stats: dict) -> float | None:
    """Shrunk mean of *your* ratings of this director's other films."""
    st = director_stats.get(f.get("affinity_key") or f.get("director"))
    if not st or st["n"] == 0:
        return None
    mean = st["sum"] / st["n"]
    shrink = 1.0  # one pseudo-observation at 'neutral'
    val = (st["sum"] + 3.0 * shrink) / (st["n"] + shrink)   # neutral = 3.0 stars
    return max(0.0, min(100.0, (val - 0.5) / 4.5 * 100)) if mean is not None else None


def practical_component(f: dict) -> float:
    rt = f.get("runtime_min") or 105
    score = 80 if rt <= 100 else 65 if rt <= 130 else 50 if rt <= 160 else 35
    if f.get("folder_film_count") == 1:
        score += 15                      # clears a whole director folder
    q = (f.get("quality") or "").lower()
    if "1080" in q or "bluray" in q:
        score += 5
    elif "dvd" in q:
        score -= 3
    if f.get("size_mb") and rt and f["size_mb"] / rt > 25:
        score -= 8                       # bloated encode: cheap reclaim if skipped
    return max(0.0, min(100.0, float(score)))


def bucket_for(score: float, cuts: dict) -> str:
    if score >= cuts["must"]:
        return "MUST WATCH"
    if score >= cuts["watch"]:
        return "WATCH"
    if score >= cuts["keep"]:
        return "KEEP"
    return "DELETE"


def score_film(f: dict, director_stats: dict, settings: dict, taste: float | None = None) -> dict:
    comps = {
        "critics": critics_component(f),
        "canon": canon_component(f),
        "taste": taste,
        "director": director_component(f, director_stats),
        "practical": practical_component(f),
    }
    weights = settings["weights"]
    active = {k: v for k, v in comps.items() if v is not None and weights.get(k, 0) > 0}
    total_w = sum(weights[k] for k in active) or 1.0
    breakdown = []
    score = 0.0
    for k in LABELS:
        v = comps[k]
        w = weights.get(k, 0) / total_w if k in active else 0.0
        contrib = (v or 0) * w
        score += contrib
        breakdown.append({"key": k, "label": LABELS[k], "value": None if v is None else round(v, 1),
                          "weight": round(w, 3), "contribution": round(contrib, 1)})
    score = round(score if active else 50.0, 1)
    return {"score": score, "bucket": bucket_for(score, settings["bucket_cuts"]), "breakdown": breakdown}


def shift_bucket(bucket: str, requested: str) -> str:
    """Guardrail: the LLM may move the bucket by at most one level."""
    if requested not in BUCKETS or bucket not in BUCKETS:
        return bucket
    i, j = BUCKETS.index(bucket), BUCKETS.index(requested)
    return BUCKETS[i + max(-1, min(1, j - i))]


def facts_hash(facts: dict) -> str:
    return hashlib.sha1(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()[:16]

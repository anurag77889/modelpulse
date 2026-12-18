"""
Input drift maths. No database, no framework: lists of dicts in, numbers out.

The idea
--------
A model's *reference* is a snapshot of what its inputs normally look like.
For every input feature we sort the values into groups ("buckets") and remember
what share of the reference fell in each. Later we sort a window of newer
inputs into the same buckets. If the shares have moved, the inputs have
drifted.

PSI (Population Stability Index) is the score for "how far did the shares
move": for each bucket, (new share - old share) * ln(new share / old share),
added up. 0 means identical. Rules of thumb: under 0.1 fine, 0.1 to 0.25 worth
watching, over 0.25 a real shift.
"""

import bisect
import math
import statistics
from typing import Any

from app.config import settings

PROFILE_VERSION = 1

# Two special "buckets" every feature has, so absent values and surprises
# show up in the score instead of being silently ignored.
MISSING = "__missing__"  # key absent, null, or not the type the reference saw
OTHER = "__other__"  # a category the reference never saw

# A share of exactly 0 would make ln() blow up; floor it. Small enough not to
# matter for real shares, large enough that a brand-new category still scores.
_FLOOR = 1e-4

NUMERIC_BUCKETS = 10
# A number with this many distinct values or fewer (a 0/1 flag, a 1-5 rating)
# is treated as categories. It has too few values to cut into buckets, and a
# feature that was always one value would otherwise have nothing to compare.
DISCRETE_MAX = 10
MAX_CATEGORIES = 20


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _category_key(value: Any) -> str | None:
    """The label a value gets as a category, or None if it is not usable."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if _is_number(value):
        return repr(float(value))  # 1 and 1.0 are the same category
    return None


def _shares(counts: list[int] | dict[str, int], total: int):
    if isinstance(counts, dict):
        return {k: v / total for k, v in counts.items()}
    return [c / total for c in counts]


# ── Building a reference profile ──────────────────────────────────────────


def build_profile(rows: list[dict], max_features: int | None = None) -> dict:
    """
    Summarise `rows` (each an input_data dict) into a reference profile.

    Only top-level keys are used. Keys that cannot be compared (nested
    objects, mixed types, too many distinct values) are listed under
    "skipped" with the reason instead of being dropped silently.
    """
    max_features = max_features or settings.DRIFT_MAX_FEATURES
    rows = [r if isinstance(r, dict) else {} for r in rows]
    total = len(rows)
    if total == 0:
        raise ValueError("cannot build a profile from zero rows")

    presence: dict[str, int] = {}
    for row in rows:
        for key, value in row.items():
            if value is not None:
                presence[key] = presence.get(key, 0) + 1

    # Most commonly present keys first, name as tie-break, so which ones
    # survive the cap is deterministic.
    ordered = sorted(presence, key=lambda k: (-presence[k], k))
    features: dict[str, dict] = {}
    skipped: dict[str, str] = {}

    for key in ordered:
        if len(features) >= max_features:
            skipped[key] = "too_many_features"
            continue
        values = [row.get(key) for row in rows]
        present = [v for v in values if v is not None]
        entry, reason = _profile_feature(values, present, total)
        if entry is None:
            skipped[key] = reason
        else:
            features[key] = entry

    return {
        "version": PROFILE_VERSION,
        "n": total,
        "features": features,
        "skipped": skipped,
    }


def _profile_feature(values, present, total) -> tuple[dict | None, str]:
    if all(_is_number(v) for v in present):
        distinct = set(float(v) for v in present)
        if len(distinct) > DISCRETE_MAX:
            return _numeric_entry(values, present, total), ""
        return _categorical_entry(values, total), ""

    if all(isinstance(v, (str, bool)) for v in present):
        if len({_category_key(v) for v in present}) > MAX_CATEGORIES:
            return None, "high_cardinality"
        return _categorical_entry(values, total), ""

    if any(isinstance(v, (dict, list)) for v in present):
        return None, "nested"
    return None, "mixed_types"


def _numeric_entry(values, present, total) -> dict:
    numbers = sorted(float(v) for v in present)
    cuts = statistics.quantiles(numbers, n=NUMERIC_BUCKETS, method="inclusive")
    edges = sorted(set(cuts))  # ties collapse; fewer buckets is fine
    counts = [0] * (len(edges) + 2)  # buckets..., then "missing"
    for v in values:
        counts[_numeric_slot(v, edges)] += 1
    return {
        "kind": "numeric",
        "edges": edges,
        "shares": _shares(counts, total),
        "median": statistics.median(numbers),
    }


def _numeric_slot(value: Any, edges: list[float]) -> int:
    if not _is_number(value):
        return len(edges) + 1  # the "missing" slot
    return bisect.bisect_right(edges, float(value))


def _categorical_entry(values, total) -> dict:
    counts: dict[str, int] = {}
    for v in values:
        key = _category_key(v) if v is not None else None
        key = key if key is not None else MISSING
        counts[key] = counts.get(key, 0) + 1
    counts.setdefault(MISSING, 0)
    counts[OTHER] = 0  # nothing is "unseen" in the reference itself
    return {"kind": "categorical", "shares": _shares(counts, total)}


# ── Scoring a window against a profile ────────────────────────────────────


def psi(reference_shares, current_shares) -> float:
    """PSI between two lists of shares (same length, same order)."""
    score = 0.0
    for r, c in zip(reference_shares, current_shares):
        r = max(r, _FLOOR)
        c = max(c, _FLOOR)
        score += (c - r) * math.log(c / r)
    return score


def feature_status(score: float) -> str:
    if score > settings.DRIFT_PSI_ALERT:
        return "drift"
    if score > settings.DRIFT_PSI_WATCH:
        return "watch"
    return "ok"


def severity_for_psi(score: float) -> str | None:
    """Alert severity for a PSI, or None when it is not over the alert line."""
    if score <= settings.DRIFT_PSI_ALERT:
        return None
    if score > 1.0:
        return "critical"
    if score > 0.5:
        return "high"
    return "medium"


def score_window(profile: dict, rows: list[dict]) -> dict:
    """
    Score `rows` against `profile`.

    Returns per-feature results plus the worst feature. Features present in
    the rows but unknown to the profile are listed as "new_features" (not
    scored, there is nothing to compare them with).
    """
    rows = [r if isinstance(r, dict) else {} for r in rows]
    total = len(rows)
    if total == 0:
        raise ValueError("cannot score an empty window")

    results: dict[str, dict] = {}
    for name, ref in profile["features"].items():
        values = [row.get(name) for row in rows]
        if ref["kind"] == "numeric":
            results[name] = _score_numeric(ref, values, total)
        else:
            results[name] = _score_categorical(ref, values, total)

    known = set(profile["features"]) | set(profile.get("skipped", {}))
    seen_now = {k for row in rows for k, v in row.items() if v is not None}
    new_features = sorted(seen_now - known)[:20]

    worst = max(results, key=lambda n: results[n]["psi"], default=None)
    return {
        "features": results,
        "new_features": new_features,
        "max_psi": results[worst]["psi"] if worst else 0.0,
        "worst_feature": worst,
    }


def _score_numeric(ref: dict, values, total) -> dict:
    edges = ref["edges"]
    counts = [0] * (len(edges) + 2)
    wrong_type = 0
    numbers = []
    for v in values:
        counts[_numeric_slot(v, edges)] += 1
        if v is not None and not _is_number(v):
            wrong_type += 1
        elif _is_number(v):
            numbers.append(float(v))
    current = _shares(counts, total)
    score = psi(ref["shares"], current)
    return {
        "kind": "numeric",
        "psi": round(score, 4),
        "status": feature_status(score),
        "missing_share": round(current[-1], 4),
        "unexpected_type": wrong_type,
        "reference_median": ref["median"],
        "current_median": statistics.median(numbers) if numbers else None,
    }


def _score_categorical(ref: dict, values, total) -> dict:
    ref_shares = ref["shares"]
    counts: dict[str, int] = {}
    wrong_type = 0
    for v in values:
        key = _category_key(v) if v is not None else None
        if key is None:
            key = MISSING
            if v is not None:
                wrong_type += 1
        elif key not in ref_shares:
            key = OTHER
        counts[key] = counts.get(key, 0) + 1

    current = _shares(counts, total)
    labels = sorted(set(ref_shares) | set(current))
    score = psi(
        [ref_shares.get(k, 0.0) for k in labels],
        [current.get(k, 0.0) for k in labels],
    )
    biggest = max(
        labels, key=lambda k: abs(current.get(k, 0.0) - ref_shares.get(k, 0.0))
    )
    return {
        "kind": "categorical",
        "psi": round(score, 4),
        "status": feature_status(score),
        "missing_share": round(current.get(MISSING, 0.0), 4),
        "unexpected_type": wrong_type,
        "top_shift": {
            "category": biggest,
            "reference": round(ref_shares.get(biggest, 0.0), 4),
            "current": round(current.get(biggest, 0.0), 4),
        },
    }

from rapidfuzz import fuzz

from .config import MATCH_THRESHOLD


def match_line(baselines, fp: str, desc_norm: str):
    """Return (baseline | None, match_confidence 0-1)."""
    for b in baselines:
        if b.fingerprint == fp:
            return b, 1.0
    best, best_score = None, 0.0
    for b in baselines:
        score = fuzz.token_set_ratio(desc_norm, b.description_norm) / 100
        if score > best_score:
            best, best_score = b, score
    return (best, best_score) if best_score >= MATCH_THRESHOLD else (None, 0.0)

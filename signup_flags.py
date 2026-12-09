"""A system's own signup checkboxes, and what they mean to the matcher.

Some games have a preference no other game has: Infinity players can ask for a
game without team-ops. Rather than a column per game, a system lists its extra
checkboxes, [{"key": "no_team_ops", "label": "Prefer a no team-ops game"}], on
the catalogue row, a club can replace the list with its own (ClubSystem, through
system_overrides), and a signup stores the keys its player ticked.

Unticked means "don't mind", so the matcher scores a MISMATCH: one player ticked
it and the other didn't. Both ticked, or neither, costs nothing. The cost is a
per-club weight (PairingConfig.flag_weights), part of the soft score like every
other weight, so it can make a match unlikely but never impossible. A system
with no checkboxes scores 0, so its pairings are exactly what they were.
"""
import re
from typing import Optional

from fastapi import HTTPException

# Where a checkbox's slider starts: just under a mirror match (5.0), above a
# rematch (3.0). A club asking for a checkbox wants it to count.
DEFAULT_WEIGHT = 4.0
MAX_FLAGS = 5


def _key(label: str) -> str:
    return "_".join(re.sub(r"[^a-z0-9]+", " ", label.lower()).split())[:40]


def clean(value) -> Optional[list]:
    """Validate an authored checkbox list. A key, once given, is kept, so
    renaming a label doesn't orphan the ticks on old signups. Empty is None."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail="Signup checkboxes must be a list.")
    out, seen = [], set()
    for item in value:
        label = str((item or {}).get("label", "") if isinstance(item, dict) else item).strip()
        if not label:
            continue
        if len(label) > 60:
            raise HTTPException(status_code=422, detail=f"Checkbox labels must be 60 characters or fewer: {label!r}.")
        key = _key(str(item.get("key") or "") if isinstance(item, dict) else "") or _key(label)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "label": label})
    if len(out) > MAX_FLAGS:
        raise HTTPException(status_code=422, detail=f"At most {MAX_FLAGS} signup checkboxes.")
    return out or None


def keys(config) -> list:
    """The checkbox keys this system offers, as the club runs it."""
    return [f["key"] for f in (getattr(config, "signup_flags", None) or [])]


def chosen(ticked, config) -> Optional[list]:
    """What to store on a signup: the ticked keys the system actually offers."""
    offered = keys(config)
    picked = [k for k in offered if k in set(ticked or [])]
    return picked or None


def weights(config, pconfig) -> dict:
    """Every offered key's weight: the club's, else the default."""
    saved = (getattr(pconfig, "flag_weights", None) or {}) if pconfig is not None else {}
    return {k: float(saved.get(k, DEFAULT_WEIGHT)) for k in keys(config)}


def clean_weights(value) -> Optional[dict]:
    if not value:
        return None
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="flag_weights must be an object.")
    out = {}
    for k, v in value.items():
        try:
            out[str(k)] = max(0.0, min(10.0, float(v)))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=f"Weight for {k!r} must be a number.")
    return out


def mismatch_score(a, b, config, pconfig) -> float:
    """Weighted count of checkboxes one signup ticked and the other didn't."""
    w = weights(config, pconfig)
    if not w:
        return 0.0
    fa, fb = set(getattr(a, "flags", None) or []), set(getattr(b, "flags", None) or [])
    return sum(weight for k, weight in w.items() if (k in fa) != (k in fb))

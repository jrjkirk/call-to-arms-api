"""A system's own signup checkboxes (signup_flags.py), and Infinity's first one.

Columns: the authored list on the catalogue and on a club's system, the keys a
signup ticked, and a club's weight per key. Infinity's catalogue row gets
"Prefer a no team-ops game", asked for by the club that plays it, unless a
platform admin has already set its checkboxes.
"""
import json

from sqlalchemy import text

COLUMNS = [
    ("systems", "signup_flags"),
    ("club_systems", "signup_flags"),
    ("signups", "flags"),
    ("pairing_configs", "flag_weights"),
]
INFINITY = [{"key": "no_team_ops", "label": "Prefer a no team-ops game"}]


def up(conn):
    for table, col in COLUMNS:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} JSON"))
    conn.execute(
        text("UPDATE systems SET signup_flags = CAST(:f AS JSON) WHERE slug = 'infinity' AND signup_flags IS NULL"),
        {"f": json.dumps(INFINITY)},
    )


def verify(conn):
    missing = []
    for table, col in COLUMNS:
        cols = {r[0] for r in conn.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = :t"), {"t": table})}
        if col not in cols:
            missing.append(f"{table}.{col} missing")
    return missing

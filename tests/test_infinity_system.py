"""Migration 0004 adds Infinity to the catalogue: Sectorials grouped by army.

Run: PYTHONPATH=. python tests/test_infinity_system.py
"""
import importlib.util
import os
import pathlib
import sys
import tempfile

_DB = pathlib.Path(tempfile.mkdtemp()) / "infinity.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"

from sqlmodel import Session, SQLModel, select  # noqa: E402

import database  # noqa: E402
from models import SystemConfig  # noqa: E402
from pairings_engine import _faction_group_index  # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAILURES.append(label)


path = pathlib.Path(__file__).resolve().parent.parent / "migrations" / "0004_infinity_system.py"
spec = importlib.util.spec_from_file_location("m0004", path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

SQLModel.metadata.create_all(database.engine)
with database.engine.begin() as conn:
    m.up(conn)
    m.up(conn)  # a re-run adds nothing
    check("verify passes", m.verify(conn) == [], m.verify(conn))

with Session(database.engine) as s:
    rows = s.exec(select(SystemConfig).where(SystemConfig.slug == "infinity")).all()
    check("exactly one row", len(rows) == 1, len(rows))
    row = rows[0]
    check("47 factions", len(row.faction_list) == 47, len(row.faction_list))
    check("no duplicate factions", len(set(row.faction_list)) == len(row.faction_list))
    check("11 armies", len(row.faction_groups) == 11, len(row.faction_groups))
    check("default 300 points", (row.default_points, row.max_points) == (300, 300))
    idx = _faction_group_index(row)
    check("a Sectorial sits in its army", idx.get("kestrel colonial force (kcf)") == "PanOceania", idx.get("kestrel colonial force (kcf)"))
    check("vanilla and Sectorial share an army",
          idx.get("yu jing (vyj)") == idx.get("white banner (wb)") == "Yu Jing")

    # A platform admin's later edit survives a re-run.
    row.max_points = 400
    s.add(row)
    s.commit()
with database.engine.begin() as conn:
    m.up(conn)
with Session(database.engine) as s:
    row = s.exec(select(SystemConfig).where(SystemConfig.slug == "infinity")).one()
    check("re-run keeps admin edits", row.max_points == 400, row.max_points)

if FAILURES:
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1)
print("\nAll passed.")

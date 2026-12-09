"""A system's own signup checkboxes: Infinity's "Prefer a no team-ops game".

Block 1 is the one that matters: a system with no checkboxes pairs exactly as
before, because that is every system but one. The rest: a tick is stored only
when the system offers it, a club's list replaces the catalogue's, a mismatch
costs the club's weight and never stops a game, and the weight is saved.

Run: PYTHONPATH=. python tests/test_signup_flags.py
"""
import os
import pathlib
import sys
import tempfile

_DB = pathlib.Path(tempfile.mkdtemp()) / "flags.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
os.environ["SESSION_SECRET"] = "localtestsecret"

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, SQLModel, select  # noqa: E402

import auth  # noqa: E402
import database  # noqa: E402
import signup_flags  # noqa: E402
import signups  # noqa: E402
from main import app  # noqa: E402
from models import Club, ClubSystem, PairingConfig, Player, Signup, SystemConfig, User  # noqa: E402
from pairings_engine import generate  # noqa: E402

FAILURES = []


def check(label, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAILURES.append(label)


INF = "Infinity"
WEEK = "14/12/2026"
FLAG = [{"key": "no_team_ops", "label": "Prefer a no team-ops game"}]
NAMES = ["Ann", "Bob", "Cat", "Dan"]

signups._post_webhook = lambda *a, **k: None

SQLModel.metadata.create_all(database.engine)
with Session(database.engine) as db:
    db.add(Club(id=1, name="Infinity Club", slug="inf", active=True))
    db.add(SystemConfig(id=1, name=INF, slug="infinity", legacy_system_name=INF, active=True,
                        uses_points=True, default_points=300, max_points=300,
                        vibe_options=["Casual"], default_vibe="Casual"))
    db.add(ClubSystem(id=1, club_id=1, system_id=1, enabled=True,
                      session_day="Monday", session_cadence="weekly"))
    db.add(User(id=1, discord_id="admin", discord_name="Admin", club_id=1,
                home_club_id=1, is_super_admin=True))
    for i, name in enumerate(NAMES, start=1):
        db.add(User(id=i + 1, discord_id=f"d{i}", discord_name=name, club_id=1, home_club_id=1))
        db.add(Player(id=i, name=name, club_id=1, user_id=i + 1, active=True))
    db.commit()


def client_for(user_id):
    c = TestClient(app)
    c.cookies.set("cta_session", auth._make_session_cookie(user_id))
    return c


ADMIN = client_for(1)


def set_catalogue_flags(flags):
    with Session(database.engine) as db:
        sc = db.get(SystemConfig, 1)
        sc.signup_flags = flags
        db.add(sc)
        db.commit()


def sign_up(name, flags):
    r = client_for(NAMES.index(name) + 2).post(
        "/signups", json={"system": INF, "week": WEEK, "faction": f"{name}'s army", "flags": flags})
    assert r.status_code == 200, r.text


def stored(name):
    with Session(database.engine) as db:
        return db.exec(select(Signup).where(Signup.player_name == name)).one().flags


def pairs():
    with Session(database.engine) as db:
        rows = generate(db, WEEK, INF, persist=False, club_id=1)
    return {frozenset(x for x in (r.get("a_name"), r.get("b_name")) if x) for r in rows}


def clear():
    with Session(database.engine) as db:
        for s in db.exec(select(Signup)).all():
            db.delete(s)
        db.commit()


print("\n1. Without checkboxes nothing changes")
check("a system with none scores 0", signup_flags.mismatch_score(
    Signup(flags=["no_team_ops"]), Signup(), SystemConfig(), PairingConfig()) == 0)
sign_up("Ann", ["no_team_ops"])
check("a tick the system doesn't offer isn't stored", stored("Ann") is None, stored("Ann"))
check("/systems lists no checkboxes",
      client_for(2).get("/systems?club=inf").json()[0]["signup_flags"] == [])
clear()

print("\n2. Offered by the catalogue")
set_catalogue_flags(FLAG)
check("/systems lists it",
      client_for(2).get("/systems?club=inf").json()[0]["signup_flags"] == FLAG)
sign_up("Ann", ["no_team_ops", "made_up"])
sign_up("Bob", [])
check("a tick is stored, an unknown key dropped", stored("Ann") == ["no_team_ops"], stored("Ann"))
check("no tick stores nothing", stored("Bob") is None, stored("Bob"))

print("\n3. The matcher keeps ticked with ticked, but never refuses a game")
sign_up("Cat", ["no_team_ops"])
sign_up("Dan", [])
check("Ann plays Cat, Bob plays Dan",
      pairs() == {frozenset({"Ann", "Cat"}), frozenset({"Bob", "Dan"})}, pairs())
clear()
sign_up("Ann", ["no_team_ops"])
sign_up("Bob", [])
check("with nobody else ticked, Ann still gets a game",
      pairs() == {frozenset({"Ann", "Bob"})}, pairs())
clear()

print("\n4. The club's weight")
r = ADMIN.get(f"/admin/pairing-config?system={INF}")
check("the slider starts at the default",
      r.json()["flag_weights"] == {"no_team_ops": signup_flags.DEFAULT_WEIGHT}, r.json())
r = ADMIN.post("/admin/pairing-config", json={"system": INF, "flag_weights": {"no_team_ops": 7}})
check("a weight saves", r.status_code == 200 and r.json()["flag_weights"] == {"no_team_ops": 7.0}, r.text)
r = ADMIN.post("/admin/pairing-config", json={"system": INF})
check("a save without it keeps it",
      ADMIN.get(f"/admin/pairing-config?system={INF}").json()["flag_weights"] == {"no_team_ops": 7.0})

print("\n5. A club's own list replaces the catalogue's")
r = ADMIN.post("/admin/club-systems", json={
    "system_id": 1, "enabled": True, "session_day": "Monday", "session_cadence": "weekly",
    "overrides": {"signup_flags": [{"label": "Happy to play Raid size"}]},
})
check("the club's list saves", r.status_code == 200, r.text)
got = client_for(2).get("/systems?club=inf").json()[0]["signup_flags"]
check("and is what players see", got == [{"key": "happy_to_play_raid_size", "label": "Happy to play Raid size"}], got)
r = ADMIN.post("/admin/club-systems", json={
    "system_id": 1, "enabled": True, "session_day": "Monday", "session_cadence": "weekly",
    "overrides": {"signup_flags": None},
})
check("clearing it goes back to the catalogue's",
      client_for(2).get("/systems?club=inf").json()[0]["signup_flags"] == FLAG)

print("\n6. Admins see and set ticks")
sign_up("Ann", ["no_team_ops"])
rows = ADMIN.get(f"/admin/signups?system={INF}&week={WEEK}").json()
check("the signup list shows them", rows["signups"][0]["flags"] == ["no_team_ops"], rows)
check("and the editor knows the checkboxes", rows["config"]["signup_flags"] == FLAG, rows["config"])
sid = rows["signups"][0]["id"]
ADMIN.patch(f"/admin/signups/{sid}", json={"flags": []})
check("an admin can untick", stored("Ann") is None, stored("Ann"))

print("\n7. Authoring rules")
check("labels make keys", signup_flags.clean([{"label": "Prefer a no team-ops game"}])
      == [{"key": "prefer_a_no_team_ops_game", "label": "Prefer a no team-ops game"}])
check("a key survives a renamed label",
      signup_flags.clean([{"key": "no_team_ops", "label": "No team-ops please"}])[0]["key"] == "no_team_ops")
check("empty is None", signup_flags.clean([]) is None)

if FAILURES:
    print(f"\n{len(FAILURES)} failure(s)")
    sys.exit(1)
print("\nAll passed.")

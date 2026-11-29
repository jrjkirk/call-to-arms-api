"""Add Infinity (Corvus Belli) to the systems catalogue.

The same row the platform admin's system form writes, as a migration so it
ships with a deploy rather than being typed into the live admin page. A club
asked for it on 2026-11-29.

Each Sectorial (and each army's generic "vanilla" list) is a faction, grouped
under its army. The matcher then does what the club asked without any new
code: the mirror weight keeps two players of the same Sectorial apart, and the
faction-category weight prefers opponents from another army. Both are soft,
so a same-army game still happens when nothing else fits.

Points run 150 (Beginner) to 300 (Standard, the default) in steps of 50. SWC is
always points / 50 and isn't asked for.

Inserts only if no system has the slug or name already, so a platform admin's
later edits are never overwritten by a re-run.
"""
from sqlalchemy import select

from models import SystemConfig

ARMIES = [
    ("PanOceania", [
        "PanOceania (vPanO)",
        "Kestrel Colonial Force (KCF)",
        "Military Orders (MO)",
        "Svalarheima's Winter Force (SWF)",
        "Neoterran Capitaline Army (NCA)",
        "Shock Army of Acontecimento (SAA)",
        "Varuna Immediate Reaction Division (VIRD)",
    ]),
    ("Yu Jing", [
        "Yu Jing (vYJ)",
        "Invincible Army (IA)",
        "Imperial Service (ISS)",
        "White Banner (WB)",
    ]),
    ("Ariadna", [
        "Ariadna (vAriadna)",
        "Kosmoflot",
        "Tartary Army Korps (TAK)",
        "USAriadna Ranger Force (USARF)",
        "Caledonian Highlander Army (CHA)",
        "Force de Réponse Rapide Merovingienne (FRRM)",
    ]),
    ("Haqqislam", [
        "Haqqislam (vHaq)",
        "Hassassin Bahram",
        "Ramah Task Force (RTF)",
        "Qapu Khalqi (QK)",
    ]),
    ("Nomads", [
        "Nomads (vNomad)",
        "Jurisdictional Command of Corregidor (CJC)",
        "Jurisdictional Command of Bakunin (BJC)",
        "Jurisdictional Command of Tunguska (TJC)",
    ]),
    ("Combined Army", [
        "Combined Army (vCA)",
        "Next Wave (NW)",
        "Morat Aggression Force (MAF)",
        "Shasvastii Expeditionary Force (SEF)",
        "Onyx Contact Force (OCF)",
    ]),
    ("ALEPH", [
        "ALEPH (vAleph)",
        "Steel Phalanx (SP)",
        "Operations Subsection of the SSS (OSS)",
    ]),
    ("O-12", [
        "O-12 (vO12)",
        "Starmada",
        "Torchlight Brigade",
    ]),
    ("Japanese Secessionist Army", [
        "Japanese Secessionist Army (vJSA)",
        "Ōban",
        "Shindenbutai",
    ]),
    ("Non-Aligned Armies", [
        "Druze Bayram Security",
        "Ikari Company",
        "StarCo (Free Company of the Star)",
        "Dashat Company",
        "White Company",
        "Foreign Company",
        "Spiral Corps",
    ]),
    ("Tohaa", [
        "Tohaa",
    ]),
]

ROW = dict(
    name="Infinity",
    slug="infinity",
    legacy_system_name="Infinity",
    uses_points=True,
    default_points=300,
    max_points=300,
    vibe_options=["Casual", "Competitive", "Intro"],
    default_vibe="Casual",
    uses_scenarios=False,
    allows_demo=True,
    has_intro_prepass=False,
    uses_standby=True,
    has_league=False,
    recent_weeks=3,
    extended_weeks=6,
    faction_list=[f for _, factions in ARMIES for f in factions],
    faction_groups=[{"label": army, "factions": factions} for army, factions in ARMIES],
    icon_folder="INFINITY",
    faction_order="custom",
    active=True,
)

systems = SystemConfig.__table__


def up(conn):
    taken = conn.execute(
        select(systems.c.id).where(
            (systems.c.slug == ROW["slug"]) | (systems.c.legacy_system_name == ROW["legacy_system_name"])
        )
    ).first()
    if taken is None:
        conn.execute(systems.insert().values(**ROW))


def verify(conn):
    row = conn.execute(
        select(systems.c.faction_list, systems.c.faction_groups).where(systems.c.slug == "infinity")
    ).first()
    if row is None:
        return ["no system with slug 'infinity'"]
    grouped = [f for g in row.faction_groups or [] for f in g["factions"]]
    if sorted(grouped) != sorted(row.faction_list or []):
        return ["infinity: faction_groups don't cover faction_list exactly"]
    return []

"""Pairing generation engine — faithful port of the original Streamlit matcher.

_pair_dist returns (format_pen, last_opp_pen, block_pen, intro_pen,
weighted_score). format_pen bars a pairing across an exclusive vibe.
last_opp_pen and block_pen remain hard, unconfigurable top-priority filters
(admin blocks / "don't repeat last week's opponent" are safety rules, not
taste). intro_pen sits below all three and above every soft factor: a player
who asked to be taught takes a teacher if any legal one is free, and falls
through to the ordinary factors if none is. The soft factors (mirror faction,
same faction category, rematch history, vibe, experience, eta, scenario,
points) are combined into weighted_score using per-(club,system) weights from
PairingConfig (see models.py) — admin-configurable via sliders in the web UI.
Do NOT reorder or change how last_opp_pen/block_pen dominate — that ordering
is still load-bearing.
T&T / 3-way grouping intentionally removed (club never uses it).
Odd numbers produce a single BYE. If anyone ticked standby (standby_ok), one of
them takes it, chosen before matching; otherwise it falls to the greedy fallback.
standby_ok=True players also sort later in the candidate list.
Players who received a BYE in their most recent session get an extra pass to find
any available partner before being assigned a consecutive BYE.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from fastapi import HTTPException
from sqlmodel import Session

from sqlmodel import select

from database import scoped
from models import Pairing, PairingBlock, PairingConfig, Signup, SystemConfig
from systems import resolved_faction_groups
import signup_flags
import vibes
from signups import _effective_vibe_specs, _get_system_config
from system_overrides import effective_system


def _get_pairing_config(session: Session, club_id: int, system_id: int) -> PairingConfig:
    """This (club, system) pairing's weighting config, or an unsaved defaults
    instance (approximates the original lexicographic priority order)."""
    cfg = session.exec(
        select(PairingConfig).where(
            PairingConfig.club_id == club_id, PairingConfig.system_id == system_id
        )
    ).first()
    return cfg or PairingConfig(club_id=club_id, system_id=system_id)


def _normalize_name(n: str) -> str:
    return " ".join(n.strip().split())


def build_match_preference(su: Signup) -> tuple:
    v = (su.vibe or "").strip().lower()
    vibe_w = 0 if v.startswith("casual") else 1

    # "Experienced" is the current name for the middle tier; "Some" is its
    # retired name, still on ~287 historical signups. Both map to 1.
    #
    # This is a CORRECTION, not a change of behaviour. "experienced" was
    # previously mapped to 2 — the Veteran weight — so when the middle tier was
    # renamed, every mid-tier player would silently have started being matched
    # as a veteran. 1 is where "Some" has always sat, so pairings come out as
    # they did before the rename.
    exp_map = {"new": 0, "some": 1, "experienced": 1, "veteran": 2}
    exp_w = 1
    exp_str = (su.experience or "").lower()
    for k, val in exp_map.items():
        if k in exp_str:
            exp_w = val
            break

    pts_bucket = int(round((su.points or 0) / 250.0))
    return (vibe_w, exp_w, pts_bucket)


def previous_pairs_recent(
    session: Session, system: str, current_week: str, max_weeks: int, club_id: int,
    exclude_week: Optional[str] = None,
) -> set:
    """Set of {name, name} pairs played within `max_weeks` of current_week.

    exclude_week omits a specific week entirely — used by the post-hoc quality
    summary to avoid counting the week's own freshly-made pairings as
    "rematches" of themselves. The matcher itself passes no exclusion (during
    generation the current week's pairings don't exist yet), so its behaviour
    is unchanged."""
    try:
        current_dt = datetime.strptime(current_week, "%d/%m/%Y")
    except ValueError:
        return set()

    pairings = session.exec(
        scoped(Pairing, club_id)
        .where(Pairing.system == system)
        .where(Pairing.b_signup_id.isnot(None))
    ).all()

    if not pairings:
        return set()

    signup_ids = {p.a_signup_id for p in pairings} | {
        p.b_signup_id for p in pairings if p.b_signup_id
    }
    rows = session.exec(scoped(Signup, club_id).where(Signup.id.in_(signup_ids))).all()
    signups_by_id = {s.id: s for s in rows}

    result: set = set()
    for pr in pairings:
        if exclude_week is not None and pr.week == exclude_week:
            continue
        try:
            pr_week_dt = datetime.strptime(pr.week, "%d/%m/%Y")
        except ValueError:
            continue
        if abs((current_dt - pr_week_dt).days) // 7 > max_weeks:
            continue
        a_su = signups_by_id.get(pr.a_signup_id)
        b_su = signups_by_id.get(pr.b_signup_id) if pr.b_signup_id else None
        if not a_su or not b_su:
            continue
        a_name = _normalize_name(a_su.player_name).lower()
        b_name = _normalize_name(b_su.player_name).lower()
        if a_name == b_name:
            continue
        result.add(tuple(sorted([a_name, b_name])))
    return result


def previous_bye_player_ids(
    session: Session, system: str, current_week: str, club_id: int
) -> set[int]:
    """Players whose most recent session before `current_week` was a BYE.

    "Most recent session" is the player's own: the latest earlier week in
    which they had any pairing row, a game or a BYE. A player who sat out,
    stayed away for a month and came back would otherwise sit out twice in a
    row from where they are standing.

    Until 2026-09-15 this returned every player who had EVER had a BYE,
    including in weeks after `current_week`, which made the consecutive-BYE
    protection meaningless: half the club qualified.

    A week in which a player has both a BYE row and a game counts as a game.
    They played.
    """
    try:
        current_dt = datetime.strptime(current_week, "%d/%m/%Y")
    except ValueError:
        return set()

    pairings = session.exec(
        scoped(Pairing, club_id)
        .where(Pairing.system == system)
        .where(Pairing.week != current_week)
    ).all()

    if not pairings:
        return set()

    signup_ids = {p.a_signup_id for p in pairings} | {
        p.b_signup_id for p in pairings if p.b_signup_id
    }
    rows = session.exec(scoped(Signup, club_id).where(Signup.id.in_(signup_ids))).all()
    signups_by_id = {s.id: s for s in rows}

    # player_id -> (week of their latest earlier session, was it a BYE)
    latest: dict[int, tuple[datetime, bool]] = {}
    for pr in pairings:
        try:
            pr_week_dt = datetime.strptime(pr.week, "%d/%m/%Y")
        except ValueError:
            continue
        if pr_week_dt >= current_dt:
            continue
        is_bye = pr.b_signup_id is None
        for sid in (pr.a_signup_id, pr.b_signup_id):
            if sid is None:
                continue
            su = signups_by_id.get(sid)
            if su is None or su.player_id is None:
                continue
            seen = latest.get(su.player_id)
            if seen is None or pr_week_dt > seen[0]:
                latest[su.player_id] = (pr_week_dt, is_bye)
            elif pr_week_dt == seen[0] and not is_bye:
                latest[su.player_id] = (pr_week_dt, False)

    return {pid for pid, (_, was_bye) in latest.items() if was_bye}


def last_opponent_pairs(
    session: Session, system: str, current_week: str, club_id: int
) -> set:
    try:
        datetime.strptime(current_week, "%d/%m/%Y")
    except ValueError:
        return set()

    pairings = session.exec(
        scoped(Pairing, club_id)
        .where(Pairing.system == system)
        .where(Pairing.b_signup_id.isnot(None))
        .where(Pairing.week != current_week)
    ).all()

    if not pairings:
        return set()

    signup_ids = {p.a_signup_id for p in pairings} | {
        p.b_signup_id for p in pairings if p.b_signup_id
    }
    rows = session.exec(scoped(Signup, club_id).where(Signup.id.in_(signup_ids))).all()
    signups_by_id = {s.id: s for s in rows}

    # For each player_id, track their most-recent pairing's opponent
    player_latest: dict = {}

    for pr in pairings:
        try:
            pr_week_dt = datetime.strptime(pr.week, "%d/%m/%Y")
        except ValueError:
            continue

        a_su = signups_by_id.get(pr.a_signup_id)
        b_su = signups_by_id.get(pr.b_signup_id) if pr.b_signup_id else None
        if not a_su or not b_su:
            continue

        a_pid = a_su.player_id
        b_pid = b_su.player_id
        if a_pid is None or b_pid is None:
            continue

        if a_pid not in player_latest or pr_week_dt > player_latest[a_pid][0]:
            player_latest[a_pid] = (pr_week_dt, b_pid)
        if b_pid not in player_latest or pr_week_dt > player_latest[b_pid][0]:
            player_latest[b_pid] = (pr_week_dt, a_pid)

    result: set = set()
    for player_id, (_, opponent_id) in player_latest.items():
        result.add(tuple(sorted([player_id, opponent_id])))

    return result


@dataclass
class MatcherSignup:
    row: Signup
    key: str
    preference: tuple


# ---------------------------------------------------------------------------
# Distance sub-helpers
# ---------------------------------------------------------------------------

def _eta_minutes(eta: Optional[str]) -> Optional[int]:
    if not eta:
        return None
    try:
        h, m = eta.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return None


def _eta_bucket_diff(a: MatcherSignup, b: MatcherSignup) -> int:
    am = _eta_minutes(a.row.eta)
    bm = _eta_minutes(b.row.eta)
    if am is None or bm is None:
        return 1
    diff = abs(am - bm)
    if diff <= 30:
        return 0
    if diff <= 60:
        return 1
    return 2


def _scenario_diff(a: MatcherSignup, b: MatcherSignup, config: SystemConfig) -> int:
    """0 if both signups picked the same scenario (or neither uses scenarios),
    else 1. Fully catalogue-driven (config.uses_scenarios) — not TOW-specific
    despite the historical name this function used to have."""
    if not config.uses_scenarios:
        return 0
    a_sc = (a.row.scenario or "").strip()
    b_sc = (b.row.scenario or "").strip()
    if not a_sc or not b_sc:
        return 1
    return 0 if a_sc.lower() == b_sc.lower() else 1


def _mirror_flag(a: MatcherSignup, b: MatcherSignup) -> int:
    af = (a.row.faction or "").lower().strip()
    bf = (b.row.faction or "").lower().strip()
    return 1 if (af and bf and af == bf) else 0


def _intro_flag(a: MatcherSignup, b: MatcherSignup) -> int:
    """1 when someone asking for an intro game would not get a teacher.

    A "seeker" is a player whose vibe is Intro; a "teacher" is one who ticked
    "I can lead an intro game" (can_demo). The flag fires when either side is a
    seeker and the other cannot teach — which includes two seekers paired
    together, the case the whole feature exists to prevent, since neither of
    them can show the other the game.

    A seeker who can also teach satisfies the other's need, so can_demo is
    checked on its own rather than excluding seekers from the teacher side.

    This is a TIER in the distance tuple, not a weighted factor, because there
    was never a sensible middle setting. "How much would you like a newcomer to
    be taught" only has two answers, and a slider offering ninety-eight others
    is a question nobody can act on. As a tier the rule states itself: if a
    teacher is free and legal, the seeker gets one; if not, they are matched on
    everything else exactly as they would have been.

    It ranks BELOW format, last opponent and blocks, so a block still wins — the
    thing the old intro pre-pass got wrong. That pass ran before the matcher and
    scored (vibe, experience, points) distance alone, with `blocks` and
    `last_opp_pairs` not even in scope, so it would pair two players an admin
    had blocked while an equally close unblocked teacher sat free.
    """
    a_seeks = (a.row.vibe or "").strip().lower() == "intro"
    b_seeks = (b.row.vibe or "").strip().lower() == "intro"
    if not a_seeks and not b_seeks:
        return 0
    if a_seeks and not b.row.can_demo:
        return 1
    if b_seeks and not a.row.can_demo:
        return 1
    return 0


def _faction_group_index(config: SystemConfig) -> dict:
    """Lowercased faction name -> its category label, or {} for a flat system.

    Built once per generate/preview call rather than per candidate pair: this
    walks the whole faction list, and Middle Earth has ninety-five of them
    against a candidate loop that is quadratic in signups.

    Reads through resolved_faction_groups, the system's authored categories. A system with no categories yields {}, which makes
    _same_group_flag return 0 for every pair and leaves the weight inert.
    """
    groups = resolved_faction_groups(config) or []
    index: dict = {}
    for g in groups:
        label = (g or {}).get("label")
        for f in (g or {}).get("factions", []) or []:
            key = str(f).lower().strip()
            if key and label:
                # First category wins if a faction is listed twice. Authoring
                # validates against that, but Middle Earth's groups were copied
                # unchecked from its old code module, and a duplicate must not
                # have its answer decided by dictionary ordering.
                index.setdefault(key, label)
    return index


def _same_group_flag(a: MatcherSignup, b: MatcherSignup, group_of: dict) -> int:
    """1 when both armies sit in the same category (Good vs Good, Axis vs Axis).

    Zero whenever either faction is unset or unknown — a player who has not
    picked yet, or one carrying a historical faction name no longer in the
    list, must not be shoved around by a category nobody can see. Zero is the
    "no opinion" value here, exactly as it is for mirror.
    """
    if not group_of:
        return 0
    ag = group_of.get((a.row.faction or "").lower().strip())
    bg = group_of.get((b.row.faction or "").lower().strip())
    return 1 if (ag is not None and ag == bg) else 0


# Lowercased. Both spellings of the "happy with anything" vibe — see
# signups.OLD_VIBE_ALIASES.
_FLEXIBLE_VIBES = {"open", "either"}


def _vibe_distance_override(a: MatcherSignup, b: MatcherSignup, base: int) -> int:
    av = (a.row.vibe or "").lower().strip()
    bv = (b.row.vibe or "").lower().strip()
    if av == "intro" or bv == "intro":
        return base
    # "Open" was "Either" before 2026-08-28; historical signups still carry the
    # old string, and a flexible player must stay flexible in old weeks too.
    if av in _FLEXIBLE_VIBES or bv in _FLEXIBLE_VIBES:
        return 0
    return 0 if av == bv else 1


def _pair_dist(
    ms: MatcherSignup,
    other: MatcherSignup,
    system: str,
    seen_recent: set,
    seen_extended: set,
    blocks: set,
    last_opp_pairs: set,
    config: SystemConfig,
    pconfig: PairingConfig,
    vibe_specs: list = (),
    group_of: dict = None,
) -> tuple:
    # An exclusive vibe (a club-defined one like "Battle March") is a different
    # game, not a preference: a 1000pt list cannot play a 2000pt one. It ranks
    # ABOVE blocks and last-opponent because pairing across formats produces a
    # game nobody can actually play, where the others produce one that is merely
    # unwanted. Zero for every club that has not defined an exclusive vibe, so
    # this tuple sorts exactly as it did before for everyone else.
    format_pen = 1 if vibes.incompatible(ms.row.vibe, other.row.vibe, vibe_specs) else 0
    a_pid = ms.row.player_id
    b_pid = other.row.player_id
    last_opp_pen = (
        1
        if (a_pid is not None and b_pid is not None
            and tuple(sorted([a_pid, b_pid])) in last_opp_pairs)
        else 0
    )
    block_pen = (
        1
        if (
            a_pid is not None
            and b_pid is not None
            and tuple(sorted([a_pid, b_pid])) in blocks
        )
        else 0
    )
    mir = _mirror_flag(ms, other)
    same_group = _same_group_flag(ms, other, group_of or {})
    # A tier of its own below, not part of the score.
    intro_pen = _intro_flag(ms, other)

    pair_key = tuple(sorted([ms.key, other.key]))
    if pair_key in seen_recent:
        rematch_p = 2
    elif pair_key in seen_extended:
        rematch_p = 1
    else:
        rematch_p = 0

    dv = _vibe_distance_override(ms, other, abs(ms.preference[0] - other.preference[0]))
    de = abs(ms.preference[1] - other.preference[1])
    eta_b = _eta_bucket_diff(ms, other)
    scen_d = _scenario_diff(ms, other, config)
    dp = 0 if not config.uses_points else abs(ms.preference[2] - other.preference[2])

    score = (
        pconfig.weight_mirror * mir
        + pconfig.weight_faction_group * same_group
        + pconfig.weight_rematch * rematch_p
        + pconfig.weight_vibe * dv
        + pconfig.weight_experience * de
        + pconfig.weight_eta * eta_b
        + (pconfig.weight_scenario * scen_d if config.uses_scenarios else 0)
        + (pconfig.weight_points * dp if config.uses_points else 0)
        # The system's own checkboxes: 0 for a system without any.
        + signup_flags.mismatch_score(ms.row, other.row, config, pconfig)
    )

    return (format_pen, last_opp_pen, block_pen, intro_pen, score)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

@dataclass
class _MatchContext:
    """Everything the distance function needs besides the two players.

    Loaded in one place so that generate() and pick_waiting_partner() cannot
    judge the same two players differently.
    """
    config: object
    pconfig: PairingConfig
    vibe_specs: list
    group_of: dict
    seen_recent: set
    seen_extended: set
    blocks: set
    last_opp_pairs: set
    bye_player_ids: set


def _load_match_context(
    session: Session, week: str, system: str, club_id: int
) -> Optional[_MatchContext]:
    """The matcher's view of this club's system and history for `week`, or
    None if the system is not in the catalogue."""
    # Catalogue-driven behavior. The SystemConfig row is the single source of
    # truth for per-system rules (scenarios, points, intro pre-pass, history
    # windows); every real system has a catalogue row, so a missing one is an
    # error rather than a reason to fall back to hardcoded values.
    config: SystemConfig = _get_system_config(session, system)
    if config is None:
        return None
    # The system as THIS club runs it, not as the platform catalogue describes
    # it. An override that reaches the signup form but not the matcher is worse
    # than no override at all: a club that turns scenarios off would get a form
    # with no scenario field and a matcher still scoring scenario agreement
    # between two blank values. EffectiveSystem proxies everything it does not
    # override, so config.id / config.recent_weeks / config.uses_scenarios
    # below are unchanged for every club that has customised nothing.
    config = effective_system(session, club_id, config)
    pconfig: PairingConfig = _get_pairing_config(session, club_id, config.id)
    # How this club's vibes behave. Empty for a club that has only ever used the
    # canonical five, in which case nothing below changes.
    vibe_specs = _effective_vibe_specs(session, club_id, config)
    # Faction categories, for the "don't put Good against Good" nudge. Empty
    # dict for every flat-list system, which is most of them.
    group_of = _faction_group_index(config)

    # Recent / extended play history windows. Per-club PairingConfig
    # override wins when set; otherwise the platform SystemConfig default.
    recent_w = pconfig.recent_weeks if pconfig.recent_weeks is not None else config.recent_weeks
    extended_w = pconfig.extended_weeks if pconfig.extended_weeks is not None else config.extended_weeks

    # The week being paired is excluded from its own history. Generate deletes
    # this week's generated rows before it runs, but Preview does not, so
    # without the exclusion a preview taken after generating treated the
    # week's own games as rematches and showed different pairings from the
    # ones Generate would make. Prearranged rows are the only ones that survive
    # into Generate, and their players are not in the pool, so this changes
    # nothing Generate does.
    seen_recent = previous_pairs_recent(session, system, week, recent_w, club_id, exclude_week=week)
    seen_extended = previous_pairs_recent(session, system, week, extended_w, club_id, exclude_week=week)

    # Blocks
    #
    # A block is club-wide (system_id NULL) or belongs to one system. Both are
    # hard filters and behave identically once loaded; the only question is
    # whether this run should see it at all.
    #
    # Written as a filter on rows already fetched rather than in the query so
    # that a club that has never scoped a block builds the exact same `blocks`
    # set it always did — the property that made this safe to add to a frozen
    # engine. Blocks are per club and few; there is nothing to gain by pushing
    # it into SQL.
    block_rows = session.exec(scoped(PairingBlock, club_id)).all()
    blocks: set = {
        tuple(sorted([b.player_a_id, b.player_b_id]))
        for b in block_rows
        if b.system_id is None or b.system_id == config.id
    }

    last_opp_pairs = last_opponent_pairs(session, system, week, club_id)
    bye_player_ids = previous_bye_player_ids(session, system, week, club_id)

    return _MatchContext(
        config=config,
        pconfig=pconfig,
        vibe_specs=vibe_specs,
        group_of=group_of,
        seen_recent=seen_recent,
        seen_extended=seen_extended,
        blocks=blocks,
        last_opp_pairs=last_opp_pairs,
        bye_player_ids=bye_player_ids,
    )


def generate(
    session: Session,
    week: str,
    system: str,
    allow_repeats_when_needed: bool = True,
    *,
    persist: bool,
    club_id: int,
) -> list:
    """Generate pairings.

    persist=True  → writes Pairing rows, commits, returns list[Pairing].
    persist=False → dry run, returns list[dict] with no DB writes.
    """
    ctx = _load_match_context(session, week, system, club_id)
    if ctx is None:
        raise HTTPException(status_code=422, detail=f"System not in catalogue: {system}")
    config = ctx.config
    pconfig = ctx.pconfig
    vibe_specs = ctx.vibe_specs
    group_of = ctx.group_of
    seen_recent = ctx.seen_recent
    seen_extended = ctx.seen_extended
    blocks = ctx.blocks
    last_opp_pairs = ctx.last_opp_pairs
    bye_player_ids = ctx.bye_player_ids

    # 1. Prearranged signup ids — excluded from matching pool
    prearranged_rows = session.exec(
        scoped(Pairing, club_id)
        .where(Pairing.week == week)
        .where(Pairing.system == system)
        .where(Pairing.prearranged == True)
    ).all()
    prearranged_ids: set[int] = set()
    for pr in prearranged_rows:
        prearranged_ids.add(pr.a_signup_id)
        if pr.b_signup_id:
            prearranged_ids.add(pr.b_signup_id)

    # 2. Load signups, filter prearranged, de-dupe to latest-by-normalized-lower-name
    all_signups = session.exec(
        scoped(Signup, club_id)
        .where(Signup.week == week)
        .where(Signup.system == system)
        .order_by(Signup.created_at)
    ).all()

    filtered = [s for s in all_signups if s.id not in prearranged_ids]

    seen_names: dict[str, Signup] = {}
    for su in filtered:
        key = _normalize_name(su.player_name).lower()
        seen_names[key] = su  # later entry = higher created_at (ascending order)

    if not seen_names:
        return []

    candidates: list[MatcherSignup] = [
        MatcherSignup(row=su, key=k, preference=build_match_preference(su))
        for k, su in seen_names.items()
    ]

    # 3. Intro games are matched by WEIGHT now, not by a pre-pass.
    #
    # There used to be a sweep here: anyone whose vibe was "Intro" was paired
    # with the nearest player who had ticked "I can lead an intro game", both
    # were dropped from the pool, and everything below never saw them. It
    # scored on (vibe, experience, points) distance and nothing else — blocks
    # and last_opp_pairs were not in scope — so it would pair two players an
    # admin had explicitly blocked while an equally close unblocked teacher
    # sat free.
    #
    # _pair_dist carries it instead, as a tier below blocks and above every
    # soft factor: a seeker takes a teacher whenever a legal one is free, and
    # falls through to the ordinary factors when none is. Blocks, last week's
    # opponent and exclusive vibes therefore apply to an intro game as they do
    # to any other, which is what the pre-pass got wrong.
    #
    # A tier rather than a weight because there is no sensible middle setting:
    # the answer to "should a newcomer be taught" is yes or no, and a slider
    # offering ninety-eight positions between them is a question nobody can
    # act on.
    #
    # config.has_intro_prepass is deliberately no longer read. Intro matching
    # follows what the signup form actually offers (the Intro vibe and the
    # teach checkbox), so a third flag could no longer disagree with them.

    # 4. Sort candidates, intro seekers first
    #
    # The order is load-bearing, because the matching below is greedy: each
    # candidate in turn takes the best partner still free, so whoever is
    # considered first gets first pick.
    #
    # A player asking for an intro game has to be near the front or the weight
    # cannot help them. Their vibe is not "Casual", so build_match_preference
    # gives them a 1 where everyone else has a 0 and they sorted LAST — by
    # which point every teacher in the room has already been taken by someone
    # who did not need one. That is the real thing the old pre-pass was working
    # around, and dropping it without this line would have quietly made intro
    # games worse rather than better.
    #
    # It is only an ORDER. Every pairing an intro seeker makes still goes
    # through _pair_dist, so blocks, last week's opponent and exclusive vibes
    # apply to them exactly as they do to everyone else — which is the part the
    # pre-pass got wrong.
    #
    # Standby players sort to the BACK. From 2026-07-05 until 2026-09-15 this
    # read `0 if standby_ok else 1`, which put them at the front: they got first
    # pick of partners and were never the one left over, so the BYE went to
    # someone who had not offered to sit out. The BYE itself is now chosen
    # explicitly in step 6; the back of the list is where a player stranded by
    # play history ends up, and that should be a volunteer too.
    candidates.sort(
        key=lambda ms: (
            0 if (ms.row.vibe or "").strip().lower() == "intro" else 1,
            1 if ms.row.standby_ok else 0,
            ms.preference,
            ms.key,
        )
    )

    # 5. Play history, blocks and previous BYEs came from _load_match_context.
    def has_played(x: MatcherSignup, y: MatcherSignup) -> bool:
        return tuple(sorted([x.key, y.key])) in seen_recent

    # 6. Who sits out, when someone has to
    #
    # An odd pool means one BYE. If anyone ticked standby, that BYE is theirs:
    # the volunteer is taken out of the pool before matching, so nobody can
    # pick them as a partner and the rest pair off evenly. Sorting alone cannot
    # promise this, because greedy matching lets any earlier player choose a
    # volunteer as their best partner and leave a non-volunteer over.
    #
    # With several volunteers: one who did not sit out last session first, then
    # whoever signed up LAST, so sitting out goes against the latest arrival.
    standby_bye: Optional[MatcherSignup] = None
    if len(candidates) % 2 == 1:
        volunteers = [ms for ms in candidates if ms.row.standby_ok]
        if volunteers:
            standby_bye = max(
                volunteers,
                key=lambda ms: (
                    ms.row.player_id not in bye_player_ids,
                    ms.row.created_at or datetime.min,
                    ms.row.id or 0,
                ),
            )
            candidates = [ms for ms in candidates if ms is not standby_bye]

    # 7. Greedy matching
    def best_partner(ms: MatcherSignup, pool: list) -> Optional[MatcherSignup]:
        best_j: Optional[int] = None
        best_dist: Optional[tuple] = None

        # First pass: skip recent repeats and hard-block last opponents
        for j in range(len(pool)):
            other = pool[j]
            if (ms.row.player_id is not None
                    and other.row.player_id is not None
                    and tuple(sorted([ms.row.player_id, other.row.player_id]))
                        in last_opp_pairs):
                continue
            if has_played(ms, other):
                continue
            d = _pair_dist(ms, other, system, seen_recent, seen_extended, blocks,
                           last_opp_pairs, config, pconfig, vibe_specs, group_of)
            if best_dist is None or d < best_dist:
                best_dist = d
                best_j = j
                if d == (0, 0, 0):
                    break

        # Second pass: lift recent-repeat and last-opponent constraints.
        # Runs if allow_repeats_when_needed=True OR the player had a BYE
        # last session (avoid consecutive BYEs where any alternative exists).
        if best_j is None and (allow_repeats_when_needed or ms.row.player_id in bye_player_ids):
            for j in range(len(pool)):
                other = pool[j]
                d = _pair_dist(ms, other, system, seen_recent, seen_extended, blocks,
                           last_opp_pairs, config, pconfig, vibe_specs, group_of)
                if best_dist is None or d < best_dist:
                    best_dist = d
                    best_j = j
                    if d == (0, 0, 0):
                        break

        return pool[best_j] if best_j is not None else None

    used: set[str] = set()
    matches: list[tuple[MatcherSignup, Optional[MatcherSignup]]] = []

    for i, ms in enumerate(candidates):
        if ms.key in used:
            continue
        other = best_partner(ms, [o for o in candidates[i + 1:] if o.key not in used])
        used.add(ms.key)
        if other is not None:
            used.add(other.key)
        matches.append((ms, other))

    if standby_bye is not None:
        # Someone play history left without a legal partner (possible only when
        # allow_repeats_when_needed is False) can still have the volunteer,
        # rather than both of them sitting out.
        for n, (ms, other) in enumerate(matches):
            if other is None and best_partner(ms, [standby_bye]) is not None:
                matches[n] = (ms, standby_bye)
                break
        else:
            matches.append((standby_bye, None))

    # 8. No BYE two sessions running, where any alternative exists
    #
    # The BYE the greedy fallback hands out is simply whoever is left over, and
    # nothing stopped that being the player who sat out last time. Until
    # 2026-09-15 the only protection was a second pass that already ran for
    # everyone, so in practice there was none.
    #
    # A player left over who sat out last session swaps into an existing game
    # instead, and the player they replace takes the BYE. The swap is only made
    # if the new game is no worse than the old one on the hard tiers (format,
    # last opponent, block, intro), so it never buys a BYE fix with a blocked
    # pairing or a newcomer losing their teacher. Among the swaps allowed, the
    # closest new game wins. A volunteer on standby is never swapped out of
    # their BYE: they asked for it.
    def dist(x: MatcherSignup, y: MatcherSignup) -> tuple:
        return _pair_dist(x, y, system, seen_recent, seen_extended, blocks,
                          last_opp_pairs, config, pconfig, vibe_specs, group_of)

    def sat_out_last_time(x: MatcherSignup) -> bool:
        return x.row.player_id is not None and x.row.player_id in bye_player_ids

    for n in range(len(matches)):
        sitter, partner = matches[n]
        if partner is not None or sitter.row.standby_ok or not sat_out_last_time(sitter):
            continue
        best = None
        for g, (x, y) in enumerate(matches):
            if y is None:
                continue
            for stays, leaves in ((x, y), (y, x)):
                if sat_out_last_time(leaves):
                    continue
                new_d = dist(sitter, stays)
                if new_d[:4] > dist(x, y)[:4]:
                    continue
                if best is None or new_d < best[0]:
                    best = (new_d, g, stays, leaves)
        if best is not None:
            _, g, stays, leaves = best
            matches[g] = (stays, sitter)
            matches[n] = (leaves, None)

    out: list = []
    for ms, other in matches:
        if other is not None:
            if persist:
                p = Pairing(
                    week=week, system=system,
                    a_signup_id=ms.row.id,
                    b_signup_id=other.row.id,
                    status="pending",
                    a_faction=ms.row.faction,
                    b_faction=other.row.faction,
                    club_id=club_id,
                )
                session.add(p)
                session.flush()
                out.append(p)
            else:
                out.append({
                    "a_signup_id": ms.row.id,
                    "a_name": ms.row.player_name,
                    "a_faction": ms.row.faction,
                    "b_signup_id": other.row.id,
                    "b_name": other.row.player_name,
                    "b_faction": other.row.faction,
                })
        else:
            # BYE
            if persist:
                p = Pairing(
                    week=week, system=system,
                    a_signup_id=ms.row.id,
                    b_signup_id=None,
                    status="pending",
                    a_faction=ms.row.faction,
                    b_faction=None,
                    club_id=club_id,
                )
                session.add(p)
                session.flush()
                out.append(p)
            else:
                out.append({
                    "a_signup_id": ms.row.id,
                    "a_name": ms.row.player_name,
                    "a_faction": ms.row.faction,
                    "b_signup_id": None,
                    "b_name": None,
                    "b_faction": None,
                })

    if persist:
        session.commit()

    return out


def pick_waiting_partner(
    session: Session,
    week: str,
    system: str,
    club_id: int,
    signup: Signup,
    waiting: list,
) -> Optional[Signup]:
    """Which player already sitting out on a BYE should play `signup`, or None.

    Used once pairings exist, when someone arrives without a game: a late
    signup, or a player whose opponent has just dropped. Pairing them with a
    player already waiting turns two BYEs into one game rather than leaving
    two people sitting out side by side.

    Judged by the same distance function as generate(), over the same history,
    so the choice is the one the matcher would make. Two things rule a player
    out entirely rather than just ranking them lower, because an automatic
    change nobody reviewed must not produce a game an admin would have
    refused: an exclusive-vibe mismatch (a game nobody can play) and an admin
    block. Guests are never paired automatically on either side, since a guest
    came as someone's +1 and may not stay without them.
    """
    if signup.player_id is None:
        return None
    ctx = _load_match_context(session, week, system, club_id)
    if ctx is None:
        return None

    def as_matcher(su: Signup) -> MatcherSignup:
        return MatcherSignup(
            row=su,
            key=_normalize_name(su.player_name).lower(),
            preference=build_match_preference(su),
        )

    me = as_matcher(signup)
    best: Optional[tuple] = None
    for su in waiting:
        if su.player_id is None or su.player_id == signup.player_id or su.id == signup.id:
            continue
        other = as_matcher(su)
        if other.key == me.key:
            continue
        d = _pair_dist(me, other, system, ctx.seen_recent, ctx.seen_extended, ctx.blocks,
                       ctx.last_opp_pairs, ctx.config, ctx.pconfig, ctx.vibe_specs, ctx.group_of)
        format_pen, _, block_pen = d[0], d[1], d[2]
        if format_pen or block_pen:
            continue
        if best is None or d < best[0]:
            best = (d, su)
    return best[1] if best is not None else None


def summarize_pairings(
    session: Session,
    system: str,
    week: str,
    club_id: int,
    pairs: list[tuple[int, Optional[int]]],
) -> dict:
    """At-a-glance quality read-out for a set of proposed/generated pairings —
    how many games, BYEs, rematches (same two players paired inside the recent
    history window), mirror matchups (same faction), the widest arrival-time
    gap, and how many pairs have mismatched vibes. Recomputed from the output
    pairs + existing history helpers; does not touch the matcher itself."""
    config = _get_system_config(session, system)
    pconfig = _get_pairing_config(session, club_id, config.id) if config else None
    recent_w = (pconfig.recent_weeks if pconfig and pconfig.recent_weeks is not None
                else (config.recent_weeks if config else 3))

    # Exclude the week being summarised so its own pairings aren't counted as
    # rematches of themselves.
    seen_recent = previous_pairs_recent(session, system, week, recent_w, club_id, exclude_week=week)

    ids = {a for a, _ in pairs} | {b for _, b in pairs if b is not None}
    rows = session.exec(scoped(Signup, club_id).where(Signup.id.in_(ids))).all() if ids else []
    su_by_id = {s.id: s for s in rows}

    games = byes = rematches = mirrors = vibe_mismatches = 0
    widest_eta_gap = 0

    for a_id, b_id in pairs:
        if b_id is None:
            byes += 1
            continue
        games += 1
        a = su_by_id.get(a_id)
        b = su_by_id.get(b_id)
        if a is None or b is None:
            continue

        a_key = _normalize_name(a.player_name).lower()
        b_key = _normalize_name(b.player_name).lower()
        if tuple(sorted([a_key, b_key])) in seen_recent:
            rematches += 1

        af = (a.faction or "").strip().lower()
        bf = (b.faction or "").strip().lower()
        if af and bf and af == bf:
            mirrors += 1

        am, bm = _eta_minutes(a.eta), _eta_minutes(b.eta)
        if am is not None and bm is not None:
            widest_eta_gap = max(widest_eta_gap, abs(am - bm))

        av = (a.vibe or "").strip().lower()
        bv = (b.vibe or "").strip().lower()
        if (av and bv and av != bv
                and not (_FLEXIBLE_VIBES & {av, bv}) and "intro" not in (av, bv)):
            vibe_mismatches += 1

    return {
        "games": games,
        "byes": byes,
        "rematches": rematches,
        "mirrors": mirrors,
        "widest_eta_gap_mins": widest_eta_gap,
        "vibe_mismatches": vibe_mismatches,
    }

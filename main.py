import os
import re
from datetime import date, datetime, timedelta
from typing import Optional
import httpx
from fastapi import FastAPI, Depends, Header, HTTPException, Response
import asyncio
from contextlib import asynccontextmanager

import scheduler
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, select, or_

from database import active_player_id_for, get_session, in_league_filter, resolve_request_club_id, scoped
from models import Club, ClubEvent, ClubRequest, ClubSystem, PlatformBanner, Player, LeagueResult, LeagueRating, Signup, Pairing, PublishState, UK_REGIONS, User, SystemConfig
import club_emails
from levels import levels_for_players, progress as level_progress
from week_logic import next_session_date, sessions_in_range
from observability import report_exception
from system_overrides import EffectiveSystem, effective_system
from systems import (
    resolved_faction_groups,
    resolved_factions,
    resolved_icon_folder,
)
from services import (
    compute_league_record,
    fetch_player_results,
    fetch_player_signups,
    signup_counts_per_system,
    faction_usage_per_system,
    build_elo_history,
    first_league_winner_id,
    compute_achievements,
    player_title_colors,
    player_titles,
    ACHIEVEMENT_DESCRIPTIONS,
)
from auth import (
    router as auth_router, require_user, current_user, active_club_id, public_club_id,
    requester_identity,
)
from signups import (router as signups_router, CANONICAL_VIBES, _get_system_config,
                     signup_cap, normalise_vibe, normalise_vibes)
from league import router as league_router, _resolve_system_id, _current_season_id
from admin import router as admin_router
from admin_pairings import router as admin_pairings_router
from admin_signups import router as admin_signups_router
from admin_league import router as admin_league_router
from admin_club import router as admin_club_router
from admin_platform import router as admin_platform_router
from analytics import router as analytics_router
from call_outs import router as call_outs_router
from venue_api import router as venue_router
from tournaments import router as tournaments_router
from stripe_api import router as stripe_router
from notices import router as notices_router
from faction_requests import router as faction_requests_router
from push import router as push_router
from pickups import router as pickups_router, admin_router as pickups_admin_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the in-process scheduler, if this machine is the one that runs it.

    Off unless SCHEDULER_ENABLED is set — local .env points at a real database
    holding real Discord webhooks, so a loop that started by default would make
    `uvicorn main:app --reload` post to a live club channel. See scheduler.py.
    """
    task = None
    if scheduler.enabled():
        task = asyncio.create_task(scheduler.tick_loop())
    else:
        print("[scheduler] disabled (SCHEDULER_ENABLED unset)")
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def _report_unhandled_errors(request, call_next):
    """Alert on unhandled 500-level errors (to Discord, if ALERTS_WEBHOOK_URL is
    set), then let Starlette return its normal 500 — reporting never changes the
    response. Expected HTTPExceptions (4xx) are handled upstream and never reach
    here, so only genuine bugs are reported."""
    try:
        return await call_next(request)
    except Exception as exc:
        report_exception(exc, method=request.method, path=request.url.path)
        raise


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ],
    # Matches:
    #   - Vercel preview URLs for the frontend (call-to-arms-web*.vercel.app)
    #   - calltoarms.app, www.calltoarms.app, and any club subdomain
    #     (e.g. manchester.calltoarms.app, test1.calltoarms.app) now that
    #     the wildcard domain is live in Vercel. Multi-club rollout needs
    #     every future subdomain to work here without another deploy.
    allow_origin_regex=r"^https://(call-to-arms-web.*\.vercel\.app|([a-zA-Z0-9-]+\.)?calltoarms\.app)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(signups_router)
app.include_router(league_router)
app.include_router(admin_router)
# admin.py's endpoints, split by topic; each module imports its shared helpers
# from admin.py and nothing from the others.
app.include_router(admin_pairings_router)
app.include_router(admin_signups_router)
app.include_router(admin_league_router)
app.include_router(admin_club_router)
app.include_router(admin_platform_router)
app.include_router(analytics_router)
app.include_router(call_outs_router)
app.include_router(venue_router)
app.include_router(tournaments_router)
app.include_router(stripe_router)
app.include_router(notices_router)
app.include_router(faction_requests_router)
app.include_router(push_router)
app.include_router(pickups_router)
app.include_router(pickups_admin_router)


@app.get("/health")
def health():
    return {"status": "ok"}


# Public, unauthenticated reads that are either global or keyed entirely by
# their query string, so a shared browser/CDN cache can never leak one club's
# private data to another. Short TTLs keep admin edits (vibes, banner, new
# clubs) visibly fresh while cutting repeat round-trips on every page load.
# Deliberately NOT applied to /club or /pairings — those vary by active club
# (Origin/subdomain) and auth, where a shared cache key would be unsafe.
_PUBLIC_CACHE = "public, max-age=60, stale-while-revalidate=300"
_STATIC_CACHE = "public, max-age=3600, stale-while-revalidate=86400"


@app.get("/platform-banner")
def get_platform_banner(response: Response, session: Session = Depends(get_session)):
    """Public read of the site-wide announcement banner, for the frontend
    to show at the top of every page (any club, logged in or not). Only
    ever returns the banner when active — an inactive/never-set banner
    looks identical to the frontend (active: False), so there's no need
    for a separate "does a banner exist" signal."""
    response.headers["Cache-Control"] = _PUBLIC_CACHE
    banner = session.get(PlatformBanner, 1)
    if banner is None or not banner.active:
        return {"active": False, "message": "", "severity": "info"}
    return {"active": True, "message": banner.message, "severity": banner.severity}


@app.get("/systems")
def list_systems(response: Response, club: Optional[str] = None, session: Session = Depends(get_session)):
    """Public read of the systems-as-data catalogue (Phase 0), for the
    frontend to fetch signup-form config (vibes/scenarios/points) instead of
    keeping its own hardcoded copies. No auth required — this is the same
    information that's currently only available as hardcoded frontend
    constants, not new access.

    Optional ?club=<slug>: when given, each system's vibe options/default are
    overridden by that club's ClubSystem config where it has set one, so the
    signup form shows the club's own vibes. No club (or no override) → the
    platform catalogue defaults, unchanged.

    Not gated by the systems_from_catalogue flag: that flag controls whether
    the backend's own signup/pairing computation uses the catalogue
    internally. This endpoint is a brand-new read path with no prior
    behavior to preserve, so it's always on.
    """
    response.headers["Cache-Control"] = _PUBLIC_CACHE
    rows = session.exec(
        select(SystemConfig).where(SystemConfig.active == True)
    ).all()
    overrides: dict = {}
    if club:
        club_row = session.exec(select(Club).where(Club.slug == club)).first()
        if club_row is not None:
            for cs in session.exec(
                select(ClubSystem).where(ClubSystem.club_id == club_row.id)
            ).all():
                overrides[cs.system_id] = cs
    return [_system_dict(r, overrides.get(r.id), club_scoped=bool(club)) for r in rows]


def _system_dict(r: SystemConfig, club_system=None, club_scoped: bool = False) -> dict:
    # The system as THIS club runs it. Falls back to the catalogue field by
    # field wherever the club has expressed no opinion, so an unscoped call
    # and a club that has customised nothing both see exactly the catalogue.
    eff = EffectiveSystem(r, club_system)
    vibe_options = r.vibe_options
    default_vibe = r.default_vibe
    if club_system is not None and club_system.vibe_options:
        vibe_options = club_system.vibe_options
        default_vibe = club_system.default_vibe or (vibe_options[0] if vibe_options else None)
    # Only surface canonical vibes — drops any stale/removed value (e.g. the
    # retired "Escalation") still lingering in catalogue data.
    vibe_options = [v for v in normalise_vibes(vibe_options) if v in CANONICAL_VIBES]
    default_vibe = normalise_vibe(default_vibe)
    if default_vibe not in vibe_options:
        default_vibe = vibe_options[0] if vibe_options else None
    return {
        "id": r.id,
        "slug": r.slug,
        "name": r.name,
        "legacy_system_name": r.legacy_system_name,
        "uses_points": eff.uses_points,
        "default_points": eff.default_points,
        "max_points": eff.max_points,
        "vibe_options": vibe_options,
        "default_vibe": default_vibe,
        "uses_scenarios": eff.uses_scenarios,
        "scenario_options": eff.scenario_options,
        "default_scenario": eff.default_scenario,
        "allows_demo": eff.allows_demo,
        "uses_standby": eff.uses_standby,
        # The system's own checkboxes ([{key, label}]), as this club runs it.
        "signup_flags": eff.signup_flags or [],
        # Per-club reality when club context is available (does THIS club run
        # a league for this system — ClubSystem.league_enabled, the source of
        # truth since the modular-leagues work). If the call is club-scoped but
        # the club doesn't run this system at all (no ClubSystem row), it has no
        # league for it → False; a fully-unscoped call falls back to the
        # platform catalogue flag. This is what keeps the Leagues tab and its
        # system list from showing another system a club doesn't even run.
        "has_league": (
            bool(club_system.league_enabled) if club_system is not None
            else (False if club_scoped else r.has_league)
        ),
        # When this club's session starts, or None if they haven't set one.
        # The signup form defaults a player's ETA to it, because "when will you
        # arrive" for a night starting at seven is a different question to one
        # starting at half six, and a single hardcoded default answered both
        # wrongly. Club-scoped only: without a club there is no session.
        "session_start_time": (
            club_system.session_start_time if club_system is not None else None
        ),
        # System *rules*, authored on the catalogue row — see systems/__init__.py.
        "faction_list": resolved_factions(r),
        # Grouped factions ([{label, factions}]) for systems that define them
        # (Middle Earth's Good/Evil), else null → frontend renders the flat list.
        "faction_groups": resolved_faction_groups(r),
        "icon_folder": resolved_icon_folder(r),
        # An uploaded logo when there is one; null leaves the frontend on the
        # committed /logos/<slug>.png, which is where all six existing ones are.
        "logo_url": r.logo_url,
    }


@app.get("/systems/mine")
def list_my_systems(user: User = Depends(require_user), club_id: int = Depends(active_club_id), session: Session = Depends(get_session)):
    """Authenticated, club-scoped: the caller's own club's currently-enabled
    systems, in the same shape as GET /systems so the frontend can swap
    between the two feeds without special-casing. Unlike GET /systems
    (the full global catalogue, always public and unfiltered — used to
    populate "which system to enable" pickers, and must stay that way),
    this reflects each club's own self-service enable/disable choices."""
    pairs = session.exec(
        select(SystemConfig, ClubSystem)
        .join(ClubSystem, ClubSystem.system_id == SystemConfig.id)
        .where(ClubSystem.club_id == club_id)
        .where(ClubSystem.enabled == True)
        .where(SystemConfig.active == True)
    ).all()
    return [_system_dict(r, cs) for r, cs in pairs]


@app.get("/clubs")
def list_clubs(response: Response, session: Session = Depends(get_session)):
    """Public read of active clubs, for the frontend's club-picker at
    signup, and the multi-club map on the logged-out hero (which uses
    latitude/longitude — clubs without coordinates just don't get a pin).
    No auth required — same tone/structure as GET /systems."""
    response.headers["Cache-Control"] = _PUBLIC_CACHE
    rows = session.exec(
        select(Club).where(Club.active == True)
    ).all()

    # Each club's enabled systems, for the club-finder's "filter by system"
    # (map pins + list). One grouped query over all active clubs, not per-club.
    sys_by_club: dict[int, list[dict]] = {}
    club_ids = [c.id for c in rows]
    if club_ids:
        pairs = session.exec(
            select(ClubSystem, SystemConfig)
            .join(SystemConfig, SystemConfig.id == ClubSystem.system_id)
            .where(ClubSystem.club_id.in_(club_ids))
            .where(ClubSystem.enabled == True)
            .where(SystemConfig.active == True)
            .order_by(SystemConfig.name)
        ).all()
        for cs, sc in pairs:
            sys_by_club.setdefault(cs.club_id, []).append(
                {"slug": sc.slug, "name": sc.name, "legacy_system_name": sc.legacy_system_name}
            )

    return [
        {
            "id": c.id,
            "name": c.name,
            "slug": c.slug,
            "address": c.address,
            "latitude": c.latitude,
            "longitude": c.longitude,
            "region": c.region,
            "systems": sys_by_club.get(c.id, []),
        }
        for c in rows
    ]


@app.get("/stats")
def public_stats(response: Response, session: Session = Depends(get_session)):
    """Headline numbers for the logged-out hero. Public, no auth, no identities.

    Counts ACTIVE players at ACTIVE clubs. Both filters are deliberate: an
    archived player has left the club (see Player.active, which is roster
    membership, not identity), and a club that has been deactivated is not part
    of the network a visitor is being told about. Counting either would inflate
    the figure the front page leads with, which is the one number a prospective
    club has no way to sanity-check.

    Two aggregates, no rows, so this is cheap enough to sit behind the same
    60-second public cache as /clubs.
    """
    response.headers["Cache-Control"] = _PUBLIC_CACHE
    players = session.exec(
        select(func.count())
        .select_from(Player)
        .join(Club, Club.id == Player.club_id)
        .where(Player.active == True)
        .where(Club.active == True)
    ).one()
    clubs = session.exec(
        select(func.count()).select_from(Club).where(Club.active == True)
    ).one()

    # Games the app has actually arranged, for good, across every club and
    # system. Two filters, both load-bearing:
    #
    #   b_signup_id IS NOT NULL   a bye is not a game. Nobody plays it.
    #   published                 an unpublished week is a draft the admin can
    #                             still regenerate, so counting it would make a
    #                             "running total" jump around and sometimes go
    #                             DOWN, which is the one thing a running total
    #                             must never do.
    #
    # NOT filtered on Club.active, unlike the player count above, and the
    # difference is deliberate: players answers "how many people use this now",
    # where this answers "how many games has this arranged, ever". A club going
    # quiet does not un-play its games.
    games = session.exec(
        select(func.count())
        .select_from(Pairing)
        .join(
            PublishState,
            (PublishState.week == Pairing.week)
            & (PublishState.system == Pairing.system)
            & (PublishState.club_id == Pairing.club_id),
        )
        .where(Pairing.b_signup_id.is_not(None))
        .where(PublishState.published == True)
    ).one()
    return {"players": players, "clubs": clubs, "games": games}


@app.get("/regions")
def list_regions(response: Response):
    """The controlled vocabulary of UK regions (12 ONS ITL1 regions), for the
    club-profile region <select> and the region-grouped discovery dropdown.
    Public, static — no auth, no DB."""
    response.headers["Cache-Control"] = _STATIC_CACHE
    return UK_REGIONS


DEFAULT_ACCENT_COLOR = "#c9a14a"  # platform gold, used when a system admin hasn't set accent_color


@app.get("/club")
def get_club(
    month: Optional[str] = None,
    club_id: int = Depends(public_club_id),
    session: Session = Depends(get_session),
):
    """Club landing page: profile, the systems carousel (this club's enabled
    systems, ordered for display), and one calendar month's worth of
    entries — auto-derived recurring sessions (from each ClubSystem's
    schedule) merged with one-off ClubEvent rows, both colour-coded by
    system via accent_color.

    ?month=YYYY-MM selects the calendar month (default: current month).

    Optional-auth: this is a club's public shop window (name, blurb, hours,
    address, what they run and when), so a stranger following a link to
    yorkshire.calltoarms.app is meant to read it without signing in. Nothing
    in the response is member-only, and the body never looked at the user
    even when one was required. A signed-in caller resolves to exactly the
    same club as before — see public_club_id."""
    club = session.get(Club, club_id)
    if club is None:
        raise HTTPException(status_code=404, detail="Club not found")

    # Deliberately no manual ordering here (ClubSystem.carousel_order is
    # unused — kept as a harmless orphan column, same convention as
    # Club.leagues_enabled). A fixed admin-chosen order would silently
    # favour whichever system got put first; the frontend shuffles this
    # list itself on every page load instead, so no system is permanently
    # advantaged. Ordering by name here just keeps the API response stable
    # for anything that doesn't shuffle (e.g. tests).
    club_systems = session.exec(
        select(ClubSystem, SystemConfig)
        .join(SystemConfig, SystemConfig.id == ClubSystem.system_id)
        .where(ClubSystem.club_id == club.id)
        .where(ClubSystem.enabled == True)
        .where(SystemConfig.active == True)
        .order_by(SystemConfig.name)
    ).all()

    systems_out = [
        {
            "system_id": sc.id,
            "slug": sc.slug,
            "name": sc.name,
            "legacy_system_name": sc.legacy_system_name,
            "session_day": cs.session_day,
            "session_cadence": cs.session_cadence,
            "blurb": cs.carousel_blurb,
            "photo_url": cs.carousel_photo_url,
            "accent_color": cs.accent_color or DEFAULT_ACCENT_COLOR,
            # The "Join our Discord" CTA lives on the carousel card, not in
            # the club hero, because a club's game nights can each run out of
            # a different Discord server — a single club-level button would
            # send Kill Team players to the Old World server. Falls back to the
            # club's own link so a club with one Discord for everything still
            # shows the button on every card without configuring anything.
            "discord_url": cs.discord_url or club.discord_url,
        }
        for cs, sc in club_systems
    ]

    if month:
        try:
            month_start = datetime.strptime(month, "%Y-%m").date()
        except ValueError:
            raise HTTPException(status_code=422, detail="month must be formatted YYYY-MM")
    else:
        today = date.today()
        month_start = date(today.year, today.month, 1)
    next_month = date(month_start.year + (month_start.month == 12), (month_start.month % 12) + 1, 1)
    month_end = next_month - timedelta(days=1)

    accent_by_system_id = {cs.system_id: (cs.accent_color or DEFAULT_ACCENT_COLOR) for cs, _ in club_systems}
    name_by_system_id = {sc.id: sc.name for _, sc in club_systems}
    slug_by_system_id = {sc.id: sc.slug for _, sc in club_systems}

    calendar_out: list[dict] = []
    for cs, sc in club_systems:
        for d in sessions_in_range(cs.session_day, cs.session_cadence, cs.cadence_anchor, month_start, month_end):
            title = f"{sc.name} session"
            if cs.session_start_time:
                title = f"{title} {cs.session_start_time}"
            calendar_out.append({
                "type": "session",
                "date": d.isoformat(),
                "title": title,
                "system_id": sc.id,
                "system_name": sc.name,
                "system_slug": sc.slug,
                "accent_color": cs.accent_color or DEFAULT_ACCENT_COLOR,
                # An all-day entry when no start time is set (unchanged
                # default); otherwise a timed entry, same shape as ClubEvent.
                "all_day": cs.session_start_time is None,
                "start_time": cs.session_start_time,
                "end_time": None,
            })

    events = session.exec(
        scoped(ClubEvent, club.id)
        .where(ClubEvent.event_date >= month_start)
        .where(ClubEvent.event_date <= month_end)
        .order_by(ClubEvent.event_date)
    ).all()
    for ev in events:
        calendar_out.append({
            "type": "event",
            "date": ev.event_date.isoformat(),
            "title": ev.title,
            "description": ev.description,
            "system_id": ev.system_id,
            "system_name": name_by_system_id.get(ev.system_id) if ev.system_id else None,
            "system_slug": slug_by_system_id.get(ev.system_id) if ev.system_id else None,
            "accent_color": accent_by_system_id.get(ev.system_id, DEFAULT_ACCENT_COLOR) if ev.system_id else DEFAULT_ACCENT_COLOR,
            "all_day": ev.all_day,
            "start_time": ev.start_time,
            "end_time": ev.end_time,
        })

    calendar_out.sort(key=lambda e: (e["date"], e["start_time"] or ""))

    return {
        "club": {
            "id": club.id,
            "name": club.name,
            "slug": club.slug,
            "blurb": club.blurb,
            "logo_url": club.logo_url,
            "website_url": club.website_url,
            "discord_url": club.discord_url,
            "opening_hours": club.opening_hours or [],
            "address": club.address,
            "latitude": club.latitude,
            "longitude": club.longitude,
            # The admin Club page loads its form from here and saves the region
            # back with the rest; without it, every save cleared the region.
            "region": club.region,
        },
        "systems": systems_out,
        "calendar": {
            "month": month_start.strftime("%Y-%m"),
            "entries": calendar_out,
        },
    }


DISCORD_CLUB_REQUESTS_WEBHOOK_URL = os.environ.get("DISCORD_CLUB_REQUESTS_WEBHOOK_URL", "")


def _post_club_request_webhook(req: ClubRequest) -> None:
    """Fire-and-forget Discord ping for a new club request — platform-level,
    not tied to any club (the club doesn't exist yet), so this reads a
    plain env var rather than going through ClubWebhook/resolve_webhook_url
    like every other webhook post in this app. Never breaks the request on
    failure, same convention as signups.py's _post_webhook."""
    if not DISCORD_CLUB_REQUESTS_WEBHOOK_URL:
        return
    content = (
        f"📬 **New club request:** {req.club_name}\n"
        f"📍 {req.club_location}" + (f" · {req.region}" if req.region else "") + "\n"
        f"👤 {req.requester_name} · {req.requester_email}"
        + (f"\n🎮 Discord: {req.discord_name}" if req.discord_name else "")
        + (f"\n🧑‍⚖️ Role: {req.requester_role}" if req.requester_role else "")
        + (f"\n⚔️ {', '.join(req.systems)}" if req.systems else "")
        + (f"\n🆕 Not in the catalogue: {req.other_systems}" if req.other_systems else "")
        + (f"\n🗓️ {req.club_night_day}" + (f" {req.club_night_time}" if req.club_night_time else "")
           if req.club_night_day else "")
        + (f"\n👥 ~{req.player_count} players" if req.player_count else "")
        + (f"\n🔗 {req.evidence_url}" if req.evidence_url else "")
        + (f"\n💬 {req.notes}" if req.notes else "")
        + "\nReview it in Platform Admin."
    )
    try:
        httpx.post(DISCORD_CLUB_REQUESTS_WEBHOOK_URL, json={"content": content}, timeout=httpx.Timeout(10.0, connect=5.0))
    except Exception:
        pass


class ClubRequestBody(BaseModel):
    requester_name: str
    requester_email: str
    club_name: str
    club_location: str
    notes: Optional[str] = None
    # Added 2026-09-06. Each of these used to be an email exchange before a club
    # could be provisioned; asking on the form makes approving one click.
    region: Optional[str] = None
    preferred_slug: Optional[str] = None
    systems: Optional[list[str]] = None
    # Per-system schedule, keyed on legacy system name (2026-09-09):
    #   {"The Old World": {"day", "time", "cadence", "players"}, ...}
    # The three club-wide fields below are still accepted, and still what an
    # older client sends.
    system_details: Optional[dict] = None
    club_night_day: Optional[str] = None
    club_night_time: Optional[str] = None
    player_count: Optional[int] = None
    requester_role: Optional[str] = None
    evidence_url: Optional[str] = None
    # Games not in the catalogue, typed under the form's "Other" choice.
    other_systems: Optional[str] = None


_REQUEST_DAYS = {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                 "Saturday", "Sunday"}
_REQUEST_CADENCES = {"weekly", "fortnightly", "monthly"}
_REQUEST_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _clean_system_details(raw, systems: list[str]) -> dict:
    """Sanitise the per-system schedule off a PUBLIC form.

    Nothing here is trusted. The keys are narrowed to systems actually
    selected, so a submission cannot smuggle in schedules for systems it did
    not ask for, and every value is checked against the same vocabularies the
    admin UI uses. A bad value is DROPPED rather than rejected: this arrives
    from a form a stranger fills in once, and losing the whole request over a
    malformed time would cost a club, where a missing time costs a reviewer ten
    seconds. A missing day is caught at provisioning, which already refuses to
    guess one.
    """
    if not isinstance(raw, dict):
        return {}
    allowed = set(systems)
    out: dict[str, dict] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if name not in allowed or not isinstance(value, dict):
            continue
        entry: dict = {}
        day = str(value.get("day", "") or "").strip().title()
        if day in _REQUEST_DAYS:
            entry["day"] = day
        time = str(value.get("time", "") or "").strip()
        if _REQUEST_TIME_RE.match(time):
            entry["time"] = time
        cadence = str(value.get("cadence", "") or "").strip().lower()
        if cadence in _REQUEST_CADENCES:
            entry["cadence"] = cadence
        players = value.get("players")
        try:
            n = int(players)
            # Capped so a typo cannot present a reviewer with a club of four
            # million; 0 and negatives are simply not answers.
            if 1 <= n <= 10000:
                entry["players"] = n
        except (TypeError, ValueError):
            pass
        if entry:
            out[name] = entry
    return out


@app.get("/club-requests/identity")
def club_request_identity(identity: Optional[dict] = Depends(requester_identity)):
    """Who the club-request form is talking to, if anyone.

    Its own endpoint rather than /auth/me because the form must also recognise a
    HALF-finished sign-in: a new organiser has a verified Discord identity but
    no User row, and /auth/me only knows about real sessions. Returns just the
    handle — enough for the form to say "requesting as X" and to decide whether
    to show the sign-in button instead.
    """
    if identity is None:
        return {"signed_in": False, "name": None, "discord_name": None}
    return {"signed_in": True, "name": identity["name"], "discord_name": identity["discord_name"]}


@app.post("/club-requests", status_code=201)
def create_club_request(
    body: ClubRequestBody,
    identity: Optional[dict] = Depends(requester_identity),
    session: Session = Depends(get_session),
):
    """"Please add my club" — now requires a Discord sign-in.

    It used to accept anything from anyone: any club name, any location, and an
    email nobody ever checked. Nothing stopped someone claiming a club they had
    no connection to, or squatting its subdomain, and there was no way after the
    fact to tell who had asked.

    A sign-in does NOT prove someone runs the club — that is what `evidence_url`
    and a human reading the request are for. What it does give is a real Discord
    account behind every request, and the identity provisioning needs to make
    that person the club's super-admin without a round of emails.

    Accepts a half-finished sign-in as well as a full session (see
    auth.requester_identity): a new organiser cannot hold an account yet,
    because the club their account would belong to is the one being requested.
    """
    if identity is None:
        raise HTTPException(
            status_code=401,
            detail="Please sign in with Discord before requesting a club.",
        )

    name = body.requester_name.strip()
    email = body.requester_email.strip()
    club_name = body.club_name.strip()
    location = body.club_location.strip()
    if not name or not email or not club_name or not location:
        raise HTTPException(
            status_code=422,
            detail="requester_name, requester_email, club_name, and club_location are all required.",
        )
    if "@" not in email or " " in email:
        raise HTTPException(status_code=422, detail="requester_email doesn't look like a valid email address.")

    region = (body.region or "").strip() or None
    if region is not None and region not in UK_REGIONS:
        raise HTTPException(status_code=422, detail="region must be one of the known UK regions.")

    systems = [s.strip() for s in (body.systems or []) if s and s.strip()]
    details = _clean_system_details(body.system_details, systems)

    # One pending request per sign-in identity. Someone clicking submit twice, or
    # having second thoughts about the wording, shouldn't leave two rows for a
    # reviewer to reconcile. A Discord identity also matches on discord_id, for a
    # request written before identity_provider/identity_subject existed.
    same_identity = (
        (ClubRequest.identity_provider == identity["provider"])
        & (ClubRequest.identity_subject == identity["subject"])
    )
    if identity["discord_id"]:
        same_identity = same_identity | (ClubRequest.discord_id == identity["discord_id"])
    duplicate = session.exec(
        select(ClubRequest)
        .where(same_identity)
        .where(ClubRequest.status == "pending")
    ).first()
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail="You already have a club request waiting to be reviewed. We'll be in touch shortly.",
        )

    req = ClubRequest(
        requester_name=name,
        requester_email=email,
        club_name=club_name,
        club_location=location,
        notes=(body.notes or "").strip() or None,
        discord_id=identity["discord_id"],
        discord_name=identity["discord_name"],
        identity_provider=identity["provider"],
        identity_subject=identity["subject"],
        requester_user_id=identity["user_id"],
        region=region,
        preferred_slug=(body.preferred_slug or "").strip().lower() or None,
        systems=systems or None,
        system_details=details or None,
        club_night_day=(body.club_night_day or "").strip() or None,
        club_night_time=(body.club_night_time or "").strip() or None,
        player_count=body.player_count,
        requester_role=(body.requester_role or "").strip() or None,
        evidence_url=(body.evidence_url or "").strip() or None,
        # Capped: it is free text off a public form, read by a person.
        other_systems=(body.other_systems or "").strip()[:200] or None,
    )
    session.add(req)
    session.commit()
    session.refresh(req)
    _post_club_request_webhook(req)
    # After the commit, and never allowed to fail the request: the submission is
    # the record, and a mistyped address or a Resend outage must not lose it.
    # Same ordering and the same tolerance as the webhook above.
    outcome = club_emails.send_request_received(
        session, to=req.requester_email, requester_name=req.requester_name,
        club_name=req.club_name,
    )
    if outcome != "sent":
        print(f"[club-request {req.id}] acknowledgement email: {outcome}")
    return {"ok": True}


@app.get("/players")
def list_players(user: User = Depends(require_user), club_id: int = Depends(active_club_id), session: Session = Depends(get_session)):
    players = session.exec(
        scoped(Player, club_id).where(Player.active == True).order_by(Player.name)
    ).all()

    signup_rows = session.exec(
        select(Signup.player_id, Signup.system, Signup.faction, Signup.week)
        .where(Signup.player_id.isnot(None))
        .where(Signup.club_id == club_id)
    ).all()

    # Per player: which systems, when they last came (a session on or before
    # today, so a signup for next week doesn't count as "played"), and their
    # usual (system, faction), which is what the list shows an icon for.
    today = date.today()
    systems_by_player: dict[int, set] = {}
    last_by_player: dict[int, date] = {}
    usual_counts: dict[int, dict[tuple, int]] = {}
    for player_id, system, faction, week in signup_rows:
        systems_by_player.setdefault(player_id, set()).add(system)
        played = _parse_week(week).date() if week else None
        if played and played != datetime.min.date() and played <= today:
            if played > last_by_player.get(player_id, date.min):
                last_by_player[player_id] = played
        if faction:
            counts = usual_counts.setdefault(player_id, {})
            counts[(system, faction)] = counts.get((system, faction), 0) + 1

    result = []
    for player in players:
        player_dict = player.model_dump()
        player_dict["systems_played"] = sorted(systems_by_player.get(player.id, set()))
        last = last_by_player.get(player.id)
        player_dict["last_played"] = last.isoformat() if last else None
        counts = usual_counts.get(player.id)
        usual = max(counts, key=counts.get) if counts else (None, None)
        player_dict["usual_system"], player_dict["usual_faction"] = usual
        # Their most-played faction in each system, for the list when it is
        # filtered to one system (a faction only means something within one).
        by_system: dict[str, tuple[str, int]] = {}
        for (system, faction), n in (counts or {}).items():
            if n > by_system.get(system, ("", 0))[1]:
                by_system[system] = (faction, n)
        player_dict["faction_by_system"] = {system: f for system, (f, _) in by_system.items()}
        result.append(player_dict)
    return result


def _parse_week(week: str) -> datetime:
    try:
        return datetime.strptime(week, "%d/%m/%Y")
    except ValueError:
        return datetime.min


@app.get("/players/{player_id}")
def get_player(player_id: int, user: User = Depends(require_user), club_id: int = Depends(active_club_id), session: Session = Depends(get_session)):
    player = session.get(Player, player_id)
    if player is None or player.club_id != club_id:
        raise HTTPException(status_code=404, detail="Player not found")

    club = session.get(Club, player.club_id)

    signups = fetch_player_signups(session, player_id, club_id)
    sign_counts = signup_counts_per_system(signups)
    fac_usage = faction_usage_per_system(signups)

    # A club can run more than one system's league now — build one section
    # per league-enabled system the player has actually played in, not just
    # the first one. Achievements are computed per system too (so "5+ games"
    # etc. mean 5+ games IN THAT league, not summed across leagues) and then
    # merged with the cross-system achievements (Diversifier/Veteran/etc,
    # which use signups across all systems and are identical every call) —
    # merge dedupes by name since compute_achievements() returns the same
    # cross-system entries on every iteration.
    league_rows = session.exec(
        select(ClubSystem, SystemConfig)
        .join(SystemConfig, SystemConfig.id == ClubSystem.system_id)
        .where(ClubSystem.club_id == club_id, ClubSystem.league_enabled == True)
        .order_by(SystemConfig.id)
    ).all()

    achievement_names: list[str] = []
    seen_achievements: set[str] = set()
    leagues_out: list[dict] = []
    # (frozenset{p1,p2}, date) -> LeagueResult, across every league system —
    # feeds the per-system "recent games" Win/Loss/Draw badge below. Used to
    # be built from only the single resolved league's results, so a second
    # league's recent games silently got no result badge; now covers all of
    # them.
    tow_lookup: dict[tuple, LeagueResult] = {}

    def _record_lookup(results: list[LeagueResult]) -> None:
        for r in results:
            if r.result_date and r.player_1_id and r.player_2_id:
                parsed_date = None
                for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
                    try:
                        parsed_date = datetime.strptime(r.result_date, fmt).date()
                        break
                    except ValueError:
                        continue
                if parsed_date:
                    tow_lookup[(frozenset({r.player_1_id, r.player_2_id}), parsed_date)] = r

    if not league_rows:
        record0 = compute_league_record(player_id, [])
        for a in compute_achievements(player_id, record0, [], fac_usage, [], None):
            if a not in seen_achievements:
                seen_achievements.add(a)
                achievement_names.append(a)
    else:
        for _cs, sys_config in league_rows:
            sid = sys_config.id
            rating_row = session.exec(
                scoped(LeagueRating, club_id)
                .where(LeagueRating.player_id == player_id)
                .where(LeagueRating.system_id == sid)
            ).first()
            results = fetch_player_results(session, player_id, club_id, sid)
            record = compute_league_record(player_id, results)
            elo_history = build_elo_history(player_id, results)
            first_winner = first_league_winner_id(session, club_id, sid)

            for a in compute_achievements(player_id, record, results, fac_usage, elo_history, first_winner):
                if a not in seen_achievements:
                    seen_achievements.add(a)
                    achievement_names.append(a)

            _record_lookup(results)

            if record["total_games"] == 0:
                continue

            rank = None
            if rating_row is not None and player.active and player.league_visible:
                higher = session.exec(
                    select(LeagueRating)
                    .join(Player, Player.id == LeagueRating.player_id)
                    .where(LeagueRating.club_id == club_id)
                    .where(LeagueRating.system_id == sid)
                    .where(*in_league_filter())
                    .where(LeagueRating.rating > rating_row.rating)
                ).all()
                rank = len(higher) + 1

            leagues_out.append({
                "system": sys_config.legacy_system_name,
                "system_name": sys_config.name,
                "rating": rating_row.rating if rating_row else None,
                "rank": rank,
                **record,
                "recent_results": results[:5],
                "elo_history": elo_history,
            })

    achievements_detailed = [
        {"name": a, "description": ACHIEVEMENT_DESCRIPTIONS.get(a, "")}
        for a in achievement_names
    ]

    # Discord identity
    discord_user = session.get(User, player.user_id) if player.user_id else None
    # Only an account with a Discord handle gets the Discord chip; one that
    # signs in with Google alone has nothing to show there.
    discord_info = (
        {"discord_name": discord_user.discord_name, "avatar_url": discord_user.avatar_url}
        if discord_user and discord_user.discord_name else None
    )

    # Index this player's signups by system and by id for quick lookup
    signup_ids_by_system: dict[str, set[int]] = {}
    signup_by_id: dict[int, Signup] = {}
    for s in signups:
        if s.id is not None:
            signup_ids_by_system.setdefault(s.system, set()).add(s.id)
            signup_by_id[s.id] = s

    # Systems come from the active catalogue rather than a hardcoded list, so
    # a newly-added system appears here automatically. Ordered by id for a
    # stable display order; systems the player has no signups in fall through
    # the empty-set guard below just as before.
    active_systems = session.exec(
        select(SystemConfig)
        .where(SystemConfig.active == True)
        .order_by(SystemConfig.id)
    ).all()
    systems = [s.legacy_system_name for s in active_systems]
    # League-eligible systems come from the has_league capability, not a
    # hardcoded name check — a future league system needs no code change here.
    league_systems = {s.legacy_system_name for s in active_systems if s.has_league}
    recent_games_by_system: dict[str, list] = {}

    for system in systems:
        sys_signup_ids = signup_ids_by_system.get(system, set())
        if not sys_signup_ids:
            recent_games_by_system[system] = []
            continue

        pairings = session.exec(
            scoped(Pairing, club_id)
            .where(Pairing.system == system)
            .where(
                or_(
                    Pairing.a_signup_id.in_(sys_signup_ids),
                    Pairing.b_signup_id.in_(sys_signup_ids),
                )
            )
        ).all()

        if not pairings:
            recent_games_by_system[system] = []
            continue

        sorted_pairings = sorted(pairings, key=lambda p: _parse_week(p.week), reverse=True)[:5]

        # Fetch opponent signup rows not already cached
        needed = (
            {p.a_signup_id for p in sorted_pairings}
            | {p.b_signup_id for p in sorted_pairings if p.b_signup_id}
        )
        missing = needed - set(signup_by_id.keys())
        if missing:
            for s in session.exec(scoped(Signup, club_id).where(Signup.id.in_(missing))).all():
                signup_by_id[s.id] = s

        games = []
        for p in sorted_pairings:
            a_signup = signup_by_id.get(p.a_signup_id)
            b_signup = signup_by_id.get(p.b_signup_id) if p.b_signup_id else None
            is_bye = p.b_signup_id is None
            a_is_me = p.a_signup_id in sys_signup_ids

            if a_is_me:
                my_faction = p.a_faction or (a_signup.faction if a_signup else None)
                opp_signup = b_signup
                opp_faction = None if is_bye else (p.b_faction or (b_signup.faction if b_signup else None))
            else:
                my_faction = p.b_faction or (b_signup.faction if b_signup else None)
                opp_signup = a_signup
                opp_faction = p.a_faction or (a_signup.faction if a_signup else None)

            opp_name = None if is_bye else (opp_signup.player_name if opp_signup else None)
            opp_player_id = opp_signup.player_id if opp_signup else None

            result_str = None
            if system in league_systems and opp_player_id is not None:
                week_date = _parse_week(p.week)
                if week_date is not datetime.min:
                    lr = tow_lookup.get((frozenset({player_id, opp_player_id}), week_date.date()))
                    if lr:
                        is_p1 = lr.player_1_id == player_id
                        if lr.result == "Draw":
                            result_str = "Draw"
                        elif lr.result == "Player 1 Victory":
                            result_str = "Win" if is_p1 else "Loss"
                        elif lr.result == "Player 2 Victory":
                            result_str = "Win" if not is_p1 else "Loss"

            games.append({
                "week": p.week,
                "your_faction": my_faction,
                "opponent_name": opp_name,
                "opponent_faction": opp_faction,
                "result": result_str,
            })

        recent_games_by_system[system] = games

    return {
        "player": player,
        "club": {"name": club.name, "slug": club.slug} if club else None,
        "discord": discord_info,
        "titles": player_titles(player),
        "title_colors": player_title_colors(player),
        "achievements": achievements_detailed,
        "signup_counts": sign_counts,
        "faction_usage": fac_usage,
        "recent_games_by_system": recent_games_by_system,
        # One entry per league-enabled system the player has actually played
        # in (empty list if none) — replaces the old single `league` object,
        # which only ever showed whichever league-enabled system happened to
        # come back first from the DB.
        "leagues": leagues_out,
    }


def _compute_league_rankings(session: Session, club_id: int, system_id: int, season_id: int) -> list[dict]:
    """Standings for one (club, system, season). season_id is required —
    LeagueRating rows from a closed season are never deleted when a new one
    starts (see league._recalculate_ratings), so without this filter a
    club's second season would silently blend both seasons' ratings into one
    table. Pass an archived season_id to get that season's frozen final
    standings (no new results can land there once a newer season exists)."""
    statement = (
        select(LeagueRating, Player)
        .join(Player, Player.id == LeagueRating.player_id)
        .where(*in_league_filter())
        .where(LeagueRating.club_id == club_id)
        .where(LeagueRating.system_id == system_id)
        .where(LeagueRating.season_id == season_id)
        .order_by(LeagueRating.rating.desc())
    )
    rows = session.exec(statement).all()

    # This season's results only — record/most-played-faction below are
    # season stats, distinct from fetch_player_results' all-time career view
    # (used by achievements, which are deliberately not season-scoped).
    season_results = session.exec(
        scoped(LeagueResult, club_id)
        .where(LeagueResult.system_id == system_id)
        .where(LeagueResult.season_id == season_id)
    ).all()
    results_by_player: dict[int, list[LeagueResult]] = {}
    for r in season_results:
        for pid in (r.player_1_id, r.player_2_id):
            if pid is not None:
                results_by_player.setdefault(pid, []).append(r)

    # Build previous_rank using a 7-day rolling comparison.
    # For each player, find their earliest-processed result in the last 7 days
    # and use their rating_before from that row as the comparison point.
    cutoff = datetime.utcnow().date() - timedelta(days=7)
    earliest_recent: dict[int, LeagueResult] = {}
    for r in season_results:
        if not r.result_date:
            continue
        parsed = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(r.result_date, fmt).date()
                break
            except ValueError:
                continue
        if parsed is None or parsed < cutoff:
            continue
        for pid in (r.player_1_id, r.player_2_id):
            if pid is None:
                continue
            if pid not in earliest_recent or r.id < earliest_recent[pid].id:
                earliest_recent[pid] = r

    def _comparison_rating(rating: LeagueRating, player: Player) -> float:
        r = earliest_recent.get(player.id)
        if r is None:
            return rating.rating
        before = r.player_1_rating_before if r.player_1_id == player.id else r.player_2_rating_before
        return before if before is not None else rating.rating

    sorted_by_prev = sorted(rows, key=lambda x: _comparison_rating(x[0], x[1]), reverse=True)
    previous_rank_map = {player.id: i for i, (_, player) in enumerate(sorted_by_prev, start=1)}

    rankings = []
    for rank, (rating, player) in enumerate(rows, start=1):
        results = results_by_player.get(player.id, [])
        record = compute_league_record(player.id, results)

        faction_counts: dict[str, int] = {}
        for r in results:
            f = r.player_1_faction if r.player_1_id == player.id else r.player_2_faction
            if f:
                faction_counts[f] = faction_counts.get(f, 0) + 1
        most_played = max(faction_counts, key=faction_counts.get) if faction_counts else None

        rankings.append({
            "rank": rank,
            "previous_rank": previous_rank_map[player.id],
            "player_id": player.id,
            "name": player.name,
            "default_faction": player.default_faction,
            "most_played_faction": most_played,
            "rating": rating.rating,
            **record,
        })

    return rankings


@app.get("/league/rankings")
def league_rankings(
    system: Optional[str] = None,
    season_id: Optional[int] = None,
    user: User = Depends(require_user),
    club_id: int = Depends(active_club_id),
    session: Session = Depends(get_session),
):
    """`system` selects which system's league (omit for the club's one
    league-enabled system, today's behaviour — see league._resolve_system_id).
    `season_id` selects which season's standings (omit for the current one);
    pass an archived season's id to view its frozen final standings."""
    system_id = _resolve_system_id(session, club_id, system)
    if system_id is None:
        return []
    resolved_season_id = season_id or _current_season_id(session, club_id, system_id)
    if resolved_season_id is None:
        return []
    return _compute_league_rankings(session, club_id, system_id, resolved_season_id)


@app.get("/home")
def home(
    user: User = Depends(require_user),
    club_id: int = Depends(active_club_id),
    session: Session = Depends(get_session),
):
    """Everything the "Your week" home tab shows, in one call: each system's
    next session at this club (how many are signed up, whether the caller is
    one of them, whether pairings are out), and the caller's standing in each
    league the club runs.

    One request rather than the week-id + stats + mine + pairings round trip
    per system that the signup page makes, because the home tab shows every
    system at once. The game itself (opponent, factions) is read from
    GET /pairings for the night that has one, same as the pairings page."""
    my_pid = active_player_id_for(session, user, club_id)
    club_systems = session.exec(
        select(ClubSystem, SystemConfig)
        .join(SystemConfig, SystemConfig.id == ClubSystem.system_id)
        .where(ClubSystem.club_id == club_id)
        .where(ClubSystem.enabled == True)
        .where(SystemConfig.active == True)
        .order_by(SystemConfig.name)
    ).all()

    today = date.today()
    nights = []
    for cs, sc in club_systems:
        try:
            target = next_session_date(cs.session_day, cs.session_cadence, cs.cadence_anchor, today)
        except (AssertionError, KeyError, ValueError):
            # A schedule with no anchor, or a day name the week logic doesn't
            # know: no next session to show, rather than no home page at all.
            continue
        week = target.strftime("%d/%m/%Y")
        system = sc.legacy_system_name
        rows = session.exec(
            scoped(Signup, club_id).where(Signup.system == system).where(Signup.week == week)
        ).all()
        # Counted the way /signups/stats counts: one per player, every guest.
        players = {s.player_id if s.player_id is not None else f"row{s.id}" for s in rows}
        mine = my_pid is not None and any(s.player_id == my_pid for s in rows)
        cap = signup_cap(session, club_id, system)
        gate = session.exec(
            scoped(PublishState, club_id)
            .where(PublishState.week == week)
            .where(PublishState.system == system)
        ).first()
        nights.append({
            "system": system,
            "name": sc.name,
            "slug": sc.slug,
            "logo_url": sc.logo_url,
            "accent_color": cs.accent_color or DEFAULT_ACCENT_COLOR,
            "week": week,
            "date": target.isoformat(),
            "signed_up": len(players),
            "mine": mine,
            "is_full": cap["max_players"] is not None and len(players) >= cap["max_players"] and not mine,
            "published": bool(gate and gate.published),
        })
    nights.sort(key=lambda n: (n["date"], n["name"]))

    leagues = []
    if my_pid is not None:
        for cs, sc in club_systems:
            if not cs.league_enabled:
                continue
            season_id = _current_season_id(session, club_id, sc.id)
            if season_id is None:
                continue
            rankings = _compute_league_rankings(session, club_id, sc.id, season_id)
            me = next((r for r in rankings if r["player_id"] == my_pid), None)
            if me is None:
                continue
            lv = level_progress(session, club_id, my_pid, sc.legacy_system_name)
            leagues.append({
                "system": sc.legacy_system_name,
                "name": sc.name,
                "slug": sc.slug,
                "logo_url": sc.logo_url,
                "rank": me["rank"],
                "of": len(rankings),
                "rating": me["rating"],
                "wins": me["wins"],
                "draws": me["draws"],
                "losses": me["losses"],
                "level": lv["level"],
                "level_percent": lv["percent"],
                "games_to_next": lv["games_to_next"],
                "at_cap": lv["at_cap"],
            })

    return {"player_id": my_pid, "nights": nights, "leagues": leagues}


@app.get("/signups/stats")
def signups_stats(system: str, week: str, user: User = Depends(require_user), club_id: int = Depends(active_club_id), session: Session = Depends(get_session)):
    rows = session.exec(
        scoped(Signup, club_id)
        .where(Signup.system == system)
        .where(Signup.week == week)
        .order_by(Signup.created_at.desc())
    ).all()

    latest_by_player: dict = {}
    for s in rows:
        key = s.player_id if s.player_id is not None else id(s)
        if key not in latest_by_player:
            latest_by_player[key] = s

    signups = list(latest_by_player.values())
    total = len(signups)
    newcomers = sum(1 for s in signups if (s.experience or "").lower().startswith("new"))
    veterans = sum(1 for s in signups if (s.experience or "").lower().startswith("vet"))

    cap = signup_cap(session, club_id, system)
    my_pid = active_player_id_for(session, user, club_id)
    already_signed_up = any(s.player_id == my_pid for s in signups) if my_pid else False

    return {
        "system": system,
        "week": week,
        "signed_up": total,
        "newcomers": newcomers,
        "veterans": veterans,
        # Cap state so the signup form can show "full" and disable submit.
        # `is_full` only blocks people not already signed up (they can still edit).
        "cap_enabled": cap["max_players"] is not None,
        "cap_max_players": cap["max_players"],
        "cap_tables": cap["tables"] if cap["max_players"] is not None else None,
        "is_full": cap["max_players"] is not None and total >= cap["max_players"] and not already_signed_up,
        # When pairings go up, if the system's admin has auto-pairings on:
        # {"day": "Tuesday", "time": "20:00"}. None otherwise, and the form
        # says nothing rather than guessing.
        "pairings_post": _auto_pairings_schedule(session, club_id, system),
    }


def _auto_pairings_schedule(session: Session, club_id: int, system: str):
    from database import get_setting, system_setting_slug
    slug = system_setting_slug(system)
    if (get_setting(session, club_id, f"auto_pairings_{slug}_enabled", "false") or "false").lower() != "true":
        return None
    return {
        "day": get_setting(session, club_id, f"auto_pairings_{slug}_day", "Tuesday") or "Tuesday",
        "time": get_setting(session, club_id, f"auto_pairings_{slug}_time", "20:00") or "20:00",
    }


def _public_vibe_display(a_vibe, b_vibe):
    av = (a_vibe or "").strip()
    bv = (b_vibe or "").strip()
    av_l = av.lower()
    bv_l = bv.lower()
    if av_l == "intro" or bv_l == "intro":
        return "Intro"
    # "Open" was "Either" before 2026-08-28 and old signups still say so, so a
    # pairing from an archived week resolves the same way it always did.
    a_open = av_l in ("open", "either")
    b_open = bv_l in ("open", "either")
    if a_open and b_open:
        return "Open"
    if a_open and bv:
        return bv
    if b_open and av:
        return av
    return av or bv or None


@app.get("/week-id")
def get_week_id(
    system: str,
    club: str | None = None,
    origin: str | None = Header(default=None),
    user: Optional[User] = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Optional-auth — the backend-authoritative target session date for a
    system, replacing the frontend's independent duplicate of this same date
    logic (weekIdForSystem() in +page.server.ts). Multi-club network model: a
    logged-in caller is scoped to their ACTIVE club (subdomain, else home);
    for anonymous requests, the `club` param (SvelteKit's SSR loader calls
    this way — no browser Origin exists server-to-server) takes precedence,
    then the request's Origin header (real browser calls) — same pattern as
    GET /pairings and GET /league/factions. See resolve_request_club_id."""
    try:
        club_id = resolve_request_club_id(session, user, club, origin)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    system_config = session.exec(
        select(SystemConfig).where(SystemConfig.legacy_system_name == system)
    ).first()
    if system_config is None:
        raise HTTPException(status_code=404, detail="Unknown system.")

    club_system = session.exec(
        select(ClubSystem).where(
            ClubSystem.club_id == club_id,
            ClubSystem.system_id == system_config.id,
        )
    ).first()
    if club_system is None:
        raise HTTPException(status_code=404, detail="This club does not run that system.")

    target = next_session_date(
        club_system.session_day, club_system.session_cadence,
        club_system.cadence_anchor, date.today(),
    )
    return {"week_id": target.strftime("%d/%m/%Y")}


@app.get("/pairings")
def get_pairings(
    system: str,
    week: str,
    club: str | None = None,
    origin: str | None = Header(default=None),
    user: Optional[User] = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Optional-auth. Multi-club network model: a logged-in caller is scoped
    to their ACTIVE club — the subdomain they're on (Origin), falling back to
    their home club on the bare/default hostname — so browsing
    yorkshire.calltoarms.app/pairings shows Yorkshire's pairings. Genuinely
    anonymous requests resolve via an explicit `club` param first (SSR
    loaders), then the request's Origin header (real browser calls —
    subdomain-based resolution, no param needed); with neither, an anonymous
    request falls back to the fail-loud single-active-club stopgap. See
    resolve_request_club_id."""
    try:
        club_id = resolve_request_club_id(session, user, club, origin)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    gate = session.exec(
        scoped(PublishState, club_id).where(
            (PublishState.week == week) & (PublishState.system == system)
        )
    ).first()

    if not gate or not gate.published:
        return {"published": False, "system": system, "week": week, "matchups": []}

    prs = session.exec(
        scoped(Pairing, club_id)
        .where((Pairing.week == week) & (Pairing.system == system))
        .order_by(Pairing.id)
    ).all()

    signup_ids = {p.a_signup_id for p in prs} | {p.b_signup_id for p in prs if p.b_signup_id}
    signups_by_id: dict[int, Signup] = {}
    if signup_ids:
        rows = session.exec(scoped(Signup, club_id).where(Signup.id.in_(signup_ids))).all()
        signups_by_id = {s.id: s for s in rows}

    system_config = _get_system_config(session, system)
    # Club-resolved: whether points are SHOWN on the pairings card has to match
    # whether the club asked for them on the signup form.
    if system_config is not None:
        system_config = effective_system(session, club_id, system_config)

    # One pass for everyone in the week, rather than a query per player.
    player_levels = levels_for_players(
        session, club_id, system,
        [s.player_id for s in signups_by_id.values() if s.player_id is not None],
    )

    matchups = []
    for p in prs:
        a = signups_by_id.get(p.a_signup_id)
        b = signups_by_id.get(p.b_signup_id) if p.b_signup_id else None

        # What the admin agreed for this GAME wins; otherwise it follows the
        # signups, as it always has. See Pairing's note in models.py: a signup
        # stays what the player asked for.
        game_type = _public_vibe_display(
            p.a_vibe or (a.vibe if a else None),
            p.b_vibe or (b.vibe if b else None),
        )

        if system_config is not None and not system_config.uses_points:
            points = None
        elif isinstance(p.points, int):
            points = str(p.points)
        else:
            pts_vals = [v for v in (a.points if a else None, b.points if b else None) if isinstance(v, int)]
            points = str(min(pts_vals)) if pts_vals else None

        if p.eta:
            eta = p.eta
        else:
            a_eta = a.eta if a else None
            b_eta = b.eta if b else None
            if a_eta and b_eta:
                eta = max(a_eta, b_eta)
            else:
                eta = a_eta or b_eta

        is_bye = b is None

        matchups.append({
            "id": p.id,
            "player_a_name": a.player_name if a else f"A#{p.a_signup_id}",
            "player_a_id": a.player_id if a else None,
            "player_a_faction": (p.a_faction or None) if p.a_faction is not None else (a.faction if a else None),
            # Self-reported experience, straight off the signup ("New" / "Some"
            # / "Veteran"). Shown on the pairing card so both players can see
            # at a glance what they're walking into — it already feeds the
            # matcher's experience weighting, but until now was invisible to
            # the people actually playing the game.
            "player_a_experience": a.experience if a else None,
            "player_a_level": player_levels.get(a.player_id) if a else None,
            "player_b_name": b.player_name if b else None,
            "player_b_id": b.player_id if b else None,
            "player_b_faction": (((p.b_faction or None) if p.b_faction is not None else (b.faction if b else None))
                                 if b else None),
            "player_b_experience": b.experience if b else None,
            "player_b_level": player_levels.get(b.player_id) if b else None,
            "is_bye": is_bye,
            "game_type": game_type,
            "eta": eta,
            "points": points,
            "prearranged": p.prearranged,
            # Set only where a club has numbered its tables; the app shows
            # "Game N" otherwise rather than inventing a table.
            "table": p.table,
        })

    return {
        "published": True,
        "system": system,
        "week": week,
        "matchups": matchups,
        "total_players": len({p.a_signup_id for p in prs} | {p.b_signup_id for p in prs if p.b_signup_id}),
        "total_matchups": len([m for m in matchups if not m["is_bye"]]),
        "byes": len([m for m in matchups if m["is_bye"]]),
    }

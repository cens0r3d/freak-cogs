"""Pure football logic for the Bundesliga cog.

Nothing here imports ``discord`` or ``redbot``: every function takes plain
dicts, so the parsing, the live clock, the event diff and the table can be
proven from a saved API payload without a running bot.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: OpenLigaDB names a season after its starting year (2026 == 2026/27) and a
#: Bundesliga season starts in August, so July is where the numbering flips.
SEASON_FLIP_MONTH = 7

#: ``resultTypeID`` values OpenLigaDB reports per match.
HALFTIME_RESULT = 1
FINAL_RESULT = 2

#: A match is treated as over for matchday selection this long after kickoff,
#: even when the source still says it is running (the feed can lag).
MATCH_WINDOW = timedelta(hours=3)

#: Clock guesses. The API has no live minute, so the phase is derived from the
#: kickoff: 45 minutes plus stoppage, a 15 minute break, then the second half.
FIRST_HALF_END = timedelta(minutes=47)
HALF_BREAK_END = timedelta(minutes=62)
LAST_MINUTE = timedelta(minutes=125)

PHASE_PRE = "pre"
PHASE_FIRST = "1h"
PHASE_HALF = "ht"
PHASE_SECOND = "2h"
PHASE_FULL = "ft"

RUNNING_PHASES = (PHASE_FIRST, PHASE_HALF, PHASE_SECOND)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def season_for(moment: datetime) -> int:
    """The season label a date belongs to: 2026-12 -> 2026, 2027-03 -> 2026."""
    return moment.year if moment.month >= SEASON_FLIP_MONTH else moment.year - 1


def parse_datetime(raw: Any) -> Optional[datetime]:
    """Parse an ISO timestamp from the API into an aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _team(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = raw or {}
    return {
        "id": raw.get("teamId"),
        "name": (raw.get("teamName") or "?").strip(),
        "short": (raw.get("shortName") or "").strip(),
    }


def parse_match(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise one match from the API into the dict the rest of the cog uses."""
    halftime: Optional[Tuple[int, int]] = None
    final: Optional[Tuple[int, int]] = None
    latest: Optional[Tuple[int, int]] = None
    for result in sorted(
        raw.get("matchResults") or [], key=lambda r: r.get("resultOrderID") or 0
    ):
        pair = (result.get("pointsTeam1"), result.get("pointsTeam2"))
        if not all(isinstance(value, int) for value in pair):
            continue
        if result.get("resultTypeID") == HALFTIME_RESULT:
            halftime = pair
        elif result.get("resultTypeID") == FINAL_RESULT:
            final = pair
        latest = pair

    goals: List[Dict[str, Any]] = []
    for index, goal in enumerate(raw.get("goals") or []):
        goals.append(
            {
                "id": goal.get("goalID") or f"{raw.get('matchID')}-{index}",
                "minute": goal.get("matchMinute"),
                "scorer": (goal.get("goalGetterName") or "").strip() or None,
                "score": (goal.get("scoreTeam1"), goal.get("scoreTeam2")),
                "team_id": goal.get("scoringTeamId"),
                "penalty": bool(goal.get("isPenalty")),
                "own_goal": bool(goal.get("isOwnGoal")),
                "overtime": bool(goal.get("isOvertime")),
            }
        )
    goals.sort(key=lambda g: (g["minute"] or 0, str(g["id"])))

    group = raw.get("group") or {}
    location = raw.get("location") or {}
    return {
        "id": raw.get("matchID"),
        "league": raw.get("leagueShortcut"),
        "season": raw.get("leagueSeason"),
        "matchday": group.get("groupOrderID"),
        "matchday_name": group.get("groupName") or "",
        "kickoff": parse_datetime(raw.get("matchDateTimeUTC"))
        or parse_datetime(raw.get("matchDateTime")),
        "finished": bool(raw.get("matchIsFinished")),
        "home": _team(raw.get("team1")),
        "away": _team(raw.get("team2")),
        "halftime": halftime,
        "final": final,
        "score": final or latest,
        "goals": goals,
        "stadium": location.get("locationStadium"),
        "city": location.get("locationCity"),
        "updated": raw.get("lastUpdateDateTime"),
    }


def score_of(match: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    return match.get("score")


def has_team(match: Dict[str, Any], team_id: Any) -> bool:
    return team_id in (match["home"]["id"], match["away"]["id"])


def phase_of(match: Dict[str, Any], now: datetime) -> str:
    if match["finished"]:
        return PHASE_FULL
    kickoff = match["kickoff"]
    if kickoff is None:
        return PHASE_PRE
    elapsed = now - kickoff
    if elapsed.total_seconds() < 0:
        return PHASE_PRE
    if elapsed < FIRST_HALF_END:
        return PHASE_FIRST
    if elapsed < HALF_BREAK_END:
        return PHASE_HALF
    return PHASE_SECOND


def minute_of(match: Dict[str, Any], now: datetime) -> Optional[int]:
    """Estimated match minute; the source has no clock, so this is kickoff math."""
    phase = phase_of(match, now)
    if phase == PHASE_PRE or match["kickoff"] is None:
        return None
    if phase == PHASE_FULL:
        return 90
    elapsed = (now - match["kickoff"]).total_seconds() / 60
    if phase == PHASE_FIRST:
        return max(1, min(45, int(elapsed) + 1))
    if phase == PHASE_HALF:
        return 45
    if (now - match["kickoff"]) > LAST_MINUTE:
        return None
    return max(46, min(95, int(elapsed) + 1 - 15))


def clock_label(match: Dict[str, Any], now: datetime) -> str:
    """Human readable state: ``38'``, ``half-time``, ``full-time``, ``not started``."""
    phase = phase_of(match, now)
    if phase == PHASE_PRE:
        return "not started"
    if phase == PHASE_HALF:
        return "half-time"
    if phase == PHASE_FULL:
        return "full-time"
    minute = minute_of(match, now)
    return f"{minute}'" if minute else "running"


def format_score(match: Dict[str, Any]) -> str:
    score = score_of(match)
    if score is None:
        return "vs"
    return f"{score[0]}:{score[1]}"


def score_line(match: Dict[str, Any]) -> str:
    """``FC Schalke 04 0:1 Borussia Dortmund`` - the shape every embed uses."""
    return f"{match['home']['name']} {format_score(match)} {match['away']['name']}"


def _goal_key(goal: Dict[str, Any]) -> str:
    return str(goal["id"])


def apply_state(
    previous: Optional[Dict[str, Any]],
    match: Dict[str, Any],
    now: datetime,
    pre_minutes: int = 10,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Diff one match against its stored state.

    Returns the events worth posting and the state to persist. The first sight
    of a match that is already running posts nothing - the history is not a
    feed, and a restart must not replay every goal.
    """
    phase = phase_of(match, now)
    seen_goals = list((previous or {}).get("goals") or [])
    seen = set(seen_goals)
    previous_phase = (previous or {}).get("phase")
    pre_sent = bool((previous or {}).get("pre_sent"))
    first_sight = previous is None

    events: List[Dict[str, Any]] = []

    for goal in match["goals"]:
        key = _goal_key(goal)
        if key in seen:
            continue
        seen.add(key)
        seen_goals.append(key)
        if not first_sight:
            events.append({"type": "goal", "match": match, "goal": goal})

    if (
        phase == PHASE_PRE
        and pre_minutes
        and not pre_sent
        and match["kickoff"] is not None
    ):
        until = (match["kickoff"] - now).total_seconds() / 60
        if 0 <= until <= pre_minutes:
            events.append({"type": "pre", "match": match})
            pre_sent = True

    if previous_phase in (None, PHASE_PRE) and phase != PHASE_PRE:
        # A first sight of a match that is already running is not a kick-off:
        # the state was pruned, or the cog started mid-match.
        if previous is not None:
            events.append(
                {"type": "full" if phase == PHASE_FULL else "kickoff", "match": match}
            )
    elif previous_phase in RUNNING_PHASES and phase != previous_phase:
        if phase == PHASE_HALF:
            events.append({"type": "half", "match": match})
        elif phase == PHASE_FULL:
            events.append({"type": "full", "match": match})

    state = {
        "phase": phase,
        "goals": seen_goals,
        "pre_sent": pre_sent,
        "kickoff": match["kickoff"].isoformat() if match["kickoff"] else None,
    }
    return events, state


def pick_matchday(matches: Sequence[Dict[str, Any]], now: datetime) -> Optional[int]:
    """The matchday to poll: what runs now, else what starts within a few hours."""
    running = [
        match
        for match in matches
        if not match["finished"]
        and match["kickoff"] is not None
        and match["kickoff"] <= now <= match["kickoff"] + MATCH_WINDOW
    ]
    if running:
        return running[0]["matchday"]
    upcoming = sorted(
        (
            match
            for match in matches
            if not match["finished"]
            and match["kickoff"] is not None
            and match["kickoff"] > now
        ),
        key=lambda match: match["kickoff"],
    )
    if upcoming and upcoming[0]["kickoff"] - now <= timedelta(hours=6):
        return upcoming[0]["matchday"]
    return None


def latest_matchday(matches: Sequence[Dict[str, Any]]) -> Optional[int]:
    """Fallback when nothing is close: the last matchday that has a result."""
    played = [
        match["matchday"]
        for match in matches
        if match["finished"] and match["matchday"]
    ]
    if played:
        return max(played)
    upcoming = [match["matchday"] for match in matches if match["matchday"]]
    return min(upcoming) if upcoming else None


def next_poll_delay(
    matches: Sequence[Dict[str, Any]], now: datetime, live_seconds: int = 60
) -> int:
    """How long the ticker may sleep: tight while a match runs, loose otherwise."""
    # A fixture the source never flags as finished would otherwise keep the
    # ticker at the live interval forever.
    if any(
        phase_of(match, now) in RUNNING_PHASES
        and match["kickoff"] is not None
        and now <= match["kickoff"] + MATCH_WINDOW
        for match in matches
    ):
        return live_seconds
    soon = [
        match
        for match in matches
        if match["kickoff"] is not None
        and timedelta(0) <= match["kickoff"] - now <= timedelta(hours=2)
    ]
    if soon:
        return 300
    return 900


def fold(text: str) -> str:
    """Lowercase, accent-folded, punctuation-free form used for name matching."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    stripped = stripped.lower().replace("&", " and ")
    stripped = re.sub(r"[^a-z0-9]+", "", stripped)
    return stripped


def resolve_teams(
    query: str, teams: Sequence[Dict[str, Any]], limit: int = 6
) -> List[Dict[str, Any]]:
    """Rank the teams a user could have meant, best first."""
    wanted = fold(query)
    if not wanted:
        return []
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for team in teams:
        best = 0.0
        for name in (fold(team["name"]), fold(team.get("short") or "")):
            if not name:
                continue
            if name == wanted:
                score = 1.0
            elif name.startswith(wanted) or wanted in name:
                score = 0.9 if len(wanted) >= 4 else 0.55
            else:
                score = difflib.SequenceMatcher(None, wanted, name).ratio()
            best = max(best, score)
        if best >= 0.6:
            scored.append((best, team))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    if scored and scored[0][0] >= 0.95:
        return [scored[0][1]]
    return [team for _, team in scored[:limit]]


def standings(matches: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """League table computed from finished matches (3 points for a win)."""
    table: Dict[Any, Dict[str, Any]] = {}

    def row(team: Dict[str, Any]) -> Dict[str, Any]:
        return table.setdefault(
            team["id"],
            {
                "team": team["name"],
                "short": team.get("short") or team["name"],
                "played": 0,
                "won": 0,
                "drawn": 0,
                "lost": 0,
                "goals_for": 0,
                "goals_against": 0,
                "points": 0,
            },
        )

    for match in matches:
        score = score_of(match) if match["finished"] else None
        if score is None:
            continue
        home = row(match["home"])
        away = row(match["away"])
        home_goals, away_goals = score
        home["played"] += 1
        away["played"] += 1
        home["goals_for"] += home_goals
        home["goals_against"] += away_goals
        away["goals_for"] += away_goals
        away["goals_against"] += home_goals
        if home_goals > away_goals:
            home["won"] += 1
            away["lost"] += 1
            home["points"] += 3
        elif home_goals < away_goals:
            away["won"] += 1
            home["lost"] += 1
            away["points"] += 3
        else:
            home["drawn"] += 1
            away["drawn"] += 1
            home["points"] += 1
            away["points"] += 1

    rows = list(table.values())
    for entry in rows:
        entry["diff"] = entry["goals_for"] - entry["goals_against"]
    rows.sort(
        key=lambda entry: (
            -entry["points"],
            -entry["diff"],
            -entry["goals_for"],
            fold(entry["team"]),
        )
    )
    for position, entry in enumerate(rows, start=1):
        entry["position"] = position
    return rows

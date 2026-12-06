"""ESPN's keyless soccer endpoints: the event feed OpenLigaDB does not have.

OpenLigaDB knows goals and nothing else. ESPN's site API additionally carries
cards, substitutions, penalties and a full play-by-play commentary, plus the
real match clock instead of a kickoff estimate - and it is keyless as well.

It is an *undocumented* endpoint (the one ESPN's own web app calls), so it can
change without notice; every failure here degrades to "no extra events", never
to a broken feed.

Only events OpenLigaDB cannot deliver are normalised: goals, kickoff, half-time
and full-time stay with the primary source, so nothing is posted twice.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from .football import fold

log = logging.getLogger("red.freak_cogs.bundesliga.espn")

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer"
REQUEST_TIMEOUT = 15

#: OpenLigaDB league shortcut -> ESPN slug.
LEAGUE_SLUGS: Dict[str, str] = {
    "bl1": "ger.1",
    "bl2": "ger.2",
    "bl3": "ger.3",
}

#: A date's scoreboard is stable for hours, a live summary changes every minute.
BOARD_TTL = 900
SUMMARY_TTL = 25

#: Event kinds the feed carries, with the label used in the embed.
KIND_LABELS: Dict[str, str] = {
    "yellow": "Yellow card",
    "red": "Red card",
    "yellow_red": "Second yellow",
    "substitution": "Substitution",
    "penalty_missed": "Penalty missed",
    "var": "VAR",
}
KIND_ICONS: Dict[str, str] = {
    "yellow": "🟨",
    "red": "🟥",
    "yellow_red": "🟨🟥",
    "substitution": "🔁",
    "penalty_missed": "❌",
    "var": "📺",
}

_TEAM_PATTERNS = (
    re.compile(r"\(([^()]+)\) is shown"),
    re.compile(r"^Substitution, (.*?)\."),
    re.compile(r"\(([^()]+)\) (?:is|has|converts|misses)"),
)


class EspnError(Exception):
    """The ESPN endpoint could not be read."""


def kind_of(type_text: str) -> Optional[str]:
    """Map ESPN's event type text onto our kinds, or ``None`` if it is not ours.

    Goals are deliberately dropped: the primary source posts them with the
    German club names, and two goal messages would read as a bug.
    """
    text = (type_text or "").lower()
    if re.search(r"\bvar\b", text):
        return "var"
    if "goal" in text:
        return None
    if "red card" in text:
        return "yellow_red" if "yellow" in text else "red"
    if "yellow" in text:
        return "yellow"
    if "substitution" in text:
        return "substitution"
    if "penalty" in text and "miss" in text:
        return "penalty_missed"
    if re.search(r"\bvar\b", text):
        return "var"
    return None


def _team_text(text: str) -> Optional[str]:
    for pattern in _TEAM_PATTERNS:
        match = pattern.search(text or "")
        if match:
            return match.group(1).strip()
    return None


def normalise(
    summary: Dict[str, Any], home_name: str = "", away_name: str = ""
) -> List[Dict[str, Any]]:
    """Cards, substitutions and the like, sorted by the order ESPN reports them."""
    events: List[Dict[str, Any]] = []
    for entry in summary.get("keyEvents") or []:
        type_text = ((entry.get("type") or {}).get("text") or "").strip()
        kind = kind_of(type_text)
        if kind is None:
            continue
        players = [
            (participant.get("athlete") or {}).get("displayName")
            for participant in entry.get("participants") or []
        ]
        players = [name for name in players if name]
        text = (entry.get("text") or "").strip()
        if not players and not text:
            continue
        clock = ((entry.get("clock") or {}).get("displayValue") or "").strip()
        team = _team_text(text)
        side = None
        if team:
            # ESPN's own names do not always match the text ("Bayer Leverkusen"
            # in the scoreboard, "Bayer 04 Leverkusen" in the event line), so
            # score both clubs instead of comparing strings.
            scores = [
                (_overlap(fold(name), fold(team)), which)
                for name, which in ((home_name, "home"), (away_name, "away"))
                if name
            ]
            best = max(scores, default=(0.0, None))
            if best[0] >= 0.75:
                side = best[1]
        events.append(
            {
                "key": "|".join([kind, clock, ",".join(players), text[:60]]),
                "kind": kind,
                "label": KIND_LABELS[kind],
                "icon": KIND_ICONS[kind],
                "minute": clock,
                "players": players,
                "text": text,
                "team": team,
                "side": side,
            }
        )
    return events


def commentary_entries(summary: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Play-by-play lines (English), oldest first, deduplicated by sequence."""
    entries = []
    for entry in summary.get("commentary") or []:
        text = (entry.get("text") or "").strip()
        if not text:
            continue
        clock = ((entry.get("time") or {}).get("displayValue") or "").strip()
        sequence = entry.get("sequence")
        entries.append(
            {
                "key": f"c|{sequence if sequence is not None else clock + text[:40]}",
                "minute": clock,
                "text": text,
            }
        )
    return entries


class Espn:
    """Tiny client for the two endpoints the event feed needs."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self._boards: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
        self._summaries: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        self.last_error: Optional[str] = None

    @staticmethod
    def slug(league: str) -> Optional[str]:
        return LEAGUE_SLUGS.get(league)

    async def _get(self, path: str) -> Dict[str, Any]:
        try:
            async with self.session.get(
                BASE_URL + path, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            ) as response:
                if response.status != 200:
                    raise EspnError(f"{path} answered HTTP {response.status}")
                return await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as error:
            raise EspnError(f"{path}: {error}") from error

    async def board(self, league: str, date: datetime) -> List[Dict[str, Any]]:
        slug = self.slug(league)
        if slug is None:
            return []
        stamp = date.strftime("%Y%m%d")
        cached = self._boards.get((slug, stamp))
        if cached and time.monotonic() - cached[0] < BOARD_TTL:
            return cached[1]
        try:
            payload = await self._get(f"/{slug}/scoreboard?dates={stamp}")
        except EspnError as error:
            self.last_error = str(error)
            log.debug("ESPN board %s %s failed: %s", slug, stamp, error)
            return cached[1] if cached else []
        events = payload.get("events") or []
        self._boards[(slug, stamp)] = (time.monotonic(), events)
        self.last_error = None
        return events

    async def summary(self, league: str, event_id: str) -> Dict[str, Any]:
        slug = self.slug(league)
        if slug is None:
            return {}
        cached = self._summaries.get((slug, event_id))
        if cached and time.monotonic() - cached[0] < SUMMARY_TTL:
            return cached[1]
        try:
            payload = await self._get(f"/{slug}/summary?event={event_id}")
        except EspnError as error:
            self.last_error = str(error)
            log.debug("ESPN summary %s failed: %s", event_id, error)
            return cached[1] if cached else {}
        self._summaries[(slug, event_id)] = (time.monotonic(), payload)
        self.last_error = None
        return payload

    async def find_event(
        self, league: str, kickoff: datetime, home: str, away: str
    ) -> Optional[Dict[str, Any]]:
        """The ESPN event that belongs to one of our matches, with its two names."""
        events = await self.board(league, kickoff.astimezone(timezone.utc))
        best: Optional[Dict[str, Any]] = None
        best_score = 0.0
        for event in events:
            competitions = event.get("competitions") or [{}]
            competitors = competitions[0].get("competitors") or []
            names = {}
            for competitor in competitors:
                side = competitor.get("homeAway") or ""
                names[side] = (competitor.get("team") or {}).get("displayName") or ""
            wanted = fold(home) + fold(away)
            got = fold(names.get("home", "")) + fold(names.get("away", ""))
            score = _overlap(wanted, got)
            if score > best_score:
                best_score = score
                best = {
                    "id": str(event.get("id")),
                    "home": names.get("home", ""),
                    "away": names.get("away", ""),
                }
        if best is None or best_score < 0.5:
            return None
        return best


def _overlap(wanted: str, got: str) -> float:
    """Cheap name similarity: how much of the shorter folded name is shared."""
    if not wanted or not got:
        return 0.0
    shorter, longer = (wanted, got) if len(wanted) <= len(got) else (got, wanted)
    common = 0
    index = 0
    for char in shorter:
        found = longer.find(char, index)
        if found >= 0:
            common += 1
            index = found + 1
    return common / len(shorter)

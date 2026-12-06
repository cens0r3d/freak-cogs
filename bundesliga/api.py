"""OpenLigaDB client with an in-memory and on-disk cache.

OpenLigaDB is keyless and free, and it is the only public source that carries
Bundesliga scores live without an account. The trade-off is a community-fed
feed: updates arrive during a match but with a minute or two of lag, which is
why the cog estimates the match minute from the kickoff time instead of
trusting a clock the API does not send.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from .football import now_utc, season_for

log = logging.getLogger("red.freak_cogs.bundesliga.api")

BASE_URL = "https://api.openligadb.de"
REQUEST_TIMEOUT = 20

#: League shortcuts the cog offers, with the label shown in embeds.
LEAGUES: Dict[str, str] = {
    "bl1": "1. Bundesliga",
    "bl2": "2. Bundesliga",
    "bl3": "3. Liga",
}

#: A season's fixtures change rarely (postponements), the live matchday changes
#: every minute, so the two caches run on very different clocks.
SEASON_TTL = 1800
MATCHDAY_TTL = 15
DISK_VERSION = 1


class OpenLigaError(Exception):
    """The API could not be read; the message is safe to show a user."""


class OpenLigaDB:
    def __init__(
        self, session: aiohttp.ClientSession, cache_dir: Optional[Path] = None
    ) -> None:
        self.session = session
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._seasons: Dict[Tuple[str, int], Tuple[float, List[Dict[str, Any]]]] = {}
        self._matchdays: Dict[
            Tuple[str, int, int], Tuple[float, List[Dict[str, Any]]]
        ] = {}
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------ requests

    async def _get(self, path: str) -> Any:
        url = BASE_URL + path
        try:
            async with self.session.get(
                url, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            ) as response:
                if response.status != 200:
                    raise OpenLigaError(f"{path} answered HTTP {response.status}")
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise OpenLigaError(f"{path}: {error}") from error

    # ------------------------------------------------------------------ caching

    def _disk_path(self, name: str) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{name}.json"

    def _read_disk(self, name: str, max_age: float) -> Optional[List[Dict[str, Any]]]:
        path = self._disk_path(name)
        if path is None or not path.is_file():
            return None
        try:
            if time.time() - path.stat().st_mtime > max_age:
                return None
            with path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("version") != DISK_VERSION:
            return None
        matches = payload.get("matches")
        return matches if isinstance(matches, list) else None

    def _write_disk(self, name: str, matches: List[Dict[str, Any]]) -> None:
        path = self._disk_path(name)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(
                    {"version": DISK_VERSION, "matches": matches},
                    handle,
                    ensure_ascii=False,
                )
            temporary.replace(path)
        except OSError as error:
            log.debug("Could not write the fixture cache %s: %s", path, error)

    def clear(self) -> None:
        """Forget every cached payload, memory and disk alike."""
        self._seasons.clear()
        self._matchdays.clear()
        if self.cache_dir and self.cache_dir.is_dir():
            for path in self.cache_dir.glob("*.json"):
                try:
                    path.unlink()
                except OSError:
                    log.debug("Could not remove %s", path)

    # ------------------------------------------------------------------ endpoints

    async def season(
        self,
        league: str = "bl1",
        *,
        now: Optional[datetime] = None,
        fresh: bool = False,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """All fixtures of the season that is running at ``now``.

        Returns ``(season, matches)``. A season that has not been published yet
        answers with an empty list, so the previous season is tried once - that
        keeps the cog useful in July, before the new fixtures are out.
        """
        moment = now or now_utc()
        season = season_for(moment)
        matches = await self._season_payload(league, season, fresh=fresh)
        if not matches and not fresh:
            previous = season - 1
            older = await self._season_payload(league, previous, fresh=False)
            if older:
                return previous, older
        return season, matches

    async def _season_payload(
        self, league: str, season: int, *, fresh: bool = False
    ) -> List[Dict[str, Any]]:
        key = (league, season)
        cached = self._seasons.get(key)
        if not fresh and cached and time.monotonic() - cached[0] < SEASON_TTL:
            return cached[1]

        name = f"season-{league}-{season}"
        if not fresh:
            on_disk = self._read_disk(name, SEASON_TTL)
            if on_disk is not None:
                self._seasons[key] = (time.monotonic(), on_disk)
                return on_disk

        try:
            payload = await self._get(f"/getmatchdata/{league}/{season}")
        except OpenLigaError as error:
            self.last_error = str(error)
            log.warning(
                "OpenLigaDB fixtures for %s %s failed: %s", league, season, error
            )
            return cached[1] if cached else []

        matches = payload if isinstance(payload, list) else []
        self._seasons[key] = (time.monotonic(), matches)
        self._write_disk(name, matches)
        self.last_error = None
        return matches

    async def matchday(
        self,
        league: str,
        season: int,
        group: int,
        *,
        fresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Live payload of one matchday - the source of every score update."""
        key = (league, season, int(group))
        cached = self._matchdays.get(key)
        if not fresh and cached and time.monotonic() - cached[0] < MATCHDAY_TTL:
            return cached[1]

        try:
            payload = await self._get(f"/getmatchdata/{league}/{season}/{int(group)}")
        except OpenLigaError as error:
            self.last_error = str(error)
            log.warning(
                "OpenLigaDB matchday %s/%s/%s failed: %s", league, season, group, error
            )
            return cached[1] if cached else []

        matches = payload if isinstance(payload, list) else []
        self._matchdays[key] = (time.monotonic(), matches)
        self.last_error = None
        return matches

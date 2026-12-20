"""Async client for querying the logs.tf API to detect match completion."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import aiohttp

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LogResult:
    """Metadata for a completed match log uploaded to logs.tf."""

    log_id: int
    title: str
    map_name: str
    date: int

    @property
    def url(self) -> str:
        return f"https://logs.tf/{self.log_id}"


class LogsTfClient:
    """Polls logs.tf/api/v1/log for a match log matching a unique PUG title."""

    def __init__(
        self,
        base_url: str = "https://logs.tf",
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._external_session = session
        self._session: aiohttp.ClientSession | None = session

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
        return self._session

    async def close(self) -> None:
        if (
            self._external_session is None
            and self._session is not None
            and not self._session.closed
        ):
            await self._session.close()

    async def find_match_log(
        self,
        title: str,
        *,
        map_name: str | None = None,
        min_date: int = 0,
    ) -> LogResult | None:
        """Return the newest logs.tf entry matching `title` uploaded at/after `min_date`."""
        params: dict[str, str | int] = {"title": title, "limit": 5}
        if map_name:
            params["map"] = map_name

        try:
            session = await self._get_session()
            async with session.get(
                f"{self._base_url}/api/v1/log", params=params
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("logs.tf poll failed: %s", exc)
            return None

        if not isinstance(data, dict) or not data.get("success"):
            return None

        entries = data.get("logs")
        if not isinstance(entries, list):
            return None

        needle = title.lower()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_title = str(entry.get("title", ""))
            entry_date = int(entry.get("date", 0))
            if needle in entry_title.lower() and entry_date >= min_date:
                return LogResult(
                    log_id=int(entry["id"]),
                    title=entry_title,
                    map_name=str(entry.get("map", "")),
                    date=entry_date,
                )
        return None

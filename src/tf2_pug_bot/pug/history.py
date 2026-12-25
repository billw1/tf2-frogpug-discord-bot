"""Lightweight JSON persistence for cross-map Med Immunity & Med Priority."""

from __future__ import annotations

import json
from pathlib import Path


class PugHistoryStore:
    """Stores previous-map Medic user IDs and recently played maps per Discord guild."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, dict[str, object]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            self._data = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = raw
        except (OSError, json.JSONDecodeError):
            self._data = {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(self._data, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _guild_entry(self, guild_id: int) -> dict[str, object]:
        key = str(guild_id)
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            entry = {}
            self._data[key] = entry
        return entry

    def get_prev_med_ids(self, guild_id: int) -> set[int]:
        """Return the set of user IDs who played Medic on the previous map."""
        entry = self._data.get(str(guild_id), {})
        raw = entry.get("prev_med_ids", []) if isinstance(entry, dict) else []
        if not isinstance(raw, list):
            return set()
        return {int(uid) for uid in raw}

    def set_prev_med_ids(self, guild_id: int, med_ids: list[int]) -> None:
        """Persist the Medic user IDs from a completed PUG."""
        deduped = list(dict.fromkeys(int(uid) for uid in med_ids))
        entry = self._guild_entry(guild_id)
        entry["prev_med_ids"] = deduped
        self._save()

    def get_recent_maps(self, guild_id: int) -> list[str]:
        """Return recently played maps for the guild (most recent first)."""
        entry = self._data.get(str(guild_id), {})
        raw = entry.get("recent_maps", []) if isinstance(entry, dict) else []
        if not isinstance(raw, list):
            return []
        return [str(m).strip() for m in raw if str(m).strip()]

    def record_played_map(
        self, guild_id: int, map_name: str, *, max_entries: int = 10
    ) -> list[str]:
        """Prepend a completed map to the guild's recent-map history."""
        cleaned = map_name.strip()
        if not cleaned:
            return self.get_recent_maps(guild_id)
        recent = [cleaned, *self.get_recent_maps(guild_id)][: max(1, max_entries)]
        entry = self._guild_entry(guild_id)
        entry["recent_maps"] = recent
        self._save()
        return recent


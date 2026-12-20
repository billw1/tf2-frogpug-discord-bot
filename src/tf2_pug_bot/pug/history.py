"""Lightweight JSON persistence for cross-map Med Immunity & Med Priority."""

from __future__ import annotations

import json
from pathlib import Path


class PugHistoryStore:
    """Stores previous-map Medic user IDs per Discord guild."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, dict[str, list[int]]] = {}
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

    def get_prev_med_ids(self, guild_id: int) -> set[int]:
        """Return the set of user IDs who played Medic on the previous map."""
        entry = self._data.get(str(guild_id), {})
        return {int(uid) for uid in entry.get("prev_med_ids", [])}

    def set_prev_med_ids(self, guild_id: int, med_ids: list[int]) -> None:
        """Persist the Medic user IDs from a completed PUG."""
        deduped = list(dict.fromkeys(int(uid) for uid in med_ids))
        self._data[str(guild_id)] = {"prev_med_ids": deduped}
        self._save()

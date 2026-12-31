"""Async client for the au.serveme.tf JSON REST API."""

from __future__ import annotations

from datetime import datetime, timezone
import secrets
from typing import Any

import aiohttp

from tf2_pug_bot.pug.models import ServerInfo


class ServemeAPIError(RuntimeError):
    """Base exception for serveme.tf API failures."""


class ServemeAuthError(ServemeAPIError):
    """Raised when the serveme.tf API key is invalid or unauthorized."""


class NoServersAvailableError(ServemeAPIError):
    """Raised when no free servers are available for reservation."""


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def remaining_minutes(ends_at: datetime | None) -> float | None:
    """Return minutes remaining until `ends_at` (UTC), or None if unknown."""
    if ends_at is None:
        return None
    if ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    return (ends_at - datetime.now(timezone.utc)).total_seconds() / 60.0


def _pick_server(
    servers: list[dict[str, Any]], preferred_prefix: str
) -> dict[str, Any]:
    if not servers:
        raise NoServersAvailableError(
            "No available TF2 servers found on au.serveme.tf right now."
        )
    if preferred_prefix:
        needle = preferred_prefix.lower()
        for srv in servers:
            name = str(srv.get("name", "")).lower()
            if needle in name:
                return srv
    return servers[0]


def _pick_config_id(
    server_configs: list[dict[str, Any]], config_keyword: str, map_name: str
) -> int | None:
    if not server_configs:
        return None

    needle = config_keyword.lower().strip()
    if needle:
        for cfg in server_configs:
            filename = str(cfg.get("file", "")).lower()
            if needle in filename:
                return int(cfg["id"])

    # Fallback: match ozfortress / hl + gamemode keyword
    mode_hint = "koth" if map_name.lower().startswith("koth_") else "stopwatch"
    for cfg in server_configs:
        filename = str(cfg.get("file", "")).lower()
        if "hl" in filename and mode_hint in filename:
            return int(cfg["id"])
    return None


def _extract_sdr_info(
    res: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Extract finalized Valve SDR connect and SDR STV connect strings, ignoring 169.254.* placeholders."""
    sdr_ip = str(res.get("sdr_ip") or "").strip()
    sdr_port = res.get("sdr_port")
    sdr_tv_port = res.get("sdr_tv_port")
    tv_password = res.get("tv_password")

    if not sdr_ip or sdr_ip.startswith("169.254."):
        return None, None

    sdr_ip_and_port = f"{sdr_ip}:{sdr_port}" if sdr_port else None
    sdr_stv: str | None = None
    if sdr_tv_port:
        sdr_stv = f"connect {sdr_ip}:{sdr_tv_port}"
        if tv_password:
            sdr_stv += f"; password {tv_password}"
    return sdr_ip_and_port, sdr_stv


def _pick_whitelist_id(
    whitelists: list[dict[str, Any]], whitelist_keyword: str
) -> int | None:
    needle = whitelist_keyword.lower().strip()
    if not needle or not whitelists:
        return None
    for wl in whitelists:
        filename = str(wl.get("file", "")).lower()
        if needle in filename:
            return int(wl["id"])
    return None


class ServemeClient:
    """Async REST client for au.serveme.tf server reservations."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://au.serveme.tf",
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._external_session = session
        self._session: aiohttp.ClientSession | None = session

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            )
        return self._session

    async def close(self) -> None:
        if (
            self._external_session is None
            and self._session is not None
            and not self._session.closed
        ):
            await self._session.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = await self._get_session()
        async with session.request(
            method, url, headers=self._headers(), json=payload
        ) as resp:
            if resp.status in (401, 403):
                raise ServemeAuthError(
                    "au.serveme.tf rejected the API key (HTTP 401/403). "
                    "Make sure SERVEME_API_KEY was generated on au.serveme.tf."
                )
            if resp.status == 204:
                return {}
            try:
                data = await resp.json(content_type=None)
            except Exception as exc:
                text = await resp.text()
                raise ServemeAPIError(
                    f"serveme.tf returned non-JSON response (HTTP {resp.status}): {text[:200]}"
                ) from exc

            if resp.status >= 400:
                errors = (
                    data.get("reservation", {}).get("errors")
                    if isinstance(data, dict)
                    else None
                )
                detail = errors if errors else str(data)[:500]
                raise ServemeAPIError(
                    f"serveme.tf error (HTTP {resp.status}): {detail}"
                )
            if not isinstance(data, dict):
                raise ServemeAPIError(f"Unexpected serveme.tf payload: {data}")
            return data

    async def book_server(
        self,
        map_name: str,
        config_keyword: str,
        *,
        preferred_server_prefix: str = "",
        whitelist_keyword: str = "",
    ) -> ServerInfo:
        """Execute the 3-step serveme.tf reservation workflow."""
        if not self._api_key:
            raise ServemeAuthError("SERVEME_API_KEY is not configured.")

        # Step 1: Initialize reservation template
        new_data = await self._request_json(
            "GET", f"{self._base_url}/api/reservations/new"
        )
        res_template = new_data.get("reservation", {})
        starts_at = res_template.get("starts_at")
        ends_at = res_template.get("ends_at")
        find_url = new_data.get("actions", {}).get(
            "find_servers", f"{self._base_url}/api/reservations/find_servers"
        )

        # Step 2: Query available servers, configs, and whitelists
        find_data = await self._request_json(
            "POST",
            find_url,
            {"reservation": {"starts_at": starts_at, "ends_at": ends_at}},
        )
        server_choice = _pick_server(
            find_data.get("servers", []), preferred_server_prefix
        )
        config_id = _pick_config_id(
            find_data.get("server_configs", []), config_keyword, map_name
        )
        whitelist_id = _pick_whitelist_id(
            find_data.get("whitelists", []), whitelist_keyword
        )
        create_url = find_data.get("actions", {}).get(
            "create", f"{self._base_url}/api/reservations"
        )

        # Step 3: Create the reservation
        password = str(res_template.get("password") or "").strip() or secrets.token_hex(4)
        rcon = str(res_template.get("rcon") or "").strip() or secrets.token_hex(6)
        tv_password = str(res_template.get("tv_password") or "").strip() or "tv"

        reservation_payload: dict[str, Any] = {
            "starts_at": starts_at,
            "ends_at": ends_at,
            "server_id": server_choice["id"],
            "password": password,
            "rcon": rcon,
            "tv_password": tv_password,
            "first_map": map_name,
            "enable_plugins": True,
            "enable_demos_tf": True,
        }
        if config_id is not None:
            reservation_payload["server_config_id"] = config_id
        if whitelist_id is not None:
            reservation_payload["whitelist_id"] = whitelist_id

        created = await self._request_json(
            "POST", create_url, {"reservation": reservation_payload}
        )
        res = created.get("reservation", created)
        srv = res.get("server", server_choice)

        ip_and_port = str(srv.get("ip_and_port") or "")
        if not ip_and_port and srv.get("ip"):
            port = srv.get("port", 27015)
            ip_and_port = f"{srv['ip']}:{port}"

        tv_port = res.get("tv_port") or srv.get("tv_port")
        tv_password = res.get("tv_password")
        stv_connect: str | None = None
        if tv_port and ip_and_port:
            host = ip_and_port.rsplit(":", 1)[0]
            stv_connect = f"connect {host}:{tv_port}"
            if tv_password:
                stv_connect += f"; password {tv_password}"

        sdr_ip_and_port, sdr_stv_connect = _extract_sdr_info(res)

        return ServerInfo(
            reservation_id=int(res["id"]),
            server_name=str(srv.get("name", "AU TF2 Server")),
            ip_and_port=ip_and_port,
            password=str(res.get("password", "")),
            rcon=str(res.get("rcon", "")),
            ends_at=_parse_iso_datetime(res.get("ends_at")),
            stv_connect=stv_connect,
            sdr_ip_and_port=sdr_ip_and_port,
            sdr_stv_connect=sdr_stv_connect,
        )

    async def refresh_sdr_info(self, server: ServerInfo) -> bool:
        """Poll GET /api/reservations/{id} to populate finalized SDR info once booted."""
        try:
            data = await self._request_json(
                "GET", f"{self._base_url}/api/reservations/{server.reservation_id}"
            )
        except ServemeAPIError:
            return False

        res = data.get("reservation", data)
        sdr_ip_and_port, sdr_stv = _extract_sdr_info(res)
        updated = False
        if sdr_ip_and_port and sdr_ip_and_port != server.sdr_ip_and_port:
            server.sdr_ip_and_port = sdr_ip_and_port
            updated = True
        if sdr_stv and sdr_stv != server.sdr_stv_connect:
            server.sdr_stv_connect = sdr_stv
            updated = True
        return updated

    async def check_reservation(
        self, reservation_id: int
    ) -> tuple[bool, datetime | None]:
        """Return (is_running, ends_at) for an existing serveme.tf reservation."""
        try:
            data = await self._request_json(
                "GET", f"{self._base_url}/api/reservations/{reservation_id}"
            )
        except ServemeAPIError:
            return False, None

        res = data.get("reservation", data)
        ends_at = _parse_iso_datetime(res.get("ends_at"))
        if res.get("ended"):
            return False, ends_at
        status_str = str(res.get("status", "")).strip().lower()
        if status_str in {"ended", "ending"}:
            return False, ends_at
        return True, ends_at

    async def is_reservation_active(
        self, reservation_id: int, *, min_minutes_remaining: int = 20
    ) -> bool:
        """Check whether an existing serveme.tf reservation is still active."""
        running, ends_at = await self.check_reservation(reservation_id)
        if not running:
            return False
        rem = remaining_minutes(ends_at)
        if rem is not None and rem < min_minutes_remaining:
            return False
        return True

    async def extend_reservation(self, reservation_id: int) -> datetime | None:
        """Extend an active serveme.tf reservation via POST /api/reservations/{id}/extend.

        Returns the updated `ends_at` timestamp if included in the response, or None
        when the server returns an empty body (e.g. HTTP 204).
        """
        data = await self._request_json(
            "POST", f"{self._base_url}/api/reservations/{reservation_id}/extend"
        )
        res = data.get("reservation", data)
        if not isinstance(res, dict):
            return None
        return _parse_iso_datetime(res.get("ends_at"))

    async def end_reservation(self, reservation_id: int) -> None:
        """Release an active serveme.tf reservation early."""
        await self._request_json(
            "DELETE", f"{self._base_url}/api/reservations/{reservation_id}"
        )

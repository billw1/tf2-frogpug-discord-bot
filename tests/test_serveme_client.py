"""Unit tests for the au.serveme.tf REST API client using a local aiohttp server."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from aiohttp import web

from tf2_pug_bot.serveme.client import (
    NoServersAvailableError,
    ServemeAPIError,
    ServemeAuthError,
    ServemeClient,
    remaining_minutes,
)


async def _start_mock_serveme(
    routes: list[tuple[str, str, Any]],
) -> tuple[web.AppRunner, str]:
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://127.0.0.1:{port}"


async def test_book_server_koth_config_and_connect_string() -> None:
    ends_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    captured_create_payload: dict[str, Any] = {}
    base_holder: dict[str, str] = {}

    async def handle_new(request: web.Request) -> web.Response:
        assert request.headers.get("Authorization") == "Bearer test-key"
        return web.json_response(
            {
                "reservation": {
                    "starts_at": "2026-12-20T10:00:00+10:00",
                    "ends_at": ends_iso,
                },
                "actions": {
                    "find_servers": f"{base_holder['url']}/api/reservations/find_servers"
                },
            }
        )

    async def handle_find(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "servers": [
                    {"id": 10, "name": "AU Sydney #1", "ip_and_port": "103.1.2.3:27015"},
                    {"id": 11, "name": "AU Melbourne #2", "ip_and_port": "103.1.2.4:27015"},
                ],
                "server_configs": [
                    {"id": 101, "file": "ozfortress_hl_stopwatch"},
                    {"id": 102, "file": "ozfortress_hl_koth"},
                ],
                "whitelists": [],
                "actions": {"create": f"{base_holder['url']}/api/reservations"},
            }
        )

    async def handle_create(request: web.Request) -> web.Response:
        captured_create_payload.update(await request.json())
        return web.json_response(
            {
                "reservation": {
                    "id": 999,
                    "password": "hlpug",
                    "rcon": "secret_rcon",
                    "ends_at": ends_iso,
                    "tv_port": 27020,
                    "tv_password": "stvpw",
                    "server": {
                        "id": 11,
                        "name": "AU Melbourne #2",
                        "ip_and_port": "103.1.2.4:27015",
                    },
                }
            }
        )

    runner, base_url = await _start_mock_serveme(
        [
            ("GET", "/api/reservations/new", handle_new),
            ("POST", "/api/reservations/find_servers", handle_find),
            ("POST", "/api/reservations", handle_create),
        ]
    )
    base_holder["url"] = base_url
    client = ServemeClient(api_key="test-key", base_url=base_url)

    try:
        info = await client.book_server(
            "koth_product_final",
            "ozfortress_hl_koth",
            preferred_server_prefix="Melbourne",
        )
        assert info.reservation_id == 999
        assert info.server_name == "AU Melbourne #2"
        assert info.host == "103.1.2.4"
        assert info.port == 27015
        assert info.connect_string == "connect 103.1.2.4:27015; password hlpug"
        assert info.stv_connect == "connect 103.1.2.4:27020; password stvpw"
        assert info.rcon == "secret_rcon"
        assert captured_create_payload["reservation"]["server_config_id"] == 102
        assert captured_create_payload["reservation"]["first_map"] == "koth_product_final"
        assert captured_create_payload["reservation"]["password"]
        assert captured_create_payload["reservation"]["rcon"]
        assert "whitelist_id" not in captured_create_payload["reservation"]
    finally:
        await client.close()
        await runner.cleanup()


async def test_book_server_auth_error() -> None:
    async def handle_new(_: web.Request) -> web.Response:
        return web.json_response({"error": "denied"}, status=401)

    runner, base_url = await _start_mock_serveme(
        [("GET", "/api/reservations/new", handle_new)]
    )
    client = ServemeClient(api_key="bad-key", base_url=base_url)
    try:
        with pytest.raises(ServemeAuthError):
            await client.book_server("pl_upward_f12", "ozfortress_hl_stopwatch")
    finally:
        await client.close()
        await runner.cleanup()


async def test_book_server_no_servers_available() -> None:
    base_holder: dict[str, str] = {}

    async def handle_new(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "reservation": {
                    "starts_at": "2026-12-20T10:00:00Z",
                    "ends_at": "2026-12-20T12:00:00Z",
                },
                "actions": {
                    "find_servers": f"{base_holder['url']}/api/reservations/find_servers"
                },
            }
        )

    async def handle_find(_: web.Request) -> web.Response:
        return web.json_response({"servers": [], "server_configs": [], "whitelists": []})

    runner, base_url = await _start_mock_serveme(
        [
            ("GET", "/api/reservations/new", handle_new),
            ("POST", "/api/reservations/find_servers", handle_find),
        ]
    )
    base_holder["url"] = base_url
    client = ServemeClient(api_key="test-key", base_url=base_url)
    try:
        with pytest.raises(NoServersAvailableError):
            await client.book_server("pl_upward_f12", "ozfortress_hl_stopwatch")
    finally:
        await client.close()
        await runner.cleanup()


async def test_is_reservation_active_and_end_reservation() -> None:
    future = (datetime.now(timezone.utc) + timedelta(minutes=60)).isoformat()
    soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    deleted_ids: list[str] = []

    async def handle_get(request: web.Request) -> web.Response:
        rid = request.match_info["rid"]
        if rid == "500":
            return web.json_response(
                {"reservation": {"id": 500, "ended": False, "ends_at": future}}
            )
        if rid == "501":
            return web.json_response(
                {"reservation": {"id": 501, "ended": False, "ends_at": soon}}
            )
        if rid == "502":
            return web.json_response(
                {"reservation": {"id": 502, "ended": True, "ends_at": future}}
            )
        return web.json_response(
            {"reservation": {"id": 503, "status": "Ended", "ends_at": future}}
        )

    async def handle_delete(request: web.Request) -> web.Response:
        deleted_ids.append(request.match_info["rid"])
        return web.Response(status=204)

    runner, base_url = await _start_mock_serveme(
        [
            ("GET", "/api/reservations/{rid}", handle_get),
            ("DELETE", "/api/reservations/{rid}", handle_delete),
        ]
    )
    client = ServemeClient(api_key="test-key", base_url=base_url)
    try:
        assert await client.is_reservation_active(500) is True
        assert await client.is_reservation_active(501, min_minutes_remaining=20) is False
        assert await client.is_reservation_active(502) is False
        assert await client.is_reservation_active(503) is False
        await client.end_reservation(500)
        assert deleted_ids == ["500"]
    finally:
        await client.close()
        await runner.cleanup()


async def test_refresh_sdr_info_ignores_placeholder_and_updates_when_ready() -> None:
    calls = 0

    async def handle_get(_: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return web.json_response(
                {
                    "reservation": {
                        "id": 777,
                        "sdr_ip": "169.254.204.163",
                        "sdr_port": 42808,
                        "sdr_tv_port": 42809,
                        "tv_password": "tv",
                    }
                }
            )
        return web.json_response(
            {
                "reservation": {
                    "id": 777,
                    "sdr_ip": "162.254.199.22",
                    "sdr_port": 42808,
                    "sdr_tv_port": 42809,
                    "tv_password": "tv",
                }
            }
        )

    runner, base_url = await _start_mock_serveme(
        [("GET", "/api/reservations/777", handle_get)]
    )
    client = ServemeClient(api_key="test-key", base_url=base_url)
    from tf2_pug_bot.pug.models import ServerInfo

    srv = ServerInfo(
        reservation_id=777,
        server_name="AU #1",
        ip_and_port="ozfortress.serveme.tf:27015",
        password="hlpw",
        rcon="rconpw",
    )
    try:
        # 1st poll: 169.254.* placeholder should be ignored
        assert await client.refresh_sdr_info(srv) is False
        assert srv.sdr_connect_string is None

        # 2nd poll: real SDR IP populates both sdr_connect_string and sdr_stv_connect
        assert await client.refresh_sdr_info(srv) is True
        assert srv.sdr_connect_string == "connect 162.254.199.22:42808; password hlpw"
        assert srv.sdr_stv_connect == "connect 162.254.199.22:42809; password tv"
    finally:
        await client.close()
        await runner.cleanup()


async def test_check_and_extend_reservation() -> None:
    initial_end = datetime.now(timezone.utc) + timedelta(minutes=20)
    extended_end = initial_end + timedelta(hours=1)
    extended_ids: list[str] = []

    async def handle_get(request: web.Request) -> web.Response:
        rid = request.match_info["rid"]
        if rid == "600":
            return web.json_response(
                {"reservation": {"id": 600, "ended": False, "ends_at": initial_end.isoformat()}}
            )
        return web.json_response(
            {"reservation": {"id": int(rid), "ended": True, "ends_at": initial_end.isoformat()}}
        )

    async def handle_extend(request: web.Request) -> web.Response:
        rid = request.match_info["rid"]
        extended_ids.append(rid)
        if rid == "600":
            return web.json_response(
                {"reservation": {"id": 600, "ends_at": extended_end.isoformat()}}
            )
        if rid == "601":
            return web.Response(status=204)
        return web.json_response(
            {"reservation": {"errors": {"ends_at": ["cannot be extended"]}}},
            status=422,
        )

    runner, base_url = await _start_mock_serveme(
        [
            ("GET", "/api/reservations/{rid}", handle_get),
            ("POST", "/api/reservations/{rid}/extend", handle_extend),
        ]
    )
    client = ServemeClient(api_key="test-key", base_url=base_url)
    try:
        running, ends_at = await client.check_reservation(600)
        assert running is True
        assert ends_at is not None
        rem = remaining_minutes(ends_at)
        assert rem is not None and 18 <= rem <= 21

        new_end = await client.extend_reservation(600)
        assert new_end is not None
        assert new_end > ends_at
        assert extended_ids == ["600"]

        # 204 returns None cleanly
        assert await client.extend_reservation(601) is None

        # 422 raises ServemeAPIError
        with pytest.raises(ServemeAPIError):
            await client.extend_reservation(602)

        # Ended reservation returns running=False
        running_ended, _ = await client.check_reservation(603)
        assert running_ended is False
    finally:
        await client.close()
        await runner.cleanup()

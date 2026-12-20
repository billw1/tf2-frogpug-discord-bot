"""Unit tests for the logs.tf API client."""

from __future__ import annotations

from aiohttp import web

from tf2_pug_bot.serveme.logstf import LogsTfClient


async def _start_mock_logstf(payload: dict) -> tuple[web.AppRunner, str]:
    app = web.Application()

    async def handle_logs(_: web.Request) -> web.Response:
        return web.json_response(payload)

    app.router.add_get("/api/v1/log", handle_logs)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://127.0.0.1:{port}"


async def test_find_match_log_matches_title_and_min_date() -> None:
    payload = {
        "success": True,
        "results": 2,
        "total": 2,
        "logs": [
            {
                "id": 3899123,
                "title": "FrogPUG #999-1",
                "map": "koth_product_final",
                "date": 1766200500,
            },
            {
                "id": 3899000,
                "title": "FrogPUG #999-1",
                "map": "koth_product_final",
                "date": 1766100000,
            },
        ],
    }
    runner, base_url = await _start_mock_logstf(payload)
    client = LogsTfClient(base_url=base_url)
    try:
        found = await client.find_match_log(
            "FrogPUG #999-1",
            map_name="koth_product_final",
            min_date=1766200000,
        )
        assert found is not None
        assert found.log_id == 3899123
        assert found.url == "https://logs.tf/3899123"

        # Should ignore logs older than min_date
        missing = await client.find_match_log(
            "FrogPUG #999-1",
            map_name="koth_product_final",
            min_date=1766209999,
        )
        assert missing is None
    finally:
        await client.close()
        await runner.cleanup()


async def test_find_match_log_no_results() -> None:
    runner, base_url = await _start_mock_logstf(
        {"success": True, "results": 0, "total": 0, "logs": []}
    )
    client = LogsTfClient(base_url=base_url)
    try:
        assert await client.find_match_log("FrogPUG #1-1") is None
    finally:
        await client.close()
        await runner.cleanup()

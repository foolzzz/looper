"""A missing dashboard build is diagnosed without disrupting the API."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from looper.agents import http_server
from looper.db import tasks


@pytest.mark.parametrize("build", ["missing", "checkout", "packaged"])
def test_dashboard_startup_with_or_without_assets(tmp_path, monkeypatch, caplog, build):
    checkout = tmp_path / "web" / "dist"
    packaged = tmp_path / "looper" / "web" / "dashboard"
    monkeypatch.delenv("PYTEST_LOOPER_STATIC_DIR", raising=False)
    monkeypatch.setattr(http_server, "_CHECKOUT_DASHBOARD", checkout)
    monkeypatch.setattr(http_server, "_PACKAGED_DASHBOARD", packaged)
    monkeypatch.setattr(tasks, "status_counts", AsyncMock(return_value=[]))
    # A staged package must yield to a locally built dashboard in a checkout.
    if build != "missing":
        packaged.mkdir(parents=True)
        (packaged / "index.html").write_text("packaged dashboard", encoding="utf-8")
    if build == "checkout":
        checkout.mkdir(parents=True)
        (checkout / "index.html").write_text("checkout dashboard", encoding="utf-8")

    async def run():
        token = "operator_" + "a" * 32
        server = http_server.AgentHTTPServer(
            port=0, runtime_root=tmp_path, operator_token=token,
            web_adapter=SimpleNamespace(healthcheck=lambda: {}),
            task_router=SimpleNamespace(), supervisor=SimpleNamespace(agent_status=lambda: {}),
        )
        await server.start()
        try:
            await server.start()  # An already-listening server must not warn again.
            assert server._port not in (8767, 8791)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server._port}",
                                         headers={"Authorization": f"Bearer {token}"}) as client:
                for path in ("/", "/settings/models"):
                    response = await client.get(path)
                    if build == "missing":
                        assert response.status_code == 503
                        assert response.headers["content-type"].startswith("text/html")
                        assert "web/dist" in response.text
                        assert "npm run build --prefix web" in response.text
                    else:
                        assert response.status_code == 200
                        assert response.text == f"{build} dashboard"
                status = await client.post("/api/v1/system/status", json={})
                assert status.status_code == 200
                checks = [check for check in status.json()["result"]["checks"]
                          if check["id"] == "dashboard_assets"]
                health = await client.post("/api/v1/system/health", json={})
                assert health.status_code == 200
                assert health.json()["result"]["status"] == "ok"
                unknown = await client.get("/api/nonexistent")
                assert unknown.status_code == 404
                assert unknown.json() == {"error": "not found"}
            warnings = [record.message for record in caplog.records
                        if record.levelno == logging.WARNING and "Dashboard assets" in record.message]
            if build == "missing":
                assert len(checks) == len(warnings) == 1
                assert checks[0]["status"] == "warn"
                for directory in ("web/dist", "looper/web/dashboard"):
                    assert directory in checks[0]["detail"]
                    assert directory in warnings[0]
                assert "npm run build --prefix web" in checks[0]["fix"]
                assert "npm run build --prefix web" in warnings[0]
            else:
                assert checks == warnings == []
        finally:
            await server.stop()

    asyncio.run(run())

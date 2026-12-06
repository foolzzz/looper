"""Route one real Looper chat through a loopback-only synthetic provider."""

import asyncio
import json
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from fake_model_api import FakeModelAPI, ResponseScript, message_events


async def main():
    token = Path("/var/lib/looper/operator-token").read_text().strip()
    opener = build_opener(ProxyHandler({}))

    def request(path, body):
        req = Request(
            f"http://127.0.0.1:8767/api/v1/{path}",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with opener.open(req, timeout=10) as response:
            payload = json.load(response)
        assert payload["status"] == "ok", path
        return payload["result"]

    async def post(path, body):
        return await asyncio.to_thread(request, path, body)

    reply = "Synthetic Docker routing works."
    async with FakeModelAPI([ResponseScript(events=message_events(reply))]) as model:
        registry = await post("registry/view", {})
        runtime = next(row for row in registry["runtimes"] if row["type"] == "api")
        provider = (await post("provider_accounts/create", {
            "name": "Synthetic Docker provider", "vendor_type": "custom", "api_key": "test-key",
            "endpoints": [{"protocol": "anthropic-messages", "base_url": model.base_url}],
        }))["provider"]
        registered = (await post("ops/models/create", {
            "provider": provider["provider_id"], "protocol": "anthropic-messages",
            "name": "synthetic-docker[1m]", "efforts": [], "context_window": 1_000_000,
            "input_usd_per_mtok": 2, "output_usd_per_mtok": 4,
            "cache_read_usd_per_mtok": 0.5, "cache_write_usd_per_mtok": 3,
        }))["model"]
        profile = (await post("profiles/create", {
            "name": "Synthetic Docker Manager", "runtime_id": runtime["runtime_id"],
            "model_id": registered["model_id"],
        }))["profile"]
        await post("agent_settings/update_role", {
            "role": "manager", "values": {"profile_id": profile["profile_id"]},
        })
        session_id = "docker-smoke"
        await post("operator_chat/send", {
            "text": "Reply to the Docker smoke test.", "session_id": session_id, "message_id": session_id,
        })
        async with asyncio.timeout(30):
            while True:
                messages = (await post("operator_chat/messages", {"session_id": session_id}))["messages"]
                result = next((m for m in messages if m.get("message_id") == session_id + ":reply"), None)
                if result is not None:
                    assert reply in result["content"], result["content"]
                    break
                await asyncio.sleep(0.25)
        captured, = model.requests
        assert captured.path == "/v1/messages"
        assert captured.body["model"] == "synthetic-docker"


if __name__ == "__main__":
    asyncio.run(main())

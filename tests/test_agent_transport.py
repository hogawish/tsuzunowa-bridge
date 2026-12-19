import re

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sci_colanode_api.agent import AgentAuthMiddleware, router
from sci_colanode_api.config import Settings, get_settings


def test_scoped_transport_uses_only_the_current_bearer_and_fixed_server(monkeypatch):
    workspace = "w" * 28
    node = "n" * 28
    key_a = "tzn_agent_11111111-1111-4111-8111-111111111111." + "a" * 43
    key_b = "tzn_agent_22222222-2222-4222-8222-222222222222." + "b" * 43
    requests = []
    revoked = set()

    class ServerClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def request(self, method, url, *, headers, json, params):
            requests.append((method, url, headers, json, params))
            assert url.startswith("https://server.invalid/agent/v1/")
            token = headers["Authorization"].removeprefix("Bearer ")
            if token in revoked or (token == key_a and method == "POST"):
                return httpx.Response(403, json={"message": "denied"})
            if url.endswith("/append"):
                return httpx.Response(200, json={"revision": "2"})
            return httpx.Response(200, json={"id": node, "revision": "1"})

    monkeypatch.setenv("AGENT_SERVER_URL", "https://server.invalid")
    get_settings.cache_clear()
    monkeypatch.setattr("sci_colanode_api.agent.httpx.AsyncClient", ServerClient)
    app = FastAPI()
    app.add_middleware(AgentAuthMiddleware)
    app.include_router(router)
    client = TestClient(app)
    path = f"/agent/v1/workspaces/{workspace}/nodes/{node}/body"
    headers_a = {"Authorization": "Bearer " + key_a}
    headers_b = {"Authorization": "Bearer " + key_b}
    try:
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer sc_mcp_legacy"}).status_code == 401
        assert not requests
        assert client.get(path, headers=headers_a).status_code == 200
        assert client.post(path + "/append", headers=headers_a, json={"text": "test", "expectedRevision": "1"}).status_code == 403
        assert client.post(path + "/append", headers=headers_b, json={"text": "test", "expectedRevision": "1"}).json() == {"revision": "2"}
        revoked.add(key_b)
        assert client.get(path, headers=headers_b).status_code == 403
        assert client.get(path, headers=headers_a).status_code == 200
        assert [r[2]["Authorization"] for r in requests] == [
            headers_a["Authorization"], headers_a["Authorization"],
            headers_b["Authorization"], headers_b["Authorization"], headers_a["Authorization"],
        ]
        assert all(re.match(r"^https://server\.invalid/agent/v1/", req[1]) for req in requests)
    finally:
        get_settings.cache_clear()


def test_agent_server_config_uses_https_or_loopback():
    assert Settings(agent_server_url="https://server.invalid/prefix/").agent_server_url == "https://server.invalid/prefix"
    assert Settings(agent_server_url="http://127.0.0.1:18400").agent_server_url == "http://127.0.0.1:18400"
    import pytest
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Settings(agent_server_url="http://company.invalid")
    with pytest.raises(ValidationError):
        Settings(agent_server_url="https://user:password@company.invalid")

def test_agent_only_app_has_no_legacy_routes_or_sidecar(monkeypatch):
    from sci_colanode_api.main import create_app
    monkeypatch.setenv("AGENT_ONLY", "true")
    monkeypatch.setenv("AGENT_SERVER_URL", "https://server.invalid")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app, base_url="http://localhost:8786") as client:
            assert client.get("/").json()["mcp"] == "/agent/mcp/"
            assert client.get("/v1/workspaces").status_code == 404
            assert client.get("/admin").status_code == 404
            assert client.get("/agent/v1/session").status_code == 401
    finally:
        get_settings.cache_clear()


def test_scoped_mcp_calls_use_the_request_bearer(monkeypatch):
    from sci_colanode_api import agent
    from sci_colanode_api.main import create_app

    token = "tzn_agent_11111111-1111-4111-8111-111111111111." + "a" * 43
    seen = []

    async def upstream(method, path, **kwargs):
        seen.append((agent._agent_token.get(), method, path, kwargs.get('body')))
        return {"workspaceId": "w" * 28}

    monkeypatch.setenv("AGENT_ONLY", "true")
    monkeypatch.setenv("AGENT_SERVER_URL", "https://server.invalid")
    get_settings.cache_clear()
    monkeypatch.setattr(agent, "server_request", upstream)
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}
    try:
        with TestClient(create_app(), base_url="http://localhost:8786") as client:
            def message(method, params, request_id=None):
                payload = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    payload["id"] = request_id
                return client.post("/agent/mcp/", headers=headers, json=payload)

            init = message("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "1"}}, 1)
            assert init.status_code == 200
            message("notifications/initialized", {})
            called = message("tools/call", {"name": "tsuzunowa_agent_session", "arguments": {}}, 2)
            assert called.status_code == 200
            assert "workspaceId" in called.text
            created = message("tools/call", {"name": "tsuzunowa_agent_create_workspace", "arguments": {"name": "New Workspace"}}, 3)
            assert created.status_code == 200
            assert "workspaceId" in created.text
            invited = message("tools/call", {"name": "tsuzunowa_manage_invite", "arguments": {"workspace_id": "w" * 28, "email": "guest@example.test", "role": "guest"}}, 4)
            assert invited.status_code == 200
            assert "workspaceId" in invited.text
            assert seen == [
                ("Bearer " + token, "GET", "/session", None),
                ("Bearer " + token, "POST", "/workspaces", {"name": "New Workspace", "description": "", "avatar": "", "kind": "team"}),
                ("Bearer " + token, "POST", "/administration/workspaces/" + "w" * 28 + "/invitations", {"email": "guest@example.test", "role": "guest"}),
            ]
    finally:
        get_settings.cache_clear()

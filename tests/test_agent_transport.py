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


def test_scoped_tus_forwards_bytes_and_protocol_headers_without_redirect(monkeypatch):
    from sci_colanode_api import agent

    workspace, file_id = "w" * 28, "f" * 28
    key = "tzn_agent_11111111-1111-4111-8111-111111111111." + "a" * 43
    bearer = {"Authorization": "Bearer " + key, "Tus-Resumable": "1.0.0"}
    seen = []

    class ServerClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def request(self, method, url, *, headers, content):
            data = b""
            if content is not None:
                if isinstance(content, bytes):
                    data = content
                else:
                    async for chunk in content:
                        data += chunk
            seen.append((method, url, headers, data))
            if method == "POST":
                return httpx.Response(201, headers={"Location": "https://server.invalid/private",
                                                       "Tus-Resumable": "1.0.0"})
            if method == "HEAD":
                return httpx.Response(200, headers={"Upload-Offset": "3", "Upload-Length": "6"})
            if method == "PATCH":
                return httpx.Response(204, headers={"Upload-Offset": "6"})
            return httpx.Response(403)

    monkeypatch.setenv("AGENT_SERVER_URL", "https://server.invalid")
    get_settings.cache_clear()
    monkeypatch.setattr(agent.httpx, "AsyncClient", ServerClient)
    app = FastAPI()
    app.add_middleware(AgentAuthMiddleware)
    app.include_router(router)
    path = f"/agent/v1/workspaces/{workspace}/files/{file_id}/tus"
    try:
        with TestClient(app) as client:
            assert client.post(path, headers={"Tus-Resumable": "1.0.0"}).status_code == 401
            created = client.post(path, headers={**bearer, "Upload-Length": "6"})
            assert created.status_code == 201
            assert created.headers["location"] == path
            head = client.head(path, headers=bearer)
            assert head.headers["upload-offset"] == "3"
            assert head.headers["upload-length"] == "6"
            patch = client.patch(path, headers={**bearer, "Upload-Offset": "3",
                                 "Content-Type": "application/offset+octet-stream",
                                 "Upload-Metadata": "untrusted", "X-Untrusted": "value"},
                                 content=b"xyz")
            assert patch.status_code == 204
            assert patch.headers["upload-offset"] == "6"
            assert client.delete(path, headers=bearer).status_code == 403
        assert len(seen) == 4
        assert all(request[1] == "https://server.invalid" + path for request in seen)
        assert all(request[2]["Authorization"] == bearer["Authorization"] for request in seen)
        assert seen[2][3] == b"xyz"
        assert seen[2][2]["upload-offset"] == "3"
        assert "upload-metadata" not in seen[2][2]
        assert "x-untrusted" not in seen[2][2]
    finally:
        get_settings.cache_clear()


def test_scoped_mcp_upload_and_body_reference_use_same_bearer(monkeypatch):
    import base64
    import hashlib
    import json
    from fastapi import HTTPException, Response
    from sci_colanode_api import agent
    from sci_colanode_api.main import create_app

    token = "tzn_agent_11111111-1111-4111-8111-111111111111." + "a" * 43
    workspace, parent = "w" * 28, "p" * 28
    file_id = None
    initial_digest = hashlib.sha256(b"example").hexdigest()
    offset = 3
    create_count = 0
    seen = []

    async def upstream(method, path, **kwargs):
        nonlocal create_count
        seen.append((agent._agent_token.get(), method, path, kwargs.get("body")))
        if path.endswith("/body/files"):
            return {"revision": "2"}
        if method == "POST":
            create_count += 1
            assert kwargs["body"]["fileId"] == file_id
            if kwargs["body"]["sha256"] != initial_digest:
                raise HTTPException(409, "Different content")
            if create_count == 1:
                raise HTTPException(502, "Simulated lost creation response")
            return {"id": file_id}
        return {"id": file_id, "status": 1}

    async def tus(method, path, incoming_headers, content=None):
        nonlocal offset
        seen.append((agent._agent_token.get(), method, path, content))
        if method == "HEAD":
            return Response(status_code=200, headers={"Upload-Offset":str(offset),"Upload-Length":"7"})
        assert method == "PATCH" and incoming_headers["upload-offset"] == "3"
        offset += len(content)
        return Response(status_code=204, headers={"Upload-Offset":str(offset)})

    monkeypatch.setenv("AGENT_ONLY", "true")
    monkeypatch.setenv("AGENT_SERVER_URL", "https://server.invalid")
    get_settings.cache_clear()
    monkeypatch.setattr(agent, "server_request", upstream)
    monkeypatch.setattr(agent, "_tus_request", tus)
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}

    def tool_result(response):
        assert response.status_code == 200
        raw = response.text
        line = next((line[6:] for line in raw.splitlines() if line.startswith("data: ")), raw)
        return json.loads(line)["result"]

    try:
        with TestClient(create_app(), base_url="http://localhost:8786") as client:
            def call(method, params, request_id=None):
                payload = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    payload["id"] = request_id
                return client.post("/agent/mcp/", headers=headers, json=payload)

            assert call("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "1"}}, 1).status_code == 200
            call("notifications/initialized", {})
            allocated = tool_result(call("tools/call",{"name":"tsuzunowa_agent_allocate_file_id","arguments":{}},2))
            file_id = json.loads(allocated["content"][0]["text"])["id"]
            assert agent._file_id_pattern.fullmatch(file_id)
            args = {"workspace_id": workspace, "parent_id": parent, "file_id":file_id,"name": "test.txt",
                    "mime_type": "text/plain", "data_base64": base64.b64encode(b"example").decode()}
            lost = tool_result(call("tools/call", {"name":"tsuzunowa_agent_upload_file","arguments":args},3))
            assert json.loads(lost["content"][0]["text"]) == {"id":file_id,"status":"pending","httpStatus":502}
            value = tool_result(call("tools/call", {"name": "tsuzunowa_agent_upload_file",
                                                    "arguments": args}, 4))
            assert json.loads(value["content"][0]["text"]) == {"id": file_id, "status": "ready", "size": 7}
            retried = tool_result(call("tools/call",{"name":"tsuzunowa_agent_upload_file","arguments":args},5))
            assert json.loads(retried["content"][0]["text"]) == {"id":file_id,"status":"ready","size":7}
            embedded = tool_result(call("tools/call", {"name": "tsuzunowa_agent_append_file",
                                                       "arguments": {"workspace_id": workspace, "node_id": parent,
                                                                     "file_id": file_id, "expected_revision": None}}, 6))
            assert json.loads(embedded["content"][0]["text"]) == {"revision": "2"}
            args["data_base64"] = base64.b64encode(b"changed").decode()
            conflict = tool_result(call("tools/call",{"name":"tsuzunowa_agent_upload_file","arguments":args},7))
            assert conflict["isError"] is True
            args["data_base64"] = "invalid!"
            denied = tool_result(call("tools/call", {"name": "tsuzunowa_agent_upload_file",
                                                     "arguments": args}, 8))
            assert denied["isError"] is True
        assert [entry[1] for entry in seen] == ["POST","POST","HEAD","PATCH","GET","POST","HEAD","GET","POST","POST"]
        assert all(request[0] == "Bearer " + token for request in seen)
        assert seen[3][3] == b"mple"
        assert seen[8][3] == {"fileId": file_id, "expectedRevision": None}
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

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sci_colanode_api import agent
from sci_colanode_api.config import get_settings
from sci_colanode_api.main import create_app

WORKSPACE, NODE, BLOCK = "w" * 28, "n" * 28, "b" * 28
BEARER = "Bearer tzn_agent_11111111-1111-4111-8111-111111111111." + "a" * 43
PREFIX = f"https://server.invalid/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}"
BLOCKS = [{"type": "paragraph", "text": ["a ", {"text": "b", "bold": True}]}]


@pytest.fixture
def server(monkeypatch):
    """A Tsuzunowa server that records requests and gives a prepared answer."""

    class Server:
        answer = httpx.Response(200, json={"revision": "2"})
        requests = []

    state = Server()
    state.requests = []
    state.params = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def request(self, method, url, *, headers, json, params):
            assert headers == {"Authorization": BEARER}
            state.requests.append((method, url, json))
            state.params.append(params)
            return state.answer

    monkeypatch.setenv("AGENT_ONLY", "true")
    monkeypatch.setenv("AGENT_SERVER_URL", "https://server.invalid")
    get_settings.cache_clear()
    monkeypatch.setattr(agent.httpx, "AsyncClient", Client)
    with TestClient(create_app(), base_url="http://localhost:8786") as client:
        state.client = client
        yield state
    get_settings.cache_clear()


def call_mcp(server, method, params):
    response = server.client.post(
        "/agent/mcp/",
        headers={"Authorization": BEARER, "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200
    raw = response.text
    line = next((line[6:] for line in raw.splitlines() if line.startswith("data: ")), raw)
    return json.loads(line)["result"]


def call_tool(server, tool, /, **arguments):
    return call_mcp(server, "tools/call", {
        "name": "tsuzunowa_agent_" + tool, "arguments": {"workspace_id": WORKSPACE, **arguments}})


VIEW = {"layout": "board", "name": "Board", "groupBy": "Status"}
FIELDS = [{"type": "select", "name": "Status", "options": ["Open"]}]
RECORDS = [{"name": "Row", "values": {"Hours": 2.5, "Done": True, "Tags": ["A"], "Due": None}}]

UPDATES = [{"id": BLOCK, "expectedRevision": "1", "values": {"Due": None, "Hours": 1}}]


@pytest.mark.parametrize("tool, arguments, expected", [
    ("append_blocks", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": None},
     ("POST", "/body/blocks", {"expectedRevision": None, "blocks": BLOCKS, "after": "end"})),
    ("append_blocks", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1", "after": BLOCK},
     ("POST", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS, "after": BLOCK})),
    ("replace_blocks", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1", "first_block_id": BLOCK},
     ("PATCH", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS, "firstBlockId": BLOCK})),
    ("delete_blocks", {"node_id": NODE, "expected_revision": "1", "first_block_id": BLOCK, "last_block_id": NODE},
     ("PATCH", "/body/blocks",
      {"expectedRevision": "1", "blocks": [], "firstBlockId": BLOCK, "lastBlockId": NODE})),
    ("replace_body", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1"},
     ("PUT", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS})),
    ("create_database", {"parent_id": NODE, "name": "Work", "fields": FIELDS},
     ("POST", "/databases", {"name": "Work", "fields": FIELDS})),
    ("create_database", {"parent_id": NODE, "name": "Work", "fields": FIELDS, "views": [VIEW]},
     ("POST", "/databases", {"name": "Work", "fields": FIELDS, "views": [VIEW]})),
    ("create_records", {"database_id": NODE, "records": RECORDS},
     ("POST", "/records", {"records": RECORDS})),
    ("update_records", {"database_id": NODE, "records": UPDATES},
     ("PATCH", "/records", {"records": UPDATES})),
    ("list_records", {"database_id": NODE}, ("GET", "/records", None)),
    ("set_record_values", {"record_id": NODE, "expected_revision": "1", "values": {"Due": None, "Hours": 1}},
     ("PATCH", "/values", {"expectedRevision": "1", "values": {"Due": None, "Hours": 1}})),
    ("create_view", {"database_id": NODE, "view": VIEW}, ("POST", "/views", {"view": VIEW})),
    ("list_views", {"database_id": NODE}, ("GET", "/views", None)),
])
def test_tools_and_rest_send_the_same_request(server, tool, arguments, expected):
    method, path, body = expected
    called = call_tool(server, tool, **arguments)
    assert not called.get("isError"), called
    assert json.loads(called["content"][0]["text"]) == {"revision": "2"}

    rest = server.client.request(
        method, f"/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}{path}",
        headers={"Authorization": BEARER}, json=body)
    assert rest.status_code == 200
    assert server.requests == [(method, PREFIX + path, body)] * 2


def test_rows_are_read_in_pages(server):
    assert not call_tool(server, "list_records", database_id=NODE, after=BLOCK, limit=5,
                         include_archived=True).get("isError")
    assert not call_tool(server, "list_records", database_id=NODE).get("isError")
    assert server.params == [{"after": BLOCK, "limit": 5, "includeArchived": "true"}, {}]
    assert call_tool(server, "list_records", database_id=NODE, after="../x")["isError"] is True
    assert len(server.requests) == 2


def test_too_many_requests_say_how_long_to_wait(server):
    server.answer = httpx.Response(429, json={"message": "x"}, headers={"Retry-After": "41"})
    refused = call_tool(server, "list_records", database_id=NODE)
    assert refused["isError"] is True
    assert "Wait 41 seconds" in refused["content"][0]["text"]
    rest = server.client.get(f"/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}/records",
                             headers={"Authorization": BEARER})
    assert (rest.status_code, rest.headers["Retry-After"]) == (429, "41")

    server.answer = httpx.Response(429, headers={"Retry-After": "soon <b>"})
    refused = call_tool(server, "list_records", database_id=NODE)["content"][0]["text"]
    assert "(429)" in refused and "soon" not in refused


def test_a_correctable_refusal_says_what_to_correct(server):
    server.answer = httpx.Response(422, json={
        "message": "Nothing was written.",
        "errors": [{"path": "blocks[0].type", "message": "Unknown block type"}, "ignored"],
    })
    refused = call_tool(server, "append_blocks", node_id=NODE, blocks=BLOCKS, expected_revision=None)
    assert refused["isError"] is True
    text = refused["content"][0]["text"]
    assert "Agent operation denied or unavailable (422)" in text
    assert "blocks[0].type: Unknown block type" in text
    rest = server.client.post(
        f"/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}/body/blocks",
        headers={"Authorization": BEARER}, json={"expectedRevision": None, "blocks": BLOCKS})
    assert rest.status_code == 422
    assert "blocks[0].type" in rest.json()["detail"]


@pytest.mark.parametrize("status, answer, expected, hidden", [
    (404, {"message": "Route POST:/agent/v1/x not found"}, "Update the server", "Route POST"),
    (404, {"message": "Agent access unavailable."}, "(404)", "Update the server"),
    (409, {"message": "Document revision changed."}, "Read it again", None),
    (403, {"message": "secret reason"}, "(403)", "secret reason"),
    (500, {"message": "secret reason"}, "(502)", "secret reason"),
    (422, {"message": "x" * 5000, "errors": [{"path": "p" * 5000, "message": "m" * 5000}] * 50}, "(422)", "x" * 301),
    (422, ["unexpected"], "(422)", "unexpected"),
])
def test_other_refusals_stay_short(server, status, answer, expected, hidden):
    server.answer = httpx.Response(status, json=answer)
    refused = call_tool(server, "append_blocks", node_id=NODE, blocks=BLOCKS, expected_revision=None)
    text = refused["content"][0]["text"]
    assert refused["isError"] is True
    assert expected in text
    assert hidden is None or hidden not in text
    assert len(text) < 32_000


def test_nothing_is_sent_for_an_empty_replacement_or_a_wrong_id(server):
    empty = call_tool(server, "replace_blocks", node_id=NODE, blocks=[], expected_revision="1", first_block_id=BLOCK)
    assert empty["isError"] is True
    wrong = call_tool(server, "append_blocks", node_id="../x", blocks=BLOCKS, expected_revision=None)
    assert wrong["isError"] is True
    assert server.requests == []


@pytest.mark.parametrize("method, path, body, wrong", [
    ("POST", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS}, {"After": BLOCK}),
    ("PATCH", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS, "firstBlockId": BLOCK},
     {"lastBlockID": NODE}),
    ("PUT", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS}, {"firstBlockId": BLOCK}),
    ("POST", "/databases", {"name": "Work"}, {"Fields": FIELDS}),
    ("POST", "/records", {"records": RECORDS}, {"record": RECORDS}),
    ("PATCH", "/values", {"expectedRevision": "1", "values": {"Hours": 1}}, {"Name": "Row"}),
    ("POST", "/views", {"view": VIEW}, {"name": "Board"}),
])
def test_rest_sends_nothing_when_a_name_is_unknown(server, method, path, body, wrong):
    def send(value):
        return server.client.request(
            method, f"/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}{path}",
            headers={"Authorization": BEARER}, json=value)

    refused = send({**body, **wrong})
    assert refused.status_code == 422
    assert next(iter(wrong)) in refused.text
    assert server.requests == []
    assert send(body).status_code == 200
    assert len(server.requests) == 1


@pytest.mark.parametrize("tool, arguments, wrong", [
    ("append_blocks", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1"}, {"After": BLOCK}),
    ("replace_blocks", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1", "first_block_id": BLOCK},
     {"last_block_ID": NODE}),
    ("delete_blocks", {"node_id": NODE, "expected_revision": "1", "first_block_id": BLOCK}, {"lastBlockId": NODE}),
    ("replace_body", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1"}, {"first_block_id": BLOCK}),
    ("create_database", {"parent_id": NODE, "name": "Work", "fields": FIELDS}, {"view": [VIEW]}),
    ("create_records", {"database_id": NODE, "records": RECORDS}, {"record": RECORDS}),
    ("set_record_values", {"record_id": NODE, "expected_revision": "1", "name": "Row"}, {"value": {"Hours": 1}}),
    ("create_view", {"database_id": NODE, "view": VIEW}, {"name": "Board"}),
])
def test_tools_send_nothing_when_a_name_is_unknown(server, tool, arguments, wrong):
    refused = call_tool(server, tool, **arguments, **wrong)
    assert refused.get("isError") is True
    assert next(iter(wrong)) in refused["content"][0]["text"]
    assert server.requests == []
    assert not call_tool(server, tool, **arguments).get("isError")
    assert len(server.requests) == 1


def test_every_tool_describes_itself(server):
    tools = {tool["name"]: tool for tool in call_mcp(server, "tools/list", {})["tools"]}
    blocks = tools["tsuzunowa_agent_append_blocks"]["description"]
    for name in ("paragraph", "bulletList", "taskList", "container", "toggle", "table", "columnList", "database"):
        assert name in blocks
    assert "tsuzunowa_agent_append_text" in tools
    assert "tsuzunowa_agent_update_record" in tools

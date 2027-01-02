"""A lock is not a stale revision: trying again cannot help, unlocking can."""

import json

import httpx
import pytest
from test_agent_rich_content import (
    BEARER,
    BLOCK,
    BLOCKS,
    NODE,
    UPDATES,
    WORKSPACE,
    call_mcp,
    call_tool,
    server,  # noqa: F401 - a fixture
)

LOCKED = {"locked": True, "message": "Nothing was written. This page is locked."}
STALE = "The content changed since it was read. Read it again and use its new revision"

SINGLE_WRITES = [
    ("set_record_values", {"record_id": NODE, "expected_revision": "1", "values": {"Hours": 1}},
     "PATCH", "/values", {"expectedRevision": "1", "values": {"Hours": 1}}),
    ("update_record", {"record_id": NODE, "expected_revision": "1", "name": "Row"},
     "PATCH", "/record", {"expectedRevision": "1", "name": "Row"}),
    ("rename_node", {"node_id": NODE, "expected_revision": "1", "name": "Row"},
     "PATCH", "/name", {"expectedRevision": "1", "name": "Row"}),
    ("append_blocks", {"node_id": NODE, "blocks": BLOCKS, "expected_revision": "1"},
     "POST", "/body/blocks", {"expectedRevision": "1", "blocks": BLOCKS}),
]


def refuse(server, answer, tool, arguments, method, path, body):  # noqa: F811
    """Send one write as a tool and over REST, and give both refusals."""
    server.answer = httpx.Response(409, json=answer)
    called = call_tool(server, tool, **arguments)
    assert called["isError"] is True
    rest = server.client.request(
        method, f"/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}{path}",
        headers={"Authorization": BEARER}, json=body)
    assert rest.status_code == 409
    assert len(server.requests) == 2
    return called["content"][0]["text"], rest.json()


@pytest.mark.parametrize("write", SINGLE_WRITES, ids=lambda write: write[0])
def test_a_locked_target_asks_for_a_person_to_unlock_it(server, write):  # noqa: F811
    text, rest = refuse(server, LOCKED, *write)
    assert rest["locked"] is True
    for answer in (text, rest["detail"]):
        assert "Nothing was written" in answer
        assert "locked" in answer
        assert "unlock it in the app" in answer
        assert "again does not help" in answer
        assert "new revision" not in answer
    assert "(409)" in text


@pytest.mark.parametrize("write", SINGLE_WRITES, ids=lambda write: write[0])
@pytest.mark.parametrize("answer", [
    {"message": "Record revision changed."},
    {"message": "This is locked.", "locked": False},
    {"message": "This is locked.", "locked": "true"},
    ["locked"],
], ids=["older server", "not locked", "not a boolean", "not an object"])
def test_a_stale_revision_is_answered_as_before(server, answer, write):  # noqa: F811
    text, rest = refuse(server, answer, *write)
    assert text.endswith(STALE)
    assert rest == {"detail": STALE}


def test_a_batch_passes_on_which_rows_are_locked(server):  # noqa: F811
    answer = {"records": [
        {"id": BLOCK, "status": "locked"},
        {"id": NODE, "status": "updated", "revision": "2"},
        {"id": WORKSPACE, "status": "conflict"},
    ]}
    server.answer = httpx.Response(200, json=answer)
    called = call_tool(server, "update_records", database_id=NODE, records=UPDATES)
    assert not called.get("isError")
    assert json.loads(called["content"][0]["text"]) == answer
    rest = server.client.patch(
        f"/agent/v1/workspaces/{WORKSPACE}/nodes/{NODE}/records",
        headers={"Authorization": BEARER}, json={"records": UPDATES})
    assert (rest.status_code, rest.json()) == (200, answer)


def test_the_batch_tool_explains_every_status(server):  # noqa: F811
    tools = {tool["name"]: tool for tool in call_mcp(server, "tools/list", {})["tools"]}
    description = tools["tsuzunowa_agent_update_records"]["description"]
    for status in ("updated", "unchanged", "conflict", "locked", "archived", "unavailable"):
        assert f"- {status}:" in description

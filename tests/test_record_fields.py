import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from sci_colanode_api.mcp import tools


def test_record_fields_without_sdk_coercion():
    assert tools._record_fields('{"Done": false}') == {"Done": False}
    assert tools._record_fields({}) == {}
    assert tools._record_fields(None) is None
    with pytest.raises(ValueError):
        tools._record_fields("[]")


@pytest.mark.parametrize("as_string", [False, True])
def test_record_fields_round_trip(monkeypatch, as_string):
    row = {}

    async def create(database_id, name, fields):
        row.update(fields)
        return {"id": "row"}

    async def update(record_id, name, fields):
        row.update(fields)
        return row

    monkeypatch.setattr(tools, "ensure_sidecar", AsyncMock())
    monkeypatch.setattr(tools, "get_sidecar", lambda: AsyncMock())
    monkeypatch.setattr(tools.records, "create_record", create)
    monkeypatch.setattr(tools.records, "update_record", update)
    monkeypatch.setattr(tools.records, "get_record", AsyncMock(return_value=row))
    server = tools.create_mcp()

    async def check():
        for action, args in [
            ("create", {"database_id": "db", "name": "Example"}),
            ("update", {"record_id": "row"}),
        ]:
            fields = {"Email": f"{action}@example.invalid"}
            args["fields_json"] = json.dumps(fields) if as_string else fields
            await server.call_tool(f"colanode_{action}_record", args)
            result = await server.call_tool("colanode_get_record", {"record_id": "row"})
            assert json.loads(result.content[0].text) == fields

    asyncio.run(check())

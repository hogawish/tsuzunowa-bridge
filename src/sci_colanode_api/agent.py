"""Server-authorized Agent API transport. The scoped bearer never reaches the sidecar."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from contextvars import ContextVar
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from sci_colanode_api import __version__
from sci_colanode_api.config import get_settings

_agent_token: ContextVar[str | None] = ContextVar("tsuzunowa_agent_token", default=None)
_token_pattern = re.compile(r"Bearer tzn_(?:agent|manage)_[0-9a-f-]{36}\.[A-Za-z0-9_-]{43}")
_id_pattern = re.compile(r"[a-z0-9]{28}")
_file_id_pattern = re.compile(r"[0-7][0-9a-hjkmnp-tv-z]{25}fi")
router = APIRouter(prefix="/agent/v1")


class AgentAuthMiddleware:
    """Bind the request's bearer to the dedicated REST/MCP transport."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        is_agent = path.startswith("/agent/v1/") or path in {"/agent/mcp", "/agent/mcp/"}
        if scope["type"] != "http" or not is_agent:
            await self.app(scope, receive, send)
            return
        auth = dict(scope.get("headers", [])).get(b"authorization", b"").decode("latin-1")
        if not _token_pattern.fullmatch(auth):
            response = Response(status_code=401, headers={"Cache-Control": "private, no-store"})
            await response(scope, receive, send)
            return
        token = _agent_token.set(auth)
        async def private_send(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                message = {**message, "headers": headers + [(b"cache-control", b"private, no-store")]}
            await send(message)
        try:
            await self.app(scope, receive, private_send)
        finally:
            _agent_token.reset(token)


def _id(value: str) -> str:
    if not _id_pattern.fullmatch(value):
        raise HTTPException(400, "Invalid Tsuzunowa ID")
    return value


def _client_and_url(path: str):
    authorization = _agent_token.get()
    server_url = get_settings().agent_server_url
    if not authorization:
        raise HTTPException(401, "Agent bearer required")
    if not server_url:
        raise HTTPException(503, "Scoped Agent server is not configured")
    return httpx.AsyncClient(follow_redirects=False, timeout=30, trust_env=False), server_url + "/agent/v1" + path, {"Authorization": authorization}

def _check_status(status: int) -> None:
    if 200 <= status < 300:
        return
    if status not in {400, 401, 403, 404, 409, 413, 422, 429}:
        status = 502
    raise HTTPException(status, "Agent server rejected the operation")


class ExplainedError(HTTPException):
    """A refusal whose detail tells the caller what to do next."""


class LockedError(ExplainedError):
    """Somebody locked the target in the app, so trying again cannot help."""

    def __init__(self):
        super().__init__(409, "Nothing was written. This page or record is locked. Sending it again does not help. "
                              "Ask a person who can edit it to unlock it in the app, then read it again before writing")


def _text(value, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _check_response(response: httpx.Response) -> None:
    """Pass on what the server says about a request that can be corrected."""
    status = response.status_code
    wait = response.headers.get("Retry-After", "")
    if status == 429 and re.fullmatch(r"[0-9]{1,5}", wait):
        raise ExplainedError(429, f"Too many requests. Nothing was done. Wait {wait} seconds and send it again",
                             headers={"Retry-After": wait})
    if status in {404, 409, 422}:
        try:
            answer = response.json()
        except ValueError:
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        message = _text(answer.get("message"), 300)
        # A server without the route answers for itself; one that has it and
        # hides the target uses another message.
        if status == 404 and message.startswith("Route "):
            raise ExplainedError(404, "This Tsuzunowa server does not support the operation yet. Update the server")
        if status == 409:
            # A server that does not know locks leaves this out.
            if answer.get("locked") is True:
                raise LockedError()
            raise ExplainedError(409, "The content changed since it was read. Read it again and use its new revision")
        errors = answer.get("errors")
        if status == 422 and isinstance(errors, list):
            reasons = [f"{_text(item.get('path'), 500)}: {_text(item.get('message'), 1000)}"
                       for item in errors[:20] if isinstance(item, dict)]
            raise ExplainedError(422, " ".join([message, *reasons]).strip())
    _check_status(status)


async def server_request(method: str, path: str, *, body=None, params=None, binary=False):
    client, url, headers = _client_and_url(path)
    try:
        async with client:
            if binary:
                async with client.stream(method, url, headers=headers, params=params) as upstream:
                    _check_status(upstream.status_code)
                    data = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        if len(data) + len(chunk) > 5 * 1024 * 1024:
                            raise HTTPException(413, "File exceeds the MCP response size limit")
                        data.extend(chunk)
                    return bytes(data)
            result = await client.request(method, url, headers=headers, json=body, params=params)
            _check_response(result)
            return {} if result.status_code == 204 else result.json()
    except httpx.HTTPError:
        raise HTTPException(502, "Agent server unavailable") from None


class AppendBody(BaseModel):
    expectedRevision: str | None
    text: str


class SearchBody(BaseModel):
    q: str
    after: str | None = None


class WorkspaceCreate(BaseModel):
    name: str
    description: str = ""
    avatar: str = ""
    kind: Literal["team", "personal"] = "team"


class SpaceCreate(BaseModel):
    name: str
    description: str | None = None


class NodeCreate(BaseModel):
    type: Literal["page", "folder", "database", "record"]
    name: str
    textFields: list[str] | None = None
    fields: dict[str, str] | None = None


class RenameBody(BaseModel):
    name: str
    expectedRevision: str


class ParagraphBody(BaseModel):
    text: str
    expectedRevision: str


class StrictBody(BaseModel):
    # A name that is dropped here never reaches the strict check of the server,
    # and without lastBlockId, for one, a replacement means a single block.
    model_config = ConfigDict(extra="forbid")


class InsertBlocks(StrictBody):
    expectedRevision: str | None
    blocks: list[dict[str, Any]]
    after: str = "end"


class ReplaceBlocks(StrictBody):
    expectedRevision: str
    blocks: list[dict[str, Any]]
    firstBlockId: str
    lastBlockId: str | None = None


class OverwriteBody(StrictBody):
    expectedRevision: str
    blocks: list[dict[str, Any]]


class DatabaseCreate(StrictBody):
    name: str
    fields: list[dict[str, Any]] = Field(default_factory=list)
    views: list[dict[str, Any]] | None = None


class RecordsCreate(StrictBody):
    records: list[dict[str, Any]]


class RecordValues(StrictBody):
    expectedRevision: str
    name: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)


class RecordsUpdate(StrictBody):
    records: list[dict[str, Any]]


class ViewCreate(StrictBody):
    view: dict[str, Any]


class FileCreate(BaseModel):
    name: str
    mimeType: str
    size: int
    fileId: str | None = None
    sha256: str | None = None


class FileAppend(BaseModel):
    fileId: str
    expectedRevision: str | None


def _workspace(workspace_id: str) -> str:
    return "/workspaces/" + _id(workspace_id)


def _node(workspace_id: str, node_id: str) -> str:
    return _workspace(workspace_id) + "/nodes/" + _id(node_id)


def _tus_path(workspace_id: str, file_id: str) -> str:
    return _workspace(workspace_id) + "/files/" + _id(file_id) + "/tus"


@router.get("/session")
async def session():
    return await server_request("GET", "/session")


@router.get("/workspaces")
async def workspaces():
    return await server_request("GET", "/workspaces")


@router.post("/workspaces")
async def create_workspace(body: WorkspaceCreate):
    return await server_request("POST", "/workspaces", body=body.model_dump())


@router.post("/workspaces/{workspace_id}/spaces")
async def create_space(workspace_id: str, body: SpaceCreate):
    return await server_request("POST", _workspace(workspace_id) + "/spaces", body=body.model_dump(exclude_none=True))


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/children")
async def create_node(workspace_id: str, node_id: str, body: NodeCreate):
    return await server_request("POST", _node(workspace_id, node_id) + "/children", body=body.model_dump(exclude_none=True))


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/files")
async def create_file(workspace_id: str, node_id: str, body: FileCreate):
    return await server_request("POST", _node(workspace_id, node_id) + "/files", body=body.model_dump(exclude_none=True))


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/body/files")
async def append_file(workspace_id: str, node_id: str, body: FileAppend):
    _id(body.fileId)
    return await server_request("POST", _node(workspace_id, node_id) + "/body/files", body=body.model_dump())


# The server checks blocks, columns, values and views, and says which part of
# them is wrong. A second set of rules here would only drift from that one.
@router.post("/workspaces/{workspace_id}/nodes/{node_id}/body/blocks")
async def insert_blocks(workspace_id: str, node_id: str, body: InsertBlocks):
    return await server_request("POST", _node(workspace_id, node_id) + "/body/blocks", body=body.model_dump())


@router.patch("/workspaces/{workspace_id}/nodes/{node_id}/body/blocks")
async def replace_blocks(workspace_id: str, node_id: str, body: ReplaceBlocks):
    value = body.model_dump()
    if body.lastBlockId is None:
        del value["lastBlockId"]
    return await server_request("PATCH", _node(workspace_id, node_id) + "/body/blocks", body=value)


@router.put("/workspaces/{workspace_id}/nodes/{node_id}/body/blocks")
async def overwrite_body(workspace_id: str, node_id: str, body: OverwriteBody):
    return await server_request("PUT", _node(workspace_id, node_id) + "/body/blocks", body=body.model_dump())


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/databases")
async def create_database(workspace_id: str, node_id: str, body: DatabaseCreate):
    value = body.model_dump()
    if body.views is None:
        del value["views"]
    return await server_request("POST", _node(workspace_id, node_id) + "/databases", body=value)


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/records")
async def create_records(workspace_id: str, node_id: str, body: RecordsCreate):
    return await server_request("POST", _node(workspace_id, node_id) + "/records", body=body.model_dump())


@router.get("/workspaces/{workspace_id}/nodes/{node_id}/records")
async def list_records(workspace_id: str, node_id: str, after: str | None = None,
                       limit: int | None = None, includeArchived: bool = False):
    params = {"after": _id(after) if after else None, "limit": limit,
              "includeArchived": "true" if includeArchived else None}
    return await server_request("GET", _node(workspace_id, node_id) + "/records",
                                params={key: value for key, value in params.items() if value is not None})


@router.patch("/workspaces/{workspace_id}/nodes/{node_id}/records")
async def update_records(workspace_id: str, node_id: str, body: RecordsUpdate):
    return await server_request("PATCH", _node(workspace_id, node_id) + "/records", body=body.model_dump())


@router.patch("/workspaces/{workspace_id}/nodes/{node_id}/values")
async def set_record_values(workspace_id: str, node_id: str, body: RecordValues):
    # A null among the values empties that cell, so only the name is left out.
    value = body.model_dump()
    if body.name is None:
        del value["name"]
    return await server_request("PATCH", _node(workspace_id, node_id) + "/values", body=value)


@router.get("/workspaces/{workspace_id}/nodes/{node_id}/views")
async def list_views(workspace_id: str, node_id: str):
    return await server_request("GET", _node(workspace_id, node_id) + "/views")


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/views")
async def create_view(workspace_id: str, node_id: str, body: ViewCreate):
    return await server_request("POST", _node(workspace_id, node_id) + "/views", body=body.model_dump())


async def _tus_request(method: str, path: str, incoming_headers, content=None):
    client, url, headers = _client_and_url(path)
    # Forward just the protocol headers needed for a fixed-size upload, never
    # the caller's Host/Authorization or arbitrary upstream locations.
    for name in ("tus-resumable", "upload-length", "upload-offset",
                 "upload-defer-length", "upload-concat", "content-type", "content-length"):
        if name in incoming_headers:
            headers[name] = incoming_headers[name]
    try:
        async with client:
            response = await client.request(method, url, headers=headers, content=content)
    except httpx.HTTPError:
        raise HTTPException(502, "Agent upload server unavailable") from None
    output_headers = {}
    for name in ("tus-resumable", "upload-offset", "upload-length", "content-type"):
        if name in response.headers:
            output_headers[name] = response.headers[name]
    if "location" in response.headers and response.is_success:
        output_headers["Location"] = "/agent/v1" + path
    status = response.status_code
    if status >= 500 or 300 <= status < 400:
        raise HTTPException(502, "Agent upload server rejected the operation")
    return Response(
        content=response.content if response.is_success and method != "HEAD" and status not in (201, 204) else None,
        status_code=status, headers=output_headers,
    )


@router.api_route("/workspaces/{workspace_id}/files/{file_id}/tus",
                  methods=["HEAD", "POST", "PATCH", "DELETE"])
async def upload_tus(workspace_id: str, file_id: str, request: Request):
    body = request.stream() if request.method in ("POST", "PATCH") else None
    return await _tus_request(request.method, _tus_path(workspace_id, file_id), request.headers, body)


@router.patch("/workspaces/{workspace_id}/nodes/{node_id}/name")
async def rename_node(workspace_id: str, node_id: str, body: RenameBody):
    return await server_request("PATCH", _node(workspace_id, node_id) + "/name", body=body.model_dump())


@router.patch("/workspaces/{workspace_id}/nodes/{node_id}/body/paragraphs/{block_id}")
async def update_paragraph(workspace_id: str, node_id: str, block_id: str, body: ParagraphBody):
    return await server_request("PATCH", _node(workspace_id, node_id) + "/body/paragraphs/" + _id(block_id), body=body.model_dump())


@router.get("/workspaces/{workspace_id}/spaces")
async def spaces(workspace_id: str):
    return await server_request("GET", _workspace(workspace_id) + "/spaces")


@router.get("/workspaces/{workspace_id}/nodes/{node_id}")
async def node(workspace_id: str, node_id: str):
    return await server_request("GET", _node(workspace_id, node_id))


@router.get("/workspaces/{workspace_id}/nodes/{node_id}/children")
async def children(workspace_id: str, node_id: str, after: str | None = None):
    return await server_request("GET", _node(workspace_id, node_id) + "/children",
                                params={"after": _id(after)} if after else None)


@router.get("/workspaces/{workspace_id}/nodes/{node_id}/body")
async def read_body(workspace_id: str, node_id: str):
    return await server_request("GET", _node(workspace_id, node_id) + "/body")


@router.post("/workspaces/{workspace_id}/nodes/{node_id}/body/append")
async def append_body(workspace_id: str, node_id: str, body: AppendBody):
    return await server_request("POST", _node(workspace_id, node_id) + "/body/append",
                                body=body.model_dump())


@router.post("/workspaces/{workspace_id}/search")
async def search(workspace_id: str, body: SearchBody):
    return await server_request("POST", _workspace(workspace_id) + "/search",
                                body=body.model_dump(exclude_none=True))


@router.get("/workspaces/{workspace_id}/files/{file_id}")
async def download(workspace_id: str, file_id: str):
    client, url, headers = _client_and_url(_workspace(workspace_id) + "/files/" + _id(file_id))
    try:
        upstream = await client.send(client.build_request("GET", url, headers=headers), stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(502, "Agent server unavailable") from None
    if not upstream.is_success:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(404 if upstream.status_code == 404 else 403, "Agent file unavailable")

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
    return StreamingResponse(stream(), media_type="application/octet-stream")

class RecordInput(BaseModel):
    expectedRevision: str
    name: str | None = None
    fields: dict[str, str | None] = Field(default_factory=dict)


@router.patch("/workspaces/{workspace_id}/nodes/{node_id}/record")
async def update_record(workspace_id: str, node_id: str, body: RecordInput):
    return await server_request("PATCH", _node(workspace_id, node_id) + "/record", body=body.model_dump(exclude_none=True))


class ManagedKeyInput(BaseModel):
    name: str
    scopes: dict[str, Literal["read", "write"]]
    expiresAt: str
    allowWorkspaceCreation: bool | None = None
    allowSpaceCreation: bool | None = None


class InviteInput(BaseModel):
    email: str
    role: Literal["collaborator", "guest"]


class IssueManagedKeyInput(ManagedKeyInput):
    accountId: str


class MemberRole(BaseModel):
    role: Literal["admin", "collaborator", "guest", "none"]


class SpaceRole(BaseModel):
    role: Literal["admin", "editor", "collaborator", "viewer"] | None


def _key_id(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f-]{36}", value):
        raise HTTPException(400, "Invalid key ID")
    return value


def _admin(workspace_id: str) -> str:
    return "/administration" + _workspace(workspace_id)


@router.get("/administration/workspaces")
async def admin_workspaces():
    return await server_request("GET", "/administration/workspaces")


@router.get("/administration/workspaces/{workspace_id}/users")
async def admin_users(workspace_id: str):
    return await server_request("GET", _admin(workspace_id) + "/users")


@router.get("/administration/workspaces/{workspace_id}/spaces")
async def membership_spaces(workspace_id: str):
    return await server_request("GET", _admin(workspace_id) + "/spaces")


@router.get("/administration/workspaces/{workspace_id}/invitations")
async def invitations(workspace_id: str):
    return await server_request("GET", _admin(workspace_id) + "/invitations")


@router.post("/administration/workspaces/{workspace_id}/invitations")
async def invite(workspace_id: str, body: InviteInput):
    return await server_request("POST", _admin(workspace_id) + "/invitations", body=body.model_dump())


@router.post("/administration/workspaces/{workspace_id}/invitations/{user_id}/resend")
async def resend_invitation(workspace_id: str, user_id: str):
    return await server_request("POST", _admin(workspace_id) + "/invitations/" + _id(user_id) + "/resend")


@router.delete("/administration/workspaces/{workspace_id}/invitations/{user_id}")
async def cancel_invitation(workspace_id: str, user_id: str):
    return await server_request("DELETE", _admin(workspace_id) + "/invitations/" + _id(user_id))


@router.get("/administration/workspaces/{workspace_id}/keys")
async def admin_keys(workspace_id: str):
    return await server_request("GET", _admin(workspace_id) + "/keys")


@router.post("/administration/workspaces/{workspace_id}/keys")
async def admin_issue_key(workspace_id: str, body: IssueManagedKeyInput):
    return await server_request("POST", _admin(workspace_id) + "/keys", body=body.model_dump(exclude_none=True))


@router.patch("/administration/workspaces/{workspace_id}/keys/{key_id}")
async def admin_update_key(workspace_id: str, key_id: str, body: ManagedKeyInput):
    return await server_request("PATCH", _admin(workspace_id) + "/keys/" + _key_id(key_id), body=body.model_dump(exclude_none=True))


@router.delete("/administration/workspaces/{workspace_id}/keys/{key_id}")
async def admin_revoke_key(workspace_id: str, key_id: str):
    return await server_request("DELETE", _admin(workspace_id) + "/keys/" + _key_id(key_id))


@router.patch("/administration/workspaces/{workspace_id}/users/{user_id}/role")
async def admin_member_role(workspace_id: str, user_id: str, body: MemberRole):
    return await server_request("PATCH", _admin(workspace_id) + "/users/" + _id(user_id) + "/role", body=body.model_dump())


@router.patch("/administration/workspaces/{workspace_id}/spaces/{space_id}/members/{user_id}")
async def admin_space_role(workspace_id: str, space_id: str, user_id: str, body: SpaceRole):
    return await server_request("PATCH", _admin(workspace_id) + "/spaces/" + _id(space_id) + "/members/" + _id(user_id), body=body.model_dump())


@router.get("/administration/workspaces/{workspace_id}/management-keys")
async def admin_management_keys(workspace_id: str):
    return await server_request("GET", _admin(workspace_id) + "/management-keys")


@router.delete("/administration/workspaces/{workspace_id}/management-keys/{key_id}")
async def admin_revoke_management_key(workspace_id: str, key_id: str):
    return await server_request("DELETE", _admin(workspace_id) + "/management-keys/" + _key_id(key_id))



@router.get("/administration/management-keys")
async def admin_global_management_keys():
    return await server_request("GET", "/administration/management-keys")


@router.delete("/administration/management-keys/{key_id}")
async def admin_revoke_global_management_key(key_id: str):
    return await server_request("DELETE", "/administration/management-keys/" + _key_id(key_id))


class StrictMCPServer(MCPServer):
    """Refuses argument names a tool does not have. The library drops them."""

    async def call_tool(self, name, arguments, context=None):
        for tool in await self.list_tools():
            if tool.name == name:
                known = tool.input_schema.get("properties", {})
                unknown = [_text(key, 100) for key in arguments if key not in known]
                if unknown:
                    raise ToolError(f"Unknown arguments: {', '.join(unknown[:20])}. "
                                    f"Nothing was sent. {name} takes: {', '.join(known) or 'none'}")
        return await super().call_tool(name, arguments, context)


def create_agent_mcp() -> MCPServer:
    mcp = StrictMCPServer(name="Tsuzunowa Agent API", version=__version__)

    async def result(operation) -> str:
        try:
            value = await operation
        except HTTPException as exc:
            reason = f": {exc.detail}" if isinstance(exc, ExplainedError) else ""
            raise ToolError(f"Agent operation denied or unavailable ({exc.status_code}){reason}") from None
        return json.dumps(value, ensure_ascii=False)

    @mcp.tool()
    async def tsuzunowa_agent_session() -> str:
        """Resolve the verified account and a current Workspace, if available. A creation-only key may have null Workspace/user IDs; use list_workspaces for its explicit scopes."""
        return await result(session())

    @mcp.tool()
    async def tsuzunowa_agent_list_workspaces() -> str:
        """List the Workspace scopes and creation capabilities of this key."""
        return await result(workspaces())

    @mcp.tool()
    async def tsuzunowa_agent_create_workspace(name: str, description: str = "", kind: Literal["team", "personal"] = "team") -> str:
        """Create a Workspace using an explicit creation capability and the account's current policy. Its Home becomes writable by this key."""
        return await result(create_workspace(WorkspaceCreate(name=name, description=description, kind=kind)))

    @mcp.tool()
    async def tsuzunowa_agent_create_space(workspace_id: str, name: str, description: str | None = None) -> str:
        """Create a new private Space in a permitted Workspace and grant this key access to that Space."""
        return await result(create_space(workspace_id, SpaceCreate(name=name, description=description)))

    @mcp.tool()
    async def tsuzunowa_agent_create_node(workspace_id: str, parent_id: str, type: Literal["page", "folder", "database", "record"], name: str, text_fields: list[str] | None = None, fields: dict[str, str] | None = None) -> str:
        """Create a child Page, Folder, Database (optional text-field names) or Record (existing text field IDs and values)."""
        return await result(create_node(workspace_id, parent_id, NodeCreate(type=type, name=name, textFields=text_fields, fields=fields)))

    @mcp.tool()
    async def tsuzunowa_agent_rename_node(workspace_id: str, node_id: str, name: str, expected_revision: str) -> str:
        """Rename a node using its observed metadata revision."""
        return await result(rename_node(workspace_id, node_id, RenameBody(name=name, expectedRevision=expected_revision)))

    @mcp.tool()
    async def tsuzunowa_agent_update_paragraph(workspace_id: str, node_id: str, block_id: str, text: str, expected_revision: str) -> str:
        """Replace one existing plain-text paragraph at the observed body revision."""
        return await result(update_paragraph(workspace_id, node_id, block_id, ParagraphBody(text=text, expectedRevision=expected_revision)))

    @mcp.tool()
    async def tsuzunowa_agent_list_spaces(workspace_id: str) -> str:
        """List currently authorized spaces for this key."""
        return await result(spaces(workspace_id))

    @mcp.tool()
    async def tsuzunowa_agent_get_node(workspace_id: str, node_id: str) -> str:
        """Read one node's metadata, with the columns of a database and the values of a record. For more than one row of a database use tsuzunowa_agent_list_records."""
        return await result(node(workspace_id, node_id))

    @mcp.tool()
    async def tsuzunowa_agent_list_children(workspace_id: str, node_id: str, after: str | None = None) -> str:
        """Read a page of children. Each target is authorized on the server. For the rows of a database use tsuzunowa_agent_list_records, which has their values and revisions as well."""
        return await result(children(workspace_id, node_id, after))

    @mcp.tool()
    async def tsuzunowa_agent_get_body(workspace_id: str, node_id: str) -> str:
        """Read a Page or Record body and its revision from the server. Blocks refer to their parent by parentId and are ordered by index. omittedBlocks counts blocks, such as links to pages, that this key is not shown."""
        return await result(read_body(workspace_id, node_id))

    @mcp.tool()
    async def tsuzunowa_agent_append_text(
        workspace_id: str, node_id: str, text: str, expected_revision: str | None
    ) -> str:
        """Append text to a Page or Record at its observed revision."""
        return await result(append_body(workspace_id, node_id,
                                       AppendBody(expectedRevision=expected_revision, text=text)))

    @mcp.tool()
    async def tsuzunowa_agent_append_blocks(
        workspace_id: str, node_id: str, blocks: list[dict[str, Any]],
        expected_revision: str | None, after: str = "end"
    ) -> str:
        """Add formatted blocks to a Page or Record in one step. The server assigns IDs and order, and writes nothing if any part is wrong.

        expected_revision: the revision from get_body, or null if the body has none yet.
        after: "end" (default), "start", or the ID of the block to insert after.

        Every block is an object with a "type":
        - paragraph, heading1, heading2, heading3: {"type":"heading1","text":TEXT}
        - bulletList, orderedList: {"type":"bulletList","items":[TEXT or {"text":TEXT,"children":[BLOCK]}]}; orderedList also takes "start"
        - taskList: {"type":"taskList","items":[{"text":TEXT,"checked":true}]}
        - blockquote: {"type":"blockquote","text":TEXT,"children":[BLOCK]}
        - container (a colored box): {"type":"container","icon":"💡","background":"blue","text":TEXT,"children":[BLOCK]}
        - toggle: {"type":"toggle","text":TEXT,"headingLevel":2,"children":[BLOCK]}
        - horizontalRule: {"type":"horizontalRule"}
        - codeBlock: {"type":"codeBlock","code":"x = 1","language":"python"}
        - table: {"type":"table","headerRow":true,"headerColumn":false,"rows":[[TEXT or {"text":TEXT,"background":"gray"}]]}
        - columnList (2 to 6 columns): {"type":"columnList","columns":[[BLOCK],[BLOCK]]}
        - database (shows an existing database in the page): {"type":"database","databaseId":"...","viewId":"..."}; viewId is optional

        TEXT is a string, or a list that mixes strings and formatted parts:
        ["See ",{"text":"this","bold":true,"italic":true,"underline":true,"strike":true,"link":"https://example.com","color":"red","background":"yellow"},{"text":"x","code":true}]
        Colors: gray, orange, yellow, green, blue, purple, pink, red; also black and navy for text, brown for a container.
        paragraph, headings, blockquote, toggle and list items also take "background".

        Returns the new revision and blockIds. One request holds up to 3000 blocks (table rows, cells and their text count too) and 200000 characters.
        """
        return await result(insert_blocks(workspace_id, node_id, InsertBlocks(
            expectedRevision=expected_revision, blocks=blocks, after=after)))

    @mcp.tool()
    async def tsuzunowa_agent_replace_blocks(
        workspace_id: str, node_id: str, first_block_id: str, blocks: list[dict[str, Any]],
        expected_revision: str, last_block_id: str | None = None
    ) -> str:
        """Replace one block, or the blocks from first_block_id to last_block_id, together with everything nested in them. Both must have the same parent. Take the IDs from get_body. blocks has the format of tsuzunowa_agent_append_blocks. Other blocks stay as they are."""
        if not blocks:
            raise ToolError("Give at least one block, or use tsuzunowa_agent_delete_blocks")
        return await result(replace_blocks(workspace_id, node_id, ReplaceBlocks(
            expectedRevision=expected_revision, blocks=blocks,
            firstBlockId=first_block_id, lastBlockId=last_block_id)))

    @mcp.tool()
    async def tsuzunowa_agent_delete_blocks(
        workspace_id: str, node_id: str, first_block_id: str,
        expected_revision: str, last_block_id: str | None = None
    ) -> str:
        """Delete one block, or the blocks from first_block_id to last_block_id, together with everything nested in them. A deleted database block only leaves the page; the database and its rows stay."""
        return await result(replace_blocks(workspace_id, node_id, ReplaceBlocks(
            expectedRevision=expected_revision, blocks=[],
            firstBlockId=first_block_id, lastBlockId=last_block_id)))

    @mcp.tool()
    async def tsuzunowa_agent_replace_body(
        workspace_id: str, node_id: str, blocks: list[dict[str, Any]], expected_revision: str
    ) -> str:
        """Replace the whole body, including what people wrote and attached files. Prefer tsuzunowa_agent_replace_blocks for a part of it. blocks has the format of tsuzunowa_agent_append_blocks. The server refuses this if the body holds blocks that this key cannot read (see omittedBlocks of get_body)."""
        return await result(overwrite_body(workspace_id, node_id, OverwriteBody(
            expectedRevision=expected_revision, blocks=blocks)))

    @mcp.tool()
    async def tsuzunowa_agent_create_database(
        workspace_id: str, parent_id: str, name: str, fields: list[dict[str, Any]],
        views: list[dict[str, Any]] | None = None
    ) -> str:
        """Create a database with typed columns below a Space, Folder, Page or Record. Every row already has a title, so do not add a column for it.

        fields: [{"type":"text","name":"Note"},{"type":"select","name":"Status","options":["Open",{"name":"Done","color":"green"}]}]
        Types: text, number, boolean (a checkbox), date, url, email, phone, select, multi_select.
        views: optional, in the format of tsuzunowa_agent_create_view. Without it the database gets one table.

        Returns the IDs of the database, columns, options and views. To show the database inside a page, create it below that page and add a database block with tsuzunowa_agent_append_blocks.
        """
        return await result(create_database(workspace_id, parent_id, DatabaseCreate(
            name=name, fields=fields, views=views)))

    @mcp.tool()
    async def tsuzunowa_agent_create_records(
        workspace_id: str, database_id: str, records: list[dict[str, Any]]
    ) -> str:
        """Add 1 to 100 rows to a database. If any value is wrong, no row is added.

        records: [{"name":"Row title","values":{"Hours":2.5,"Done":true,"Due":"2026-01-31","Site":"https://example.com","Status":"Open","Tags":["A","B"]}}]
        Name each column, and each option of select and multi_select, by its name or ID. tsuzunowa_agent_get_node on the database lists them.
        """
        return await result(create_records(workspace_id, database_id, RecordsCreate(records=records)))

    @mcp.tool()
    async def tsuzunowa_agent_list_records(
        workspace_id: str, database_id: str, after: str | None = None,
        limit: int | None = None, include_archived: bool = False
    ) -> str:
        """Read up to 100 rows of a database at once, each with its name, revision and values. Use this instead of reading rows one by one.

        If nextCursor is not null, there are more rows: call again with it as after. A page can have fewer rows than limit when they are large.
        fields has the values by column ID, and select values by option ID. tsuzunowa_agent_get_node on the database lists the names.
        """
        return await result(list_records(workspace_id, database_id, after, limit, include_archived))

    @mcp.tool()
    async def tsuzunowa_agent_update_records(
        workspace_id: str, database_id: str, records: list[dict[str, Any]]
    ) -> str:
        """Change 1 to 100 rows of one database at once. Use this instead of changing rows one by one, and send several calls for more rows.

        records: [{"id":"<row ID>","expectedRevision":"12","values":{"Status":"Done","Due":null}},{"id":"<row ID>","expectedRevision":"15","name":"New title"}]
        values are in the format of tsuzunowa_agent_create_records, so a date is "2026-01-31". null empties a cell; columns that are not given stay as they are. expectedRevision is the revision from tsuzunowa_agent_list_records.

        The answer has a status for each row, in the same order. Check it, as some rows can be written and others not:
        - updated: written. revision is the new one.
        - unchanged: the row already has these values.
        - conflict: somebody changed the row after it was read. It was not written. Read it again and decide whether the change is still right.
        - locked: not written, and sending it again does not help. Ask a person who can edit the row to unlock it in the app first.
        - archived: not written. It has to be restored in the app first.
        - unavailable: not a row of this database, or this key cannot change it.
        If a column, option or value is wrong, the call fails and no row is written. After a lost answer it is safe to send the same call again.
        """
        return await result(update_records(workspace_id, database_id, RecordsUpdate(records=records)))

    @mcp.tool()
    async def tsuzunowa_agent_set_record_values(
        workspace_id: str, record_id: str, expected_revision: str,
        values: dict[str, Any] | None = None, name: str | None = None
    ) -> str:
        """Change the values of one row, in the format of tsuzunowa_agent_create_records. For more than one row use tsuzunowa_agent_update_records. null empties a cell; columns that are not given stay as they are. expected_revision is the revision from get_node of the record."""
        return await result(set_record_values(workspace_id, record_id, RecordValues(
            expectedRevision=expected_revision, name=name, values=values or {})))

    @mcp.tool()
    async def tsuzunowa_agent_list_views(workspace_id: str, database_id: str) -> str:
        """List the views of a database with their IDs and layouts."""
        return await result(list_views(workspace_id, database_id))

    @mcp.tool()
    async def tsuzunowa_agent_create_view(
        workspace_id: str, database_id: str, view: dict[str, Any]
    ) -> str:
        """Add a view to a database. Name columns by name or ID; "name" is the row title in filters and sorts.

        view: {"layout":"board","name":"By status","groupBy":"Status"}
        Layouts: table, list, gallery; board needs "groupBy" (a select or multi_select column); calendar needs "dateField"; timeline needs "startField" and takes "endField", "scale" (day, week, month) and "groupBy".
        Every layout also takes:
        - "filters": {"match":"all","conditions":[{"field":"Status","operator":"is_in","value":["Open"]}]}; match is "all" or "any"
        - "sorts": [{"field":"Due","direction":"asc"}]
        - "visibleFields": ["Status","Due"]; the columns to show, in this order
        Operators: text, url, email, phone and the title: is_equal_to, is_not_equal_to, contains, does_not_contain. number: is_equal_to, is_not_equal_to, is_greater_than, is_less_than, is_greater_than_or_equal_to, is_less_than_or_equal_to. date: is_equal_to, is_not_equal_to, is_after, is_before, is_on_or_after, is_on_or_before. select and multi_select: is_in, is_not_in. All of these also have is_empty and is_not_empty. boolean: is_true, is_false.
        """
        return await result(create_view(workspace_id, database_id, ViewCreate(view=view)))

    @mcp.tool()
    async def tsuzunowa_agent_search(workspace_id: str, q: str, after: str | None = None) -> str:
        """Search authorized Page and Record content."""
        return await result(search(workspace_id, SearchBody(q=q, after=after)))

    @mcp.tool()
    async def tsuzunowa_agent_download_file(workspace_id: str, file_id: str) -> str:
        """Download a file as base64. Use the REST download endpoint for large files."""
        try:
            data = await server_request("GET", _workspace(workspace_id) + "/files/" + _id(file_id),
                                        binary=True)
        except HTTPException as exc:
            raise ValueError(f"Agent file operation denied or unavailable ({exc.status_code})") from None
        return json.dumps({"data": base64.b64encode(data).decode("ascii")})

    @mcp.tool()
    async def tsuzunowa_agent_allocate_file_id() -> str:
        """Allocate a client-side file ID without creating any server data. Retain it for every retry of the same upload."""
        alphabet = "0123456789abcdefghjkmnpqrstvwxyz"
        value = (time.time_ns() // 1_000_000 << 80) | int.from_bytes(secrets.token_bytes(10), "big")
        file_id = "".join(alphabet[(value >> shift) & 31] for shift in range(125, -1, -5)) + "fi"
        return json.dumps({"id": file_id})

    @mcp.tool()
    async def tsuzunowa_agent_upload_file(workspace_id: str, parent_id: str,
                                          file_id: str, name: str, mime_type: str, data_base64: str) -> str:
        """Upload up to 5 MiB using a previously allocated file ID. Retry the same ID and exact bytes after interruption."""
        if not _file_id_pattern.fullmatch(file_id):
            raise ValueError("Allocate a valid file ID before uploading")
        limit = 5 * 1024 * 1024
        if len(data_base64) > ((limit + 2) // 3) * 4:
            raise ValueError("File exceeds the MCP upload limit; use the resumable REST endpoint")
        try:
            data = base64.b64decode(data_base64, validate=True)
        except (ValueError, TypeError):
            raise ValueError("Invalid base64 file data") from None
        if len(data) > limit:
            raise ValueError("File exceeds the MCP upload limit; use the resumable REST endpoint")
        digest = hashlib.sha256(data).hexdigest()
        path = _tus_path(workspace_id, file_id)
        protocol = {"tus-resumable": "1.0.0"}

        def pending(status):
            return json.dumps({"id": file_id, "status": "pending", "httpStatus": status})

        try:
            created = await create_file(workspace_id, parent_id, FileCreate(
                name=name, mimeType=mime_type, size=len(data), fileId=file_id, sha256=digest))
            if created.get("id") != file_id:
                raise HTTPException(502, "Unexpected file identity")
        except HTTPException as exc:
            # A response can be lost after the server creates the file. The
            # caller already knows the ID and can safely repeat this operation.
            if exc.status_code >= 500 or exc.status_code == 429:
                return pending(exc.status_code)
            raise ValueError(f"File creation denied or unavailable ({exc.status_code})") from None
        try:
            head = await _tus_request("HEAD", path, protocol)
            if head.status_code == 409:
                # Physical bytes reached the end but Ready was never committed.
                # Restart only this already bound, identical pending file.
                cancel = await _tus_request("DELETE", path, protocol)
                if cancel.status_code != 204:
                    return pending(cancel.status_code)
                head = await _tus_request("HEAD", path, protocol)
            if head.status_code == 404:
                start = await _tus_request("POST", path, {
                    **protocol, "upload-length": str(len(data)), "content-length": "0"
                }, b"")
                if start.status_code != 201:
                    return pending(start.status_code)
                offset = 0
            elif head.status_code == 200:
                offset_header = head.headers.get("upload-offset", "")
                length_header = head.headers.get("upload-length", "")
                if not offset_header.isdecimal() or length_header != str(len(data)):
                    return pending(409)
                offset = int(offset_header)
                if offset > len(data):
                    return pending(409)
            else:
                return pending(head.status_code)
            if offset < len(data):
                patch = await _tus_request("PATCH", path, {
                    **protocol, "upload-offset": str(offset),
                    "content-type": "application/offset+octet-stream", "content-length": str(len(data)-offset)
                }, data[offset:])
                if patch.status_code not in (200, 204):
                    return pending(patch.status_code)
            final = await node(workspace_id, file_id)
            if final.get("status") != 1:
                return json.dumps({"id": file_id, "status": "pending"})
        except HTTPException as exc:
            return json.dumps({"id": file_id, "status": "pending", "httpStatus": exc.status_code})
        return json.dumps({"id": file_id, "status": "ready", "size": len(data)})

    @mcp.tool()
    async def tsuzunowa_agent_append_file(workspace_id: str, node_id: str,
                                          file_id: str, expected_revision: str | None) -> str:
        """Append a ready file owned by the same Page/Record at its observed document revision."""
        return await result(append_file(workspace_id, node_id, FileAppend(
            fileId=file_id, expectedRevision=expected_revision)))

    @mcp.tool()
    async def tsuzunowa_manage_list_workspaces() -> str:
        """List Workspace metadata using a server-level management key."""
        return await result(admin_workspaces())

    @mcp.tool()
    async def tsuzunowa_manage_list_users(workspace_id: str) -> str:
        """List Workspace membership metadata."""
        return await result(admin_users(workspace_id))

    @mcp.tool()
    async def tsuzunowa_manage_list_membership_spaces(workspace_id: str) -> str:
        """List membership metadata for Spaces where this manager is a direct admin or has an explicit Space management grant."""
        return await result(membership_spaces(workspace_id))

    @mcp.tool()
    async def tsuzunowa_manage_list_invitations(workspace_id: str) -> str:
        """List member accounts and invitation or registration status in the delegated Workspace."""
        return await result(invitations(workspace_id))

    @mcp.tool()
    async def tsuzunowa_manage_invite(workspace_id: str, email: str, role: Literal["collaborator", "guest"]) -> str:
        """Invite an account to the delegated Workspace. Account verification policy applies."""
        return await result(invite(workspace_id, InviteInput(email=email, role=role)))

    @mcp.tool()
    async def tsuzunowa_manage_resend_invitation(workspace_id: str, user_id: str) -> str:
        """Resend an outstanding invitation."""
        return await result(resend_invitation(workspace_id, user_id))

    @mcp.tool()
    async def tsuzunowa_manage_cancel_invitation(workspace_id: str, user_id: str) -> str:
        """Withdraw an invitation before the target account becomes active."""
        return await result(cancel_invitation(workspace_id, user_id))

    @mcp.tool()
    async def tsuzunowa_manage_list_keys(workspace_id: str) -> str:
        """List Agent key metadata for the managed Workspace. Secrets are absent."""
        return await result(admin_keys(workspace_id))

    @mcp.tool()
    async def tsuzunowa_manage_issue_key(
        workspace_id: str, account_id: str, name: str,
        scopes: dict[str, Literal["read", "write"]], expires_at: str,
        allow_workspace_creation: bool | None = None, allow_space_creation: bool | None = None,
    ) -> str:
        """Create a pending content key for a target account. Only that account can claim its secret."""
        return await result(admin_issue_key(workspace_id, IssueManagedKeyInput(
            name=name, scopes=scopes, expiresAt=expires_at, accountId=account_id,
            allowWorkspaceCreation=allow_workspace_creation, allowSpaceCreation=allow_space_creation)))

    @mcp.tool()
    async def tsuzunowa_manage_update_key(
        workspace_id: str, key_id: str, name: str,
        scopes: dict[str, Literal["read", "write"]], expires_at: str,
        allow_workspace_creation: bool | None = None, allow_space_creation: bool | None = None,
    ) -> str:
        """Update an existing content key's allowed scopes and expiration."""
        return await result(admin_update_key(workspace_id, key_id, ManagedKeyInput(
            name=name, scopes=scopes, expiresAt=expires_at,
            allowWorkspaceCreation=allow_workspace_creation, allowSpaceCreation=allow_space_creation)))

    @mcp.tool()
    async def tsuzunowa_manage_revoke_key(workspace_id: str, key_id: str) -> str:
        """Permanently revoke a content key."""
        return await result(admin_revoke_key(workspace_id, key_id))

    @mcp.tool()
    async def tsuzunowa_manage_set_member_role(workspace_id: str, user_id: str, role: Literal["admin", "collaborator", "guest", "none"]) -> str:
        """Update an existing Workspace member's role. Owner and self changes are forbidden."""
        return await result(admin_member_role(workspace_id, user_id, MemberRole(role=role)))

    @mcp.tool()
    async def tsuzunowa_manage_set_space_role(workspace_id: str, space_id: str, user_id: str, role: Literal["admin", "editor", "collaborator", "viewer"] | None) -> str:
        """Set or remove a direct Space collaborator role under the server's management or membership delegation rules."""
        return await result(admin_space_role(workspace_id, space_id, user_id, SpaceRole(role=role)))

    @mcp.tool()
    async def tsuzunowa_manage_list_management_keys(workspace_id: str) -> str:
        """List delegated management keys in this Workspace."""
        return await result(admin_management_keys(workspace_id))

    @mcp.tool()
    async def tsuzunowa_manage_revoke_management_key(workspace_id: str, key_id: str) -> str:
        """Revoke a delegated management key in this Workspace."""
        return await result(admin_revoke_management_key(workspace_id, key_id))


    @mcp.tool()
    async def tsuzunowa_agent_update_record(workspace_id: str, record_id: str, expected_revision: str, name: str | None = None, fields: dict[str, str | None] | None = None) -> str:
        """Update a record name and existing text fields at its observed revision."""
        return await result(update_record(workspace_id, record_id, RecordInput(expectedRevision=expected_revision, name=name, fields=fields or {})))

    @mcp.tool()
    async def tsuzunowa_manage_list_server_management_keys() -> str:
        """List management keys server-wide with a server-level management bearer."""
        return await result(admin_global_management_keys())

    @mcp.tool()
    async def tsuzunowa_manage_revoke_server_management_key(key_id: str) -> str:
        """Revoke a management key server-wide with a server-level management bearer."""
        return await result(admin_revoke_global_management_key(key_id))

    return mcp

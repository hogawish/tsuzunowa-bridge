# Tsuzunowa Bridge

Tsuzunowa Bridge gives scripts and MCP clients access to a self-hosted [Tsuzunowa](https://github.com/hogawish/tsuzunowa) instance. It runs separately from the app. This alpha is distributed as a source preview.

For account-based REST and MCP access, file transfers, and record body reads and replacements, use the legacy transport and local Bridge administration page. With a compatible Tsuzunowa server, the [server-authorized Agent transport](#server-authorized-agent-keys-new-tsuzunowa-servers) also accepts scoped keys issued in Tsuzunowa Account settings and managed by the server.

## Build and run the legacy transport

Install Docker with Compose v2. From the checked-out Bridge source, generate and save a unique secret before the first start:

```sh
cp .env.example .env
# In .env, set BRIDGE_SECRET to the output of this command.
openssl rand -hex 32
docker compose up -d --build
```

### Connect your Tsuzunowa account

1. Open [Bridge admin](http://127.0.0.1:8786/admin). The **Bridge setup secret** is the value of `BRIDGE_SECRET` from your `.env`.
2. Enter the Tsuzunowa server config URL and the email and password for a verified account. The URL must be reachable **from the Bridge container**. If both services run in Docker, use an address on a network they share and configure Tsuzunowa to advertise a reachable API URL. If the Bridge runs on the host, use the host-accessible Tsuzunowa config URL. In Docker, `localhost` refers to the Bridge container.
3. Optionally specify a workspace ID. Copy the generated key and MCP snippet. The key follows the permissions of the connected Tsuzunowa account. The master Bridge login manages Bridge accounts and keys.
4. To check the connection, call `/v1/workspaces` or `colanode_list_workspaces` and confirm that your intended workspace appears.

Compose publishes only to IPv4 loopback. If port 8786 is occupied, set `BRIDGE_LOCAL_PORT` in `.env` and open the configured port. For source development outside Docker, see [vendor setup](vendor/README.md), use Node 22 and Python 3.12, and start with `python -m sci_colanode_api.main`. A second process using the sidecar port must be stopped using its own normal shutdown procedure or configured with a separate port.

The `bridge-data` volume stores encrypted account credentials and the sidecar state. Preserve the volume and `BRIDGE_SECRET` together for recovery. Keep the secret, account passwords, and Bridge keys out of Git, client logs, and screenshots. Copy Bridge keys from Admin only to their intended local clients. Use a dedicated Tsuzunowa account with the access it needs for the task. This release supports local use on a trusted machine.

## REST and MCP

REST listens under `/v1`. Open [OpenAPI](http://127.0.0.1:8786/docs) for endpoints and payloads. Set the `Authorization: Bearer` header using a Bridge key for the intended account.

For Streamable HTTP MCP, use the URL from Admin, including the trailing slash:

```json
{
  "mcpServers": {
    "tsuzunowa-bridge": {
      "url": "http://127.0.0.1:8786/mcp/",
      "headers": {"Authorization": "Bearer <your Bridge key>"}
    }
  }
}
```

The `colanode_` tool names and `sc_mcp_` key prefix are kept for existing clients. Use `colanode_get_record_content` or `GET /v1/records/{record_id}/content` to read a record body. Use `colanode_update_record_content` or `PUT /v1/records/{record_id}/content` with `{"content": ...}` to replace it. To preserve attachments and other blocks, start with the full `document.content` object returned by GET and keep the blocks you want. A plain string replaces the body with one paragraph. Body replacement preserves the record name and database fields. Allow time for sidecar sync and open the record in Tsuzunowa to confirm server persistence before relying on a write.

The Notion migration runner uses `GET /v1/migration/capabilities` to check for database support and `POST /v1/migration/nodes/{node_id}` to create database, record and view nodes with stable destination IDs. The destination Workspace and user must match the authenticated sidecar session. Creation uses the usual Tsuzunowa permissions. An existing ID returns a conflict so the runner can read it back before resuming.

Files use the existing TUS upload path. Keep the Bridge running until uploads finish. Search depends on the sidecar`s index and may need time after a first login.

## Compatibility

The Node sidecar uses the Apache-2.0 Colanode client at `v0.4.7`. The initial compatibility target is [Tsuzunowa at `a60ced22`](https://github.com/hogawish/tsuzunowa/tree/a60ced2206e5b69de308333314f1c2983107e2c9). Use that combination when trying write commands. This preview covers direct user access. Group-only grants and review/publish workflows are outside the compatibility target.

## Provenance and license

Independent fork of [SCI Colanode Bridge by SCI Marketing](https://github.com/jose290594/sci_colanode_api/tree/7e6509464c3bbcbc53d34ce124d52d7bf4f1aa95). This fork starts at upstream commit `7e6509464c3bbcbc53d34ce124d52d7bf4f1aa95`. The earlier reference `e0d8c563511e52f328c9d40cbbfb7fc820e35297` was checked against the same upstream tree, `9d546d909e6f25bc79b027b7aa79f7b47e548602`. Fork changes are marked in modified upstream source files.

Distributed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for the upstream and bundled Colanode attribution.
## Server-authorized Agent keys (new Tsuzunowa servers)

This transport requires the Tsuzunowa server's Agent API migration and routes.
Use a separate bridge process with `AGENT_ONLY=true` and
`AGENT_SERVER_URL=https://your-tsuzunowa-server.example` (or a loopback HTTP
URL for local development). The trusted target URL is fixed in bridge configuration;
redirects and proxy environment discovery are disabled. In this mode the legacy
REST/MCP and account administration routes and the Node sidecar are disabled.

Create a content key in Tsuzunowa Account settings → Agent API keys. Each key
has an initial Workspace, one or more Space grants, read or read/write access and
expiration. The server checks the account's live access and the key's scope
for each operation. Key secrets are shown only upon issuance or designated
owner claim. Never enter a new server key in legacy bridge account setup.

Configure your MCP client for `http://127.0.0.1:8786/agent/mcp/` with
`Authorization: Bearer <server-issued-key>`. Use `/agent/v1` for REST.
`GET /agent/v1/session` resolves a content key's account and current Workspace.
If its initial scope is unavailable, the server can resolve a surviving generated
Workspace. A creation-only key may have null Workspace/user IDs; list the
current Workspace scopes before choosing a content target.
Available tools list Spaces, node metadata and children, Page/Record bodies,
search, download files, append text and update record text fields. Append and
record edit require the current observed revision. A 409 response means to
reread and decide whether to retry, unless it says `"locked": true`: then a
person has to unlock the page or record in the app first. Content already delivered to a caller
cannot be recalled by revocation.

On servers supporting Agent provisioning, Account settings also offers explicit
Workspace-creation and Space-creation permissions. A key can create Workspaces
when the account's current creation policy permits it, and create private Spaces
within its authorized Workspaces. The initial Home and newly created Spaces
become writable by that key; existing unrelated Workspaces and Spaces require
their own grant. `tsuzunowa_agent_list_workspaces` reports the currently
accessible Workspace scopes. The new creation tools also support Pages, Folders,
Databases with text fields and Records. Scoped rename and plain-text paragraph
edits require the current revision. Read the server result before repeating a
creation request after a transport interruption.

On servers supporting scoped attachments, first call
`tsuzunowa_agent_allocate_file_id` to allocate a client-side ID without
creating a server file. Use `tsuzunowa_agent_upload_file` with the
authorized Workspace and parent IDs, allocated file ID, name, MIME type and
base64 data for files up to 5 MiB. Keep the same ID and exact bytes if an
operation is interrupted. The Bridge binds the SHA-256 digest, resolves the
existing file and resumes at the live TUS offset. For larger files,
create the pending file at
`POST /agent/v1/workspaces/{workspace_id}/nodes/{parent_id}/files`
with `name`, `mimeType`, byte `size`, client-issued `fileId` and
lowercase `sha256`, then use that ID at
`/agent/v1/workspaces/{workspace_id}/files/{file_id}/tus`. The Bridge
streams POST/HEAD/PATCH/DELETE requests using TUS 1.0 fixed lengths and
offsets, and handles the server's returned Location within the Bridge endpoint.
On interrupted uploads, resume using HEAD and the observed offset. A pending
upload can be cancelled and restarted against the same file ID.

On servers supporting rich content, an Agent key with write access can also
write formatted bodies and databases:

| MCP tool | REST route below `/agent/v1/workspaces/{workspace_id}/nodes/{node_id}` |
| --- | --- |
| `tsuzunowa_agent_append_blocks` | `POST /body/blocks` |
| `tsuzunowa_agent_replace_blocks`, `tsuzunowa_agent_delete_blocks` | `PATCH /body/blocks` |
| `tsuzunowa_agent_replace_body` | `PUT /body/blocks` |
| `tsuzunowa_agent_create_database` | `POST /databases` |
| `tsuzunowa_agent_create_records` | `POST /records` |
| `tsuzunowa_agent_list_records` | `GET /records` |
| `tsuzunowa_agent_update_records` | `PATCH /records` |
| `tsuzunowa_agent_set_record_values` | `PATCH /values` |
| `tsuzunowa_agent_list_views`, `tsuzunowa_agent_create_view` | `GET /views`, `POST /views` |

Use `tsuzunowa_agent_list_records` and `tsuzunowa_agent_update_records` for
more than one row. Each handles up to 100 rows in one request. An update is
checked row by row: rows that somebody else changed, or that are locked, are
left alone and named in the answer, and the others are written. When a key has made too many requests,
the response says how many seconds to wait.

The tool descriptions show the format with examples, and the server's
`docs/agent-api-keys.md` lists the rules and limits. A caller never supplies
block IDs or order values, and names columns and options by their names. The
server checks a request as a whole: a 422 response names the part to correct
and means that nothing was written. A 409 response means to read again, or with
`"locked": true` that the page or record has to be unlocked first. If the
server has no such route yet, the response says to update it; every other tool
keeps working with that server. The Bridge itself refuses a misspelled argument
of any Agent tool, and a misspelled top-level name in the write requests above,
before anything is sent.

After the file is Ready, use `tsuzunowa_agent_append_file` or
`POST /agent/v1/workspaces/{workspace_id}/nodes/{document_id}/body/files`
with the returned direct child file ID and the document's observed revision
(null for a new body). The content key needs a live write grant and the
server enforces owner and file version restrictions. Read the body and
downloaded bytes to verify the saved attachment. Attachment deletion still
requires its supported legacy operation.

A separately issued `tzn_manage_` key provides access administration. It
may be restricted to a Workspace or delegated by a configured server operator
for the whole server. The corresponding MCP tools start with
`tsuzunowa_manage_`. They can enumerate membership and key metadata, register
pending content keys on behalf of other accounts, modify/revoke their scopes,
change supported Workspace and Space membership roles, and revoke management
keys. A delegated content key has no usable secret until the target account
claims it using its own signed-in Tsuzunowa session. Management keys cannot
read content or claim another account's secret. Server-level management of
Space membership still requires the manager's own Space-admin access.

A configured server operator can separately delegate invitation and membership
management to an active member of a particular Workspace. The member can issue
a management key with that purpose from Account settings. This key's tools
include invitation listing, inviting, resending and cancelling outstanding
invitations, listing Space membership metadata, and changing permitted member
roles. The account verification mode, including manual approval, governs
invited accounts. Content access and access-key administration require their
respective separate keys. Revoking the membership delegation takes effect on
the next request.
Space membership metadata and changes require direct Space-admin access
or an explicit selection by the server operator. Removing and rejoining a
Workspace membership does not revive its old scoped content or management
credentials. A server operator must renew a membership delegation before the
member issues a new membership-purpose key.

Existing `sc_mcp_` bearer and sidecar-based `/v1` and `/mcp/` transport remain
available with `AGENT_ONLY=false`. Configure new scoped clients independently,
verify reads and an allowed save, then switch their endpoint and credential.
Remove old client credentials when they are no longer needed. Existing legacy
clients retain their account-wide authority; scoped keys cannot use these routes.
The scoped endpoint intentionally supports a smaller operation set and does
not establish a device session, local synchronization cache or WebSocket
subscription. Unsupported operations fail closed on the scoped transport.

Server implementation and full authorization test matrix live in the
`hogawish/tsuzunowa` Agent API feature PR.

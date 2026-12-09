# Tsuzunowa Bridge

Tsuzunowa Bridge gives scripts and MCP clients access to a self-hosted [Tsuzunowa](https://github.com/hogawish/tsuzunowa) instance. It runs separately from the app. Use the Bridge's local admin page to connect a Tsuzunowa account and get a key for REST or MCP.

The first release is a local, source-only preview. It covers the existing REST and MCP tools, file transfers, and reading and replacing the body of a database record. The Bridge's admin page handles accounts and keys. Setup inside the Tsuzunowa app is planned separately.

## Build and run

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

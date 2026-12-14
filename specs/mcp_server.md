# Planning Hub - MCP Server

The goal for this document is to describe the creation of an MCP Server for the CM Planning Hub, including its functional and technical requirements.
This will allow AI models to create release plans and provide already a best-effort plan considering the user's context input.

## Functional Requirements

1. The MCP Server shall implement tools for the Release Plan application.
2. The MCP Server shall provide tools to create or update Release Plan boards.
3. The agent shall send only what it decides: the milestones, the flags, the order of the Epics and the milestone of each Feature. The server shall read the Epics and Features from Azure DevOps in the same call and build the full board (titles, states, sizes, iteration paths and descriptions come from Azure DevOps, never from the agent).
4. The agent must be aware of the JSON structure of its decisions and the server must validate the JSON structure received is valid.

## Technical Requirements

1. Create an MCP server to implement tools that support the functional requirements.
2. The MCP server must be aware of the JSON structure to build a board (similar to `normalizePlan` and `planFromBacklog`) and the APIs that store the board.
3. The MCP server tool that creates or updates a plan must validate the decisions received from the agent, build the board from the Azure DevOps backlog and validate that board strictly before storing it. The tool must return an exception if cannot create or save the board; nothing is stored when any step fails.

## Tools

The MCP server is mounted in the API server at `/api/mcp` (Streamable HTTP, stateless). It provides 7 tools (see `plans/release-plan-mcp-server.md` for the full contract):

| Tool | Purpose |
| --- | --- |
| `list_release_plans` | Paginated list of stored plans (`id`, name, project, `boardUrl`; no board). The `id` is an internal handle used only as `planId`; agents must not show it to the user. |
| `get_release_plan` | One plan with its full board (descriptions included), `id` and `boardUrl`. |
| `get_release_plan_schema` | The JSON Schema of the agent's decisions accepted by validate, create and update (no arguments). |
| `validate_release_plan` | Checks the decisions offline (no Azure DevOps call, no database lookup, no PAT); returns `{valid: true}` or all errors; stores nothing. |
| `create_release_plan` | Looks up the user's saved Azure DevOps project, reads its backlog from Azure DevOps, builds the board from the decisions and stores a new plan. |
| `update_release_plan` | Reads the backlog again with the PAT the user saved for the plan's project, rebuilds the board from the decisions and replaces a plan's board (and optionally its name). |
| `ado_fetch_backlog` | Takes `projectName`, `scopeType`, `scopePath` and reads that saved project's backlog (descriptions included), same result as `POST /api/ado/backlog`. |

Create and update return a link to the board. Every failure (invalid decisions, unknown plan, database or Azure DevOps error) is returned as a tool error with a readable message.

### Inputs

Names are camelCase. `validate_release_plan`, `create_release_plan` and `update_release_plan` share these decisions:

| Argument | Meaning |
| --- | --- |
| `projectName`, `scopeType`, `scopePath` | Flat arguments (there is no `connection` object). `projectName` is the name of one of the user's saved Azure DevOps projects (Settings), matched case-insensitively; `scopeType` is `"area"` or `"iteration"`; `scopePath` is the Area or Iteration path. Required by validate and create (`ado_fetch_backlog` takes only these three); update uses the stored plan's connection and takes none of them. |
| `mode` | `"releases"` (default) or `"sprints"`. |
| `milestones` | The board rows, in order: `{id, name, date?, color?}`. The color defaults by position. |
| `flags` | Milestone flags `{id?, name?, date?, afterMsId}`; default none; only in `sprints` mode. |
| `epicOrder` | Epic ids (integer or string) in board-column order, left to right. `"no-epic"` is the column of the Features without an Epic. |
| `assignments` | `{featureId: milestoneId \| null}`. Keys are Feature ids (integer or numeric string). Features not listed are Unplanned. |

No tool takes a PAT, a project URL, a `source` or a `connection` object. `create_release_plan` also takes `name`; `update_release_plan` takes `planId` and an optional `name` (null keeps the stored name). `update_release_plan` is a full replace of the decisions: `mode` and `flags` default to `releases` and none, so the agent reads the plan with `get_release_plan` and resends what it keeps. Features absent from `assignments` become Unplanned.

### Building the board

1. The server validates the name and the decisions (structure, duplicate milestone and flag ids, flag references, flags only in `sprints` mode, assignment values naming existing milestones or null, repeated `epicOrder` entries), reporting all errors at once, then resolves `projectName` among the signed-in user's saved projects (see Rules) and checks the resulting connection (same messages as `ado_fetch_backlog`, including the host allowlist).
2. It fetches the backlog like `ado_fetch_backlog` does, with the same description truncation.
3. It groups it like the UI does when it creates a board from Azure DevOps: Features under their parent Epic in ascending id order, Features without a returned parent Epic in the Epic "Features without an Epic" (id `no-epic`, state and description empty), which exists only when there are such Features.
4. Epics follow `epicOrder`; the Epics it omits are appended in ascending id order, with `no-epic` last. `"no-epic"` in `epicOrder` does nothing when there are no such Features. An id that is not in the backlog is an error listing every unknown id.
5. An `assignments` key that is not a Feature of the backlog is an error listing every unknown id. Features are Unplanned unless assigned.
6. The board records the project name returned by Azure DevOps, the scope, the fetch time, the connection (`source` and `projectUrl` of the saved project, never the PAT) and the iterations. Sizes are trimmed and upper-cased.
7. The board is validated strictly (see Rules) and stored. On update, all Azure DevOps fields are refreshed and the items that are no longer in the scope disappear (the update acts as a sync).

`validate_release_plan` cannot check Epic and Feature ids, which need the backlog; `create_release_plan` and `update_release_plan` report them.

### Errors

Tool errors are plain text. The messages for decisions are `<path>: <problem>` lines under `Release plan is invalid:`, for example:

- `epicOrder: unknown Epic id(s) not in the backlog: 77, 78. Use the ids of the Epics returned by ado_fetch_backlog (or "no-epic").`
- `assignments: unknown Feature id(s) not in the backlog: 888. Use the ids of the Features returned by ado_fetch_backlog.`
- `assignments['102']: unknown milestone id 'zz'; use the id of an entry in milestones, or null for Unplanned`
- `epicOrder[1]: duplicate Epic id '101'`
- `projectName: is required`, `scopeType: is required`, `scopePath: is required` (validate and create)
- `The plan's project cannot be changed (stored: cloud · Project).` when the backlog's project differs from the stored one.
- `The stored plan has no usable Azure DevOps connection (source, projectUrl, scopeType, scopePath), so it cannot be updated by an agent.`

The plan name, connection and Azure DevOps errors use the existing messages. Structural errors are reported before the reference errors, which need a well-formed input.

## Rules

- **Azure DevOps link required.** Every board stored through MCP carries `source` (kind, project URL, project, scope), built from the saved project and scope, so Sync from ADO always works. `projectType` and `projectName` are derived from `source`, and a plan's project cannot change on update.
- **Strict validation.** Unlike the REST API, MCP rejects unknown keys and wrong types, reports all errors at once, fills optional fields and stores the normalized board, which equals what `normalizePlan` produces. The built board is validated again as a safety net.
- **The JSON Schema of the decisions is the only guidance the server publishes** (the `get_release_plan_schema` tool and the argument schemas of the tools); the server publishes no resources. There is no example board or prompt: the agent, or a skill driving it, decides the milestones and the assignments. The validator checks structure, not intent.
- **Work items come from Azure DevOps.** The agent never sends titles, states, sizes, iteration paths or descriptions; it reads the descriptions with `ado_fetch_backlog` and `get_release_plan` to decide.
- **Bearer-token authentication.** With `AUTH_ENABLED=true` every request to `/api/mcp` needs `Authorization: Bearer <access_token>`, the OIDC provider's access token (a JWT, the same provider as the web login, see `specs/authentication.md`). The server validates it locally: signature against the provider's JWKS (`jwks_uri` and `issuer` from `OIDC_METADATA_URL`; metadata and keys cached, the keys refetched on an unknown `kid`), `iss`, `exp`/`nbf`, and the audience. Only asymmetric algorithms (RS/PS/ES 256-512) are accepted. The user comes from `sub` and the `email`, `name` and `picture` claims; without an e-mail in the token the server reads the provider's userinfo endpoint with the same token (cached for a minute). The user goes through the same checks and upsert as a browser login (`AUTH_ALLOWED_EMAIL_DOMAINS` included).
  - **Issuer rule:** the token `iss` must equal the `issuer` of the provider metadata at `OIDC_METADATA_URL`. If the provider issues tokens with a different `iss` (e.g. `AuthPortal` while the metadata publishes the tenant URL), set the optional `MCP_OIDC_ISSUER` and `iss` must equal it instead. The JWKS and userinfo endpoint still come from the metadata, and the discovery document below keeps advertising the metadata `issuer`.
  - **Audience rule:** with `MCP_OIDC_AUDIENCE` set, the token's `aud` must contain it; otherwise `aud` must contain the resource URL `<PUBLIC_BASE_URL>/api/mcp` (RFC 8707, what MCP clients request) or the client id, or `azp` or `client_id` must equal the client id. The client id is `MCP_OIDC_CLIENT_ID` (optional, the MCP client's own app registration) when set, otherwise `OIDC_CLIENT_ID`; the web login keeps `OIDC_CLIENT_ID`.
  - **Responses**, before any tool runs, as `{errors: [str]}`: 401 with `WWW-Authenticate: Bearer resource_metadata="<PUBLIC_BASE_URL>/.well-known/oauth-protected-resource"` when there is no token, `Bearer error="invalid_token", resource_metadata="..."` when it is malformed, expired or otherwise invalid (or the provider cannot be reached); the URL comes from `PUBLIC_BASE_URL`, never from request headers; 403 when the e-mail domain is not allowed. The token is never logged or echoed. The CSRF header is not required.
  - **Discovery (RFC 9728, MCP authorization spec).** With `AUTH_ENABLED=true` the server answers, without session or CSRF, `GET`/`OPTIONS` (CORS `*`, `Cache-Control: public, max-age=300`) at `/.well-known/oauth-protected-resource/api/mcp` (the RFC form, at the host root), `/.well-known/oauth-protected-resource` and `/api/.well-known/oauth-protected-resource` with `{resource: "<PUBLIC_BASE_URL>/api/mcp", authorization_servers: [<issuer>], bearer_methods_supported: ["header"], resource_name: "Planning Hub Release Plan"}` plus `scopes_supported: [<scope>, …]` when the optional `MCP_OIDC_SCOPES` (space-separated, no fallback to `OIDC_SCOPES`) is set, so MCP clients request those scopes; omitted when empty. `<issuer>` is the `issuer` of the provider metadata at `OIDC_METADATA_URL`, exactly as published. If that metadata cannot be fetched: 503 `{errors: [str]}` (`Cache-Control: no-store`; failures are never cached). With `AUTH_ENABLED=false`: 404. The ingress must route `/.well-known/oauth-protected-resource` to the server (Helm chart does).
  - **Flow of a desktop client:** `POST /api/mcp` without token → 401 with `resource_metadata` → fetch the metadata → read the provider's own metadata → register (dynamic client registration) or use a pre-registered client → authorization code + PKCE with `resource=<PUBLIC_BASE_URL>/api/mcp` → bearer token. **The OIDC provider must support** either dynamic client registration, or a pre-registered public client with PKCE (S256) whose redirect URIs include the desktop app's callback; and issue JWT access tokens whose `aud` matches the audience rule.
  - **Ownership:** plans created through MCP belong to the token's user; `list_release_plans`, `get_release_plan` and `update_release_plan` see what the REST API shows that user (their own plans and unowned ones). A plan not visible to the caller is reported as not found.
  - With `AUTH_ENABLED=false` (development and tests only) the endpoint stays open and plans are unowned.
- **The PAT is never a tool argument.** The tools take the Azure DevOps project *name*; the project URL and the PAT come from the signed-in user's saved projects (`AdoCredential`, Settings). The PAT is decrypted for the call only and is never stored in a board, logged or returned.
  - `create_release_plan` and `ado_fetch_backlog` find the project by `projectName` (trimmed, case-insensitive; with duplicate names the first by name then id wins). The `source` is derived from the saved URL: `cloud` if it is a valid Collaboration Hub URL, else `onprem`. The stored board `source` (`kind`, `projectUrl`, `scopeType`, `scopePath`) is unchanged.
  - `update_release_plan` uses the stored plan's connection and finds the PAT by the stored `projectUrl` (case-insensitive) among the user's saved projects.
  - If no saved project matches, the tool error says so and lists the names the user saved (or that none is saved, to add one in Settings). Unreadable or unconfigured stored PATs report the same messages as the REST API.
  - With `AUTH_ENABLED=false` there is no user and so no saved projects: these tools fail with a clear error (sign-in must be enabled).
- **No delete tool.** Deleting a plan stays a UI action.
- **Descriptions** fetched from Azure DevOps are truncated (see `specs/release_plan.md`).

## Accepted limitations

- Updates are a full replace and the last write wins. An open board does not refresh, so its autosave can overwrite an agent's update and the reverse: the user must close the board while an agent edits it.
- The user must save the Azure DevOps project and PAT in Settings before the agent can use it; the PAT itself never passes through the model's context.
- Access tokens expire (typically within an hour) and the agent must refresh them; the server does not run an OAuth flow for the agent.
- Updates need the plan's project to still be saved (same project URL) and rebuild the board from Azure DevOps, so changes made to the board in the UI that are not in the agent's decisions (for example, work item data edited locally) are lost.

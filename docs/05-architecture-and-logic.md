# MCP4ChatGPT Architecture And Logic

This document explains how the project is wired and how a ChatGPT Web request
travels through the local service.

## Goals

MCP4ChatGPT is a ChatGPT Web connector backend for three related workflows:

- `local_ops`: operate on this Mac through bounded file, command, Git, and terminal tools.
- `web_ops`: use Brave for fast search discovery and Firecrawl for search, scrape, crawl, map, extract, and interaction.
- `knowledge_ops`: maintain a local NotebookLM-like source library with citations, chunk search, fetch, and learning-material helpers.

The public target URL is:

```text
https://mcp.runzhe.uk/mcp
```

Cloudflare Tunnel routes that public HTTPS endpoint to the local service on
`127.0.0.1:8766`. The older `m6.ic2id.fun` IPv6/DDNS + Caddy path is retained
only as a legacy fallback, not the recommended deployment.

## Runtime Topology

```text
ChatGPT Web
  |
  | HTTPS + OAuth bearer token
  v
mcp.runzhe.uk
  |
  | Cloudflare Tunnel
  v
MCP4ChatGPT HTTP server on 127.0.0.1:8766
  |
  +-- local_ops: files, commands, Git
  +-- pdf_ops: PDF inspection, text search, redaction and insertion
  +-- workspace: validated file transactions, recovery, and durable local jobs
  +-- computer_ops: CUA/Sky routing with native macOS helper fallback
  +-- terminal_ops: co-te.py -> Terminal.app / iTerm2 / Termius
  +-- web_ops: Brave Search API + Firecrawl HTTP API
  +-- knowledge_ops: local JSON source store
  +-- browser/ext_ops: local Chrome Extension bridge, persistent browser actions and async jobs
  +-- downstream MCP: allowlisted client connections for selected external MCP servers

Local Open WebUI
  |
  | HTTP without bearer authentication
  v
http://127.0.0.1:8766/search
  |
  +-- brave: Brave Search API
  +-- firecrawl: Firecrawl Search API
  +-- auto: Brave first, Firecrawl fallback
```

The service is intentionally a backend. ChatGPT remains the conversational UI,
reasoning layer, and answer composer.

## Request Flow

1. ChatGPT discovers OAuth metadata from `/.well-known/oauth-authorization-server`.
2. ChatGPT dynamically registers a client at `/oauth/register`.
3. The user opens `/oauth/authorize`, enters `MCP_AUTH_SECRET`, and approves.
4. ChatGPT exchanges the authorization code at `/oauth/token`.
5. ChatGPT calls `/mcp` with `Authorization: Bearer <token>`.
6. `server.py` validates the token, routes JSON-RPC methods, and delegates tool calls to `ToolRegistry`.
7. `tools.py` dispatches the tool to the correct subsystem.
8. The subsystem returns structured data, which is wrapped as MCP text content plus `structuredContent`.

## Public HTTP Endpoints

- `GET /health`: local health check.
- `GET /.well-known/oauth-authorization-server`: OAuth authorization server metadata.
- `GET /.well-known/oauth-protected-resource`: protected resource metadata used by bearer challenges.
- `POST /oauth/register`: dynamic OAuth client registration.
- `GET /oauth/authorize`: local approval page.
- `POST /oauth/authorize`: validates `MCP_AUTH_SECRET` and redirects back with an authorization code.
- `POST /oauth/token`: exchanges authorization code for a signed bearer token.
- `POST /mcp`: JSON-RPC endpoint for MCP methods.
- `GET /mcp`: authenticated Streamable HTTP probe endpoint. Returns `405
  Method Not Allowed` with `Allow: POST` because this server does not expose a
  server-to-client SSE stream.
- `GET|POST /search`: Open WebUI External Search endpoint. It accepts only
  loopback clients using a localhost Host header and is unavailable through the
  public Cloudflare hostname.

Supported MCP methods:

- `initialize`
- `notifications/initialized`
- `ping`
- `tools/list`
- `tools/call`
- `resources/list`
- `resources/read`
- `skills/list`
- `skills/get`
- `server/discover` when the modern protocol is enabled
- `prompts/list`

`POST /mcp` and `POST /gemini/mcp` validate `Host`, enforce an explicit
`Origin` allowlist for browser-originated requests (`MCP_ALLOWED_ORIGINS` plus
the HTTPS `MCP_PUBLIC_BASE_URL` origin; requests without `Origin` are allowed),
and require `Content-Type: application/json` (returning HTTP `415` otherwise).
HTTP responses include `X-Content-Type-Options: nosniff` and
`X-Frame-Options: DENY` (plus `Cache-Control: no-store` on MCP and OAuth
endpoints and a strict CSP on `/oauth/authorize`).

## Tool Registry

All tool schemas and handlers are declared in `src/mcp4chatgpt/tools.py`.
The registry is the only place the HTTP layer knows about individual tools.
Managed Git worktrees and validated coding tasks are exposed via
`local_worktree_*` and `coding_task_*` (scoped by principal and workspace, with
`refs/mcp4chatgpt/scoped-tasks/<task_key>` CAS publication).

Tool names are prefixed by capability:

- `local_*`: local file, command, Git read, strict file transaction, durable job, and managed worktree tools.
- `coding_task_*`: scoped coding-task lifecycle tools on managed Git worktrees.
- `pdf_*`: allowed-root PDF inspection and separate-output editing tools.
- `computer_*`: allowlisted macOS GUI operations routed through CUA/Sky or native helpers.
- `terminal_*`, `app_*`, and `apple_notes_*`: compatibility integrations through co-te.
- `chrome_*`, `browser_*`, and `ext_*`: local Chrome fallback and extension-backed tools.
- `web_*` and `search_web` / `read_webpage`: local Chrome web entrypoints, archive store, plus Brave/Firecrawl APIs.
- `knowledge_*`: local source-library tools.
- `status_dashboard`: read-only, principal-scoped status/jobs/coding-tasks dashboard tool bound to `ui://mcp4chatgpt/status-dashboard.html` (`MCP_UI_APPS_ENABLED=true`).
- configured downstream tools (both `stdio` and allowlisted `http` transports, with optional `lazy_start`) are dynamically namespaced by integration.
- `server_info`: backend status and configuration summary.

This prefix split is deliberate: it helps ChatGPT choose the right capability
and makes future authorization scopes easier to add.

### Progressive capability discovery

The registry keeps a canonical catalog of configured local and allow/deny-filtered
downstream tools. `capability_search` returns concise lexical matches,
`capability_get` returns one complete schema, and `capability_call` validates
arguments against that schema before routing once through the original handler
and audit channel. Search and get are read-only; call has conservative effect
hints. The catalog version hashes stable definitions, while the toolset hash
also includes the exposed profile.

Downstream `notifications/tools/list_changed` triggers bounded, paginated
rediscovery on the client's event loop. Only complete tool tables are published;
the manager reapplies allow/deny filters and the registry copies the definitions
before updating versions. Failed rediscovery retains the last complete table and
exposes `catalog_error` in downstream status. Discovery does not replay tool calls.
Tools/list responses and their audit metadata share one snapshot. Search requires
every whitespace-separated, casefolded term to match name, description, or source.

This server still advertises `listChanged=false` to upstream clients. Clients
must request the catalog again to see downstream updates; no upstream notification
stream or configuration-file hot reload is implemented. Downstream servers that
do not send change notifications retain their startup tool table until restarted.

`MCP_TOOL_EXPOSURE=full` is the default and retains existing tools while
adding the discovery entrypoints. `compact` lists `server_info`, `search_web`,
`read_webpage`, `status_dashboard` (when `MCP_UI_APPS_ENABLED=true`), and the
three discovery entrypoints (`capability_search`, `capability_get`,
`capability_call`). Computer tools are discovered on demand instead of listed
at top level. Exposure is a presentation choice, not an authorization boundary:
server-side per-principal authorization is enforced through
`MCP_STATIC_CLIENT_PROFILES` and `CallContext.allowed_tools` (`full`, `probe`,
`web_knowledge`, `antigravity`).

## Local Ops

`local_ops.py` handles local files, commands, patching, and read-only Git.

Safety rules:

- Every path is resolved to a real absolute path.
- Paths must live under `MCP_ALLOWED_ROOTS`.
- Command execution validates obvious dangerous command patterns before running.
- Command output is redacted and truncated.
- `local_run_command` writes redacted execution records to `logs/commands.jsonl`.
- Git tools are read-only in v1.

`local_apply_patch` is intentionally an exact-text replacement instead of a
general patch parser. It is easy to audit and avoids surprising multi-file edits.

## Terminal Ops

`terminal_ops.py` dynamically loads:

```text
/Users/vickers/Documents/MCP_Creator/codex_work_with_apps/co-te.py
```

That existing project owns the macOS-specific logic:

- Terminal.app history reading.
- iTerm2 session reading.
- Termius guarded context/input.
- AppleScript/System Events calls.
- Secret redaction.
- Dangerous visible-command checks.

MCP4ChatGPT wraps those functions rather than copying them. macOS Automation and
Accessibility permissions still apply to the Python process running this server.

## Web Ops

`web_ops.py` is a thin Brave and Firecrawl adapter. It does not implement a
search index, crawler, or browser cluster locally.

Search and page-processing operations map to these provider endpoints:

- Brave discovery -> `/res/v1/web/search`
- `web_search` -> `/v2/search`
- `web_scrape` -> `/v2/scrape`
- `web_crawl` -> `/v2/crawl`
- `web_map` -> `/v2/map`
- `web_extract` -> `/v2/extract`
- `web_interact` -> scrape plus interact on the returned scrape/session id when available
- `web_add_to_knowledge` -> scrape a page and ingest markdown into the knowledge store

The local `/search` route returns Open WebUI's array contract with `link`,
`title`, and `snippet`. Its `auto` mode tries Brave first and falls back to
Firecrawl when Brave is unavailable or returns no web results. Optional page
fetches use Firecrawl; a single fetch failure is attached to that result and
does not discard the remaining search results.

If a required provider key is not configured, provider-backed operations fail
with `web_ops_not_configured`. This keeps the schema stable while making missing
configuration explicit.

## Knowledge Ops

`knowledge_ops.py` implements a local source library.

Each source record stores:

- `source_id`
- title
- path or URL
- metadata
- content hash
- full text
- chunks with `chunk_id`, offsets, and text

The source id is deterministic from source reference and content hash. Re-adding
the same content replaces the same record.

Current retrieval is simple token-overlap chunk search. It is enough for the v1
NotebookLM-like workflow:

1. Add sources from files, pasted text, or scraped web pages.
2. Search chunks for a question.
3. Fetch the original source or chunk context.
4. Let ChatGPT compose the final answer with citations.

This is not a vector database yet. The tool contract is designed so the backend
can later be replaced by embeddings without changing ChatGPT-facing tool names.

## Data And Logs

Default paths:

- OAuth clients: `data/oauth_clients.json`
- Knowledge store: `data/knowledge/sources.json`
- Audit log: `logs/audit.jsonl`
- Background command log: `logs/commands.jsonl`

Audit events include HTTP activity and tool-call success/failure. They do not
record OAuth tokens or `terminal_send_input` sensitive text. Background command
logs redact obvious secrets before writing command text, stdout, and stderr.

## OAuth Security Notes

- Authorization codes expire after 10 minutes.
- Expired authorization codes are cleaned from memory before creating or
  exchanging codes.
- Pending authorization codes are capped to avoid unbounded memory growth.
- If a code challenge is present, `/oauth/token` requires a matching
  `code_verifier`; omitting it is rejected.

## Configuration

Primary configuration lives in `.env`.
Values already present in the process environment take precedence because the
dotenv loader only fills unset variables. Startup scripts set profile values
before loading the application: ordinary `start` defaults computer control to
off, while explicit `start-full` uses interact mode and the configured full
access allowlist. For tmux launches, `scripts/start.sh` passes the request's
listener, tunnel, and computer profile values into the new session explicitly.

Important variables:

- `MCP_PUBLIC_BASE_URL`: public origin, expected to be `https://mcp.runzhe.uk`.
- `MCP_BIND_HOST` / `MCP_BIND_PORT`: local listener, default `127.0.0.1:8766`.
- `MCP_ALLOWED_HOSTS`: optional comma-separated additions to the HTTP `Host`
  header allowlist. Defaults already include `localhost`, `127.0.0.1`, `::1`,
  `MCP_BIND_HOST`, and the hostname from `MCP_PUBLIC_BASE_URL`.
- `MCP_ALLOWED_ORIGINS`: optional comma-separated bare origins allowed on
  browser-originated requests to `/mcp` and `/gemini/mcp` (in addition to the
  HTTPS `MCP_PUBLIC_BASE_URL` origin).
- `MCP_AUTH_SECRET`: local approval secret and token signing key.
- `MCP_STATIC_TOKEN` / `MCP_STATIC_CLIENTS`: optional static bearer credentials
  with named principal isolation (`static-mcp:<name>`).
- `MCP_STATIC_CLIENT_PROFILES`: optional `name=profile` server-side tool
  allowlist mappings (`full`, `probe`, `web_knowledge`, `antigravity`).
- `MCP_LOCAL_AUTH_DISABLED`: loopback bypass only; rejected at startup when
  combined with `MCP_PERSONAL_FULL_ACCESS=1`.
- `MCP_UI_APPS_ENABLED`: serves `status_dashboard` and
  `ui://mcp4chatgpt/status-dashboard.html` (default `true`).
- `MCP_TOOL_EXPOSURE`: `full` (default) or `compact`; controls `tools/list`
  only and does not replace `MCP_STATIC_CLIENT_PROFILES`.
- `MCP_ALLOWED_ROOTS`: roots allowed for file, command, Git, and patch tools.
- `MCP_CO_TE_PATH`: path to the reusable macOS terminal backend. If unset, the
  default is the sibling path `../codex_work_with_apps/co-te.py` relative to
  this project directory.
- `FIRECRAWL_API_KEY`: enables web tools.
- `KNOWLEDGE_ROOTS`: roots allowed for adding local knowledge sources.
- `KNOWLEDGE_STORE_DIR`: local source-library data directory.

## Deployment

Recommended deployment:

1. Run `MCP4ChatGPT.command` or `scripts/start.sh` manually while testing.
2. Run `scripts/start_tunnel.sh` to start the named Cloudflare Tunnel.
3. Cloudflare routes `https://mcp.runzhe.uk` to `127.0.0.1:8766`.
4. Create or update the ChatGPT Web connector with OAuth and MCP URL `https://mcp.runzhe.uk/mcp`.

`deploy/cloudflared-mcp4chatgpt.yml` is the active public-exposure template.
`deploy/Caddyfile.example` is retained only for the older `m6.ic2id.fun`
IPv6/DDNS Caddy path.
`deploy/com.vickers.mcp4chatgpt.plist` is a starter template.
The launchd template is intentionally not auto-starting; turn on `RunAtLoad`
and `KeepAlive` only after you accept the background-service risk.

Recommended daily workflow:

- Start: `scripts/start.sh` or menu option 1 in `MCP4ChatGPT.command`.
- Start tunnel: `scripts/start_tunnel.sh`.
- Check: `scripts/status.sh` or menu status.
- Stop tunnel: `scripts/stop_tunnel.sh`.
- Stop: `scripts/stop.sh` or menu option 2.
- Logs: `scripts/open_logs.sh` or menu option 4.

## Background Service Risk

If installed as a login item, this service keeps a Python process running in
the background. That process listens on the configured local port and exposes
the MCP tool surface to whatever HTTPS reverse proxy you put in front of it.

Operational impact:

- It consumes a small amount of memory while idle.
- A crash loop can create repeated process launches.
- macOS may show it under Login Items as `python3` because Python is the launcher.

Security impact:

- If reverse-proxied publicly, OAuth and HTTPS become mandatory.
- Unknown `Host` headers are rejected before route handling; keep
  `MCP_ALLOWED_HOSTS` limited to trusted public/reverse-proxy names.
- `MCP_ALLOWED_ROOTS` should remain narrow.
- Brave and Firecrawl keys are loaded from the local environment; OAuth client
  data lives under the configured project data directory.
- Terminal tools may trigger macOS Automation/Accessibility prompts and should not be enabled casually as an always-on service.

## Current Limits

- No audio/video overview generation.
- No custom crawler/browser infrastructure.
- Direct `local_git_*` tools remain read-only; isolated Git worktree commits,
  publication, and fast-forward integration happen through `coding_task_*`.
- Knowledge retrieval is lexical, not embedding-based.
- The HTTP MCP transport is a lightweight Streamable HTTP-compatible JSON-RPC
  implementation, not a full SDK-generated transport. It returns JSON responses
  for request POSTs, `202` with an empty body for notifications, and declines
  standalone SSE streams with `405`.
- Downstream `http` integrations are supported with explicit `allow_tools` and
  optional `lazy_start`.

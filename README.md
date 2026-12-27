# MCP4ChatGPT

### Local Chrome search and RAG

Reload the unpacked extension at `chrome://extensions` after updating, then restart
the MCP service and refresh the client's tool list. The existing authenticated
WebSocket bridge and Chrome permissions are reused; no search API key is needed.

- `ext_search_web(query, result_count=5)`: search Bing in a temporary inactive Chrome tab.
- `ext_read_webpage(url, max_chars=30000)`: extract rendered article/main/body text using the local browser session.
- `ext_web_rag(query, result_count=3, max_chunks=6, save_sources=false)`: search, read pages, and return Chinese/English BM25-ranked chunks with source URLs and citation IDs. The calling model generates the answer using this evidence. Set `save_sources=true` to retain page text for `knowledge_fetch` and other knowledge tools.
- `search_web(query, backend="browser")`: the unified search entry point now defaults to the same Chrome Extension route. Use `backend="auto"` only when API fallback is acceptable, or select `brave` / `firecrawl` explicitly.

Only operation-owned temporary tabs are closed. Failed pages are reported individually.
CAPTCHA, consent screens, changed Bing markup, and pages that render late may prevent
extraction; the tools do not bypass these. This is lexical retrieval, not embeddings.
Open WebUI `/search` retains its API-backed behavior. Use `ext_web_rag` when ranked page chunks and citation metadata are needed in addition to search results.

ChatGPT Web-connectable MCP server for:

- local ops: files, commands, Git, and macOS terminal interaction
- web ops: Firecrawl-style search, scrape, crawl, map, extract, interact
- knowledge ops: NotebookLM-like local source library, search, citations, summaries, quizzes, and flashcards

The intended public connector URL is:

```text
https://mcp.runzhe.uk/mcp
```

`m6.ic2id.fun` is the older IPv6/DDNS endpoint. ChatGPT connector backends need
an IPv4-reachable public route, so the recommended deployment uses Cloudflare
Tunnel on `mcp.runzhe.uk`.

## Quick Start

```bash
cp .env.example .env
uv sync --extra dev
.venv/bin/python -m pytest -q
scripts/dev.sh
```

The full pytest command includes function-style tests. Native and CUA macOS GUI
acceptance tests and the pinned mcpc integration are opt-in; run them separately
on the intended desktop or test service after granting the required permissions.
A passing simulated suite does not verify interaction with the user's live
desktop or ChatGPT connector.

The MCP tool list defaults to `full`. Set `MCP_TOOL_EXPOSURE=compact` in a
separate test launch to inspect the reduced discovery surface. Hidden legacy
tools remain callable; see `docs/05-architecture-and-logic.md`.

The server defaults to `127.0.0.1:8766`. Use Cloudflare Tunnel for public HTTPS.

For the full architecture, request flow, data model, and deployment logic, read
`docs/05-architecture-and-logic.md`.
For an index that separates current implementation guidance, historical plans,
handoffs, and review/acceptance records, read `docs/README.md`.

## Recoverable file operations

For existing ordinary UTF-8 files, `local_strict_write_file` and
`local_strict_apply_patch` add a durable `operation_id` to the existing
`local_read_text` version check. Retry a lost response with the same ID and
identical arguments, then use `local_operation_status` or the explicit
`local_operation_reconcile` if the result is uncertain. These tools are
discoverable in compact exposure. The existing file tools retain their current
contract. Scope, metadata limits, retention and rollout details are in
`docs/39-strict-file-tool-integration-2026-09-29.md`.

## Local Controller

The default local workflow is visible and manual, not a login background item.

Use the scripts directly:

```bash
scripts/start.sh
scripts/start_tunnel.sh
scripts/status.sh
scripts/stop_tunnel.sh
scripts/stop.sh
scripts/open_logs.sh
```

Or double-click:

```text
MCP4ChatGPT.command
```

The controller starts the service only when requested, writes a PID file at
`tmp.service.pid`, and stops the service when you choose Stop. It does not
install anything into Login Items.

Useful controller commands:

For the existing Lucky Cloudflare Tunnel on N100, restart the Mac service with:

```bash
sh scripts/start_public_n100.sh
```

This uses the public OAuth origin `https://mcp.runzhe.uk`, listens on all IPv4
network interfaces (`0.0.0.0`), and leaves the tunnel managed by N100.
In external tunnel mode, startup succeeds once the Mac service is healthy.
The controller reports public health separately at the configured public URL.
Use `./MCP4ChatGPT.command check` to verify public reachability and OAuth discovery.

This profile restores the network settings used before commit `000b7f3` (2026-09-23).
You can also run `./MCP4ChatGPT.command restart-public` directly.
The public profile defaults to `compact`: `server_info`, `search_web`,
`read_webpage`, `capability_search`, `capability_get`, and `capability_call`.
Other capabilities are discovered on demand.
For a full-list comparison or rollback, run
`MCP_PUBLIC_TOOL_EXPOSURE=full ./MCP4ChatGPT.command restart-public`.
Plain `start` / `restart` use local defaults and cannot serve the N100 tunnel.

```bash
./MCP4ChatGPT.command status
./MCP4ChatGPT.command check
./MCP4ChatGPT.command tail
./MCP4ChatGPT.command rotate-logs
./MCP4ChatGPT.command cleanup
./MCP4ChatGPT.command clean-restart
```

## Logs And Rotation

Runtime logs are written under `logs/`:

- `audit.jsonl`: HTTP, MCP request, and tool-call audit events.
- `service.out.log` / `service.err.log`: MCP server stdout/stderr when started through scripts.
- `cloudflared.out.log` / `cloudflared.err.log`: Cloudflare Tunnel output.
- `caddy.out.log` / `caddy.err.log`: retained for the older Caddy path.

`audit.jsonl` rotates automatically inside the MCP process when the day changes
or the file exceeds `MCP_LOG_ROTATE_BYTES` (default: 20 MB). Rotated audit logs
are compressed as `.jsonl.gz`.

Old rotated logs are archived by day into:

```text
logs/archive/YYYY-MM-DD.logs.tar.gz
```

The controller runs `scripts/rotate_logs.sh` during `start`, `status`, and
`check`. You can also run it manually:

```bash
./MCP4ChatGPT.command rotate-logs
```

Archive retention is controlled by `MCP_LOG_RETENTION_DAYS` (default: 30).

## Codex/co-te Helper Cleanup

Codex and local app-control bridges can leave lightweight helper processes such
as `co-te.py` or `cua_node/bin/node_repl`. Audit them without killing anything:

```bash
./MCP4ChatGPT.command cleanup
```

The underlying script is intentionally dry-run by default. To terminate only
eligible candidates older than the age threshold:

```bash
scripts/cleanup_codex_co_te.sh --kill --min-age-sec 1800
```

It only targets the known `co-te.py` and Codex `node_repl` helper paths, and it
skips helpers descended from the current MCP service.

For a full one-command refresh, stop this MCP service, clear all known
Codex/co-te helpers, and start the MCP service again:

```bash
./MCP4ChatGPT.command clean-restart
```

`restart-clean` is accepted as an alias. This is intentionally separate from
plain `restart`, which only restarts the MCP service and Cloudflare Tunnel.

## Google Antigravity

Both Antigravity plugins authenticate with a named static bearer token via
[`MCP_STATIC_CLIENTS`](#optional-static-mcp-token) and enforce server-side
least privilege via `MCP_STATIC_CLIENT_PROFILES` (for example,
`antigravity-local=antigravity,antigravity-https=antigravity`). Unauthenticated
loopback bypass (`MCP_LOCAL_AUTH_DISABLED=1`) is rejected when combined with
`MCP_PERSONAL_FULL_ACCESS=1`.

### Local desktop setup

The [local loopback plugin](deploy/antigravity/mcp4chatgpt) is an opt-in
install packaged outside `.agents/plugins/` so opening this repository never
shadows your configured global plugin credentials. It connects to the running
service at `http://127.0.0.1:8766/mcp` using
`Authorization: Bearer ${MCP4CHATGPT_TOKEN}` supplied through the plugin setup
dialog.

1. Provision a dedicated token (such as `antigravity-local`) in
   `MCP_STATIC_CLIENTS` and map it to `antigravity` in
   `MCP_STATIC_CLIENT_PROFILES`.
2. Run `curl -fsS http://127.0.0.1:8766/health` to check the service, then
   validate and install the package:
   `agy plugin validate deploy/antigravity/mcp4chatgpt --strict` and
   `agy plugin install deploy/antigravity/mcp4chatgpt`.
3. Enable **MCP4ChatGPT** under **Plugins > Installed** and enter the token.

To verify a call from the Antigravity App:

1. Open a new conversation in the project with **This computer** selected.
2. Type `@MCP4ChatGPT` in the message box and select the **MCP4ChatGPT**
   plugin from the suggestions. This inserts a **MCP4ChatGPT** chip in the
   message box.
3. After the chip, enter “Call `server_info` once and return the service name
   and version,” then send the message. A successful call returns
   `mcp4chatgpt` and its running version. The service audit log records a
   successful `tool_call` for `server_info` with `auth_mode=static_bearer`.

### Authenticated HTTPS setup

The [HTTPS plugin](deploy/antigravity/mcp4chatgpt-https) is an opt-in install.
Its `serverUrl` must match the deployed MCP resource URL, including the
`/mcp` path. The bundled value is `https://mcp.runzhe.uk/mcp`.

1. Provision a dedicated named token for Antigravity (such as
   `antigravity-https`) in [`MCP_STATIC_CLIENTS`](#optional-static-mcp-token)
   and map it in `MCP_STATIC_CLIENT_PROFILES`.
2. Run `agy plugin validate deploy/antigravity/mcp4chatgpt-https --strict` and
   `agy plugin install deploy/antigravity/mcp4chatgpt-https`.
3. In **Plugins > Installed**, enable **MCP4ChatGPT HTTPS** and supply the
   token in its setup dialog. The plugin sends it in the Authorization header.
4. In a fresh conversation, select the **MCP4ChatGPT HTTPS** plugin using the
   `@` menu and run the same `server_info` or `status_dashboard` check.

For an OAuth client, use the canonical HTTPS URL from the server's protected
resource metadata. The metadata is derived from `MCP_PUBLIC_BASE_URL`,
so using a loopback URL with a deployment configured for a public origin
causes a resource mismatch. The server uses dynamic client registration
and issues 24-hour access tokens. This registration path works independently
of Client ID Metadata Documents (CIMD). OAuth clients currently need to
reauthorize when a token expires.

### Local stdio desktop pilot (co-te + Computer Use)

The [desktop stdio plugin](deploy/antigravity/mcp4chatgpt-desktop) is a
separate, opt-in local entrypoint that runs without starting the HTTP service
on `8766` and requires no HTTP bearer token. It launches a single lightweight
Python process (`python -s -m mcp4chatgpt.desktop_stdio`) with zero Node/`npx`
subprocesses, exposing 14 tools: 4 core `co-te` terminal/context tools
(`terminal_list_supported_apps`, `app_get_context`, `terminal_run_command`,
`terminal_send_input`) and 10 window-scoped `computer_*` tools
(`computer_permissions`, `computer_list_apps`, `computer_get_state`,
`computer_screenshot`, `computer_launch_app`, `computer_activate_window`,
`computer_click`, `computer_press_key`, `computer_type_text`,
`computer_type_keyboard`).

- Startup and `tools/list` use only Python stdlib and static tool schemas
  (no `ToolRegistry`, `jsonschema`, `PyMuPDF`, or downstream MCP manager).
- `.env` parsing is strictly allowlisted to non-secret desktop keys; master
  secrets (`MCP_AUTH_SECRET`, `MCP_STATIC_*`, API keys, TLS paths) are never
  loaded.
- `co-te` loads lazily in-process, and native Swift AX / CUA helpers start
  only on the first `computer_*` call. An idle reaper terminates owned helpers
  after `MCP_DESKTOP_IDLE_SEC` (default `120` seconds) while strictly
  protecting in-flight calls and the 45-second snapshot window. `stdin` EOF
  stops any owned helpers created by this process without touching other
  sessions.
- **Intentional boundary**: everyday logged-in Chrome Extension automation is
  not bundled in `mcp4chatgpt-desktop` and continues through the running local
  HTTP service (`http://127.0.0.1:8766/mcp`).

Validate and install when ready:

```sh
agy plugin validate deploy/antigravity/mcp4chatgpt-desktop --strict
agy plugin install deploy/antigravity/mcp4chatgpt-desktop
```

### Tool availability, security, and MCP Apps

Both HTTP plugins configure `enabledTools` with the 23 host-complementary
`antigravity` tools (status dashboard, logged-in Chrome reading/archiving,
knowledge store, read-only job/worktree/coding-task inspection, and PDF
read/search) and eagerly load `server_info` and `status_dashboard`.
`enabledTools` only controls which tools the client presents to the model; the
server independently enforces `MCP_STATIC_CLIENT_PROFILES` through
`CallContext.allowed_tools` on `tools/list`, direct `tools/call`, aliases, and
`capability_call`. Antigravity App 2.43.1 may still display the server's
advertised tools in plugin details, while the agent sees only `enabledTools`.

For loopback-only interactive Chrome Extension workflows while the HTTP service
is running, you can opt in by mapping the local static client to the
`antigravity_local` profile in `MCP_STATIC_CLIENT_PROFILES` (for example,
`antigravity-local=antigravity_local,antigravity-https=antigravity`) and using
the 34-tool loopback template at
[`deploy/antigravity/mcp4chatgpt-local`](deploy/antigravity/mcp4chatgpt-local).
This adds the 11 interactive extension tools (`ext_list_tabs`,
`ext_get_active_tab`, `ext_get_dom`, `ext_get_element_state`,
`ext_get_selection`, `ext_screenshot`, `ext_navigate`, `ext_click_element`,
`ext_fill_input`, `ext_run_js`, `ext_listen_changes` — 34 tools total) while
keeping remote HTTPS (`deploy/antigravity/mcp4chatgpt-https`) restricted to the
23 read/knowledge tools and keeping shell/file/desktop tools blocked. The HTTP
server enforces **direct-loopback transport isolation** on `antigravity_local`:
requests arriving from non-loopback IPs, non-loopback `Host` / `Origin`
headers, or carrying reverse-proxy/tunnel headers (`Forwarded`,
`X-Forwarded-*`, `X-Real-IP`, `CF-Connecting-IP`, `CF-RAY`, `True-Client-IP`,
`Via`) are rejected with HTTP `403` (`loopback_only_profile`).

The `status_dashboard` tool ships a read-only, single-file `ui://` MCP App
(`ui://mcp4chatgpt/status-dashboard.html`, MIME `text/html;profile=mcp-app`)
with `aux_pane` and `global` Antigravity entrypoints and plain-text fallback
output for CLI surfaces. Set `MCP_UI_APPS_ENABLED=false` to disable the UI
resource and tool. The HTTP transport validates `Host`, browser `Origin`
headers (`MCP_ALLOWED_ORIGINS` plus HTTPS `MCP_PUBLIC_BASE_URL`), and strict
`Content-Type: application/json` on `POST /mcp`, and implements MCP `ping`.

## ChatGPT Connector

Use OAuth authentication.

OAuth endpoints:

- `/.well-known/oauth-authorization-server`
- `/.well-known/oauth-protected-resource`
- `/oauth/register`
- `/oauth/authorize`
- `/oauth/token`

MCP endpoint:

- `/mcp`

During OAuth authorization, enter `MCP_AUTH_SECRET` on the local approval form.

Dynamic registration defaults to `client_secret_post`. Existing clients must send their registered client secret when exchanging a code. Clients that cannot retain a secret can re-register explicitly with `token_endpoint_auth_method: none` and use S256 PKCE. Existing bearer tokens remain valid until their normal expiry.

### Optional static MCP token

Set `MCP_STATIC_TOKEN` in the private `.env` and restart the service to enable a
second authentication method on `/mcp`. Generate a separate token with
`openssl rand -hex 32`. The static token has no built-in expiry. Replace or
remove it and restart to revoke it. Existing OAuth connections continue using
their own credentials.

For separate task owners, set `MCP_STATIC_CLIENTS=phone=<token1>,desktop=<token2>`
in the private environment, using a different generated token for each connector,
and restart. Names use 1–64 letters, digits, underscores or hyphens. Keep the
name when rotating its token to retain its tasks. Changing or reusing a name
changes who owns that task history. Connections sharing a token share its owner.
The optional legacy `MCP_STATIC_TOKEN` retains its existing shared tasks.
Named clients start with separate task histories and use the same endpoints
and token formats as the legacy credential.

With static authentication enabled, OAuth clients discover the issuer at
`/oauth` through `/.well-known/oauth-protected-resource/mcp`, then read
`/.well-known/oauth-authorization-server/oauth`. Origin-wide discovery URLs
return 404. A Gemini connection previously associated with OAuth can still
open the authorization page after a successful static `tools/list`. The
registration, authorization and token exchange endpoints keep their existing URLs.

Use `Authorization: Bearer <token>` when the client supports headers. For a
Gemini URL-only connector, enter `https://mcp.example.com/gemini/mcp?mcp_token=<token>` with
your MCP host and token. Leave OAuth client credentials blank for this method.
The complete URL is a credential. Use HTTPS and keep it out of shared logs,
screenshots and messages. The server omits query strings from its HTTP audit
messages. Reverse proxies and clients manage their own logging.

If Gemini keeps opening the old OAuth account link, and your HTTPS ingress
already serves this MCP on another port of the same host, create a connection
using that port, for example `https://mcp.example.com:8443/gemini/mcp?mcp_token=<token>`.
To verify the connection, select it from the `@` menu in a new Gemini chat,
ask it to call `capability_search`, and check the audit log for `tools/call`
with `auth_mode=static_query` followed by a successful `tool_call`.

### Refreshing ChatGPT tool actions after server changes

ChatGPT keeps an app-side snapshot of the MCP tool/action definitions it has
scanned and approved. Restarting MCP4ChatGPT, reauthorizing OAuth, or reloading
the Chrome extension does **not** by itself guarantee that newly added or
renamed tools become available in an existing ChatGPT app connection.

After changing the MCP tool surface, use the ChatGPT app's **Refresh** / **Scan
Tools** action (wording depends on the ChatGPT UI) and review the updated tool
set. If the current app-management UI does not provide a refresh action,
recreate the development app/connection so ChatGPT scans `/mcp` again. New
server tools can be fully functional for other MCP clients while remaining
invisible to ChatGPT until this app-side snapshot is refreshed.

Chrome-extension reload is a separate operation: use it after changing
`src/chrome_extension/*`, not as a substitute for refreshing ChatGPT's MCP tool
snapshot.

### Personal ChatGPT Skill without developer identity verification

The repository includes a ready-to-copy
[`local-web-access` personal Skill](chatgpt_skills/local-web-access/SKILL.md) and its
[`agents/openai.yaml`](chatgpt_skills/local-web-access/agents/openai.yaml) MCP
dependency. Create it at [ChatGPT Skill editor](https://chatgpt.com/skills/editor)
after connecting 4GPT. This path uses the personal Skills page and does not
require the developer identity verification shown by the public plugin
submission portal. The MCP connection and OAuth authorization are still
required. Follow the [installation and live verification guide](docs/36-chatgpt-personal-skill-2026-09-29.md).

The MCP-advertised Skill remains available for the separate public Scan Tools
import path. Refreshing the personal 4GPT plugin's tools does not import that
server Skill into the personal Skills page. Explicitly selecting the personal
Skill is the reliable routing path; implicit invocation is a best-effort
convenience and is not treated as a correctness guarantee.

## Open WebUI

Open WebUI can use the same public MCP endpoint through its native MCP external
tool support:

- Type: `MCP (Streamable HTTP)`
- URL: `https://mcp.runzhe.uk/mcp`
- Auth: `OAuth 2.1`

Do not add this endpoint as an OpenAPI tool server. The `/mcp` route speaks
JSON-RPC MCP over Streamable HTTP; OpenAPI compatibility would require a
separate `mcpo` proxy.

Open WebUI can also use MCP4ChatGPT as an External Web Search provider:

- Enable Web Search: `on`
- Search Engine: `external`
- External Search URL: `http://127.0.0.1:8766/search`
- External Search API Key: leave blank

The `/search` endpoint is separate from `/mcp` and is intentionally restricted
to localhost requests. Do not configure the public `mcp.runzhe.uk/search` URL.
Open WebUI sends a JSON POST body and receives the result array its External
Search API expects. GET remains available locally for diagnostics.

```text
/search?q=latest OpenAI news&engine=brave
/search?q=latest OpenAI news&engine=firecrawl
/search?q=latest OpenAI news&engine=auto&fetch=true
```

Use `engine=brave` for fast URL discovery through Brave Search. Use
`engine=firecrawl` to search through Firecrawl. Add `fetch=true` only when you
want MCP4ChatGPT to scrape the top results through Firecrawl and include page
markdown, because that consumes Firecrawl credits. Open WebUI normally uses
`OPEN_WEBUI_SEARCH_DEFAULT_ENGINE`; to force an engine in its admin settings,
append `?engine=brave`, `?engine=firecrawl`, or `?engine=auto` to the External
Search URL. URL parameters take precedence over fields in Open WebUI's JSON
body. In `auto` mode, Brave is tried first and Firecrawl is used when Brave is
unavailable or returns no web results. If an optional Firecrawl page fetch
fails, the original search result is retained without page markdown.

## Tool Groups

- `local_*`: allowed-root file access, safe command execution, read-only Git, exact-text patching
- `pdf_*`: inspect PDF metadata/text, search selectable text, permanently redact/replace text, and insert text with PyMuPDF; mutations write a separate PDF under `MCP_ALLOWED_ROOTS`
- `computer_*`: allowlisted macOS GUI automation through CUA/Sky with native helper routing and identity-bound windows/snapshots
- `local_*_job`: durable command jobs with status, logs, cancellation, and operation-id replay protection
- configured downstream MCP tools: namespaced calls to the enabled integrations
- `terminal_*`: compatibility tools for co-te terminal context/input and visible terminal commands
- `app_*`: co-te macOS app context reads and Accessibility-backed text writeback
- `apple_notes_*`: read-only Apple Notes SQLite inspection, listing, reading, and search through co-te
- `chrome_*` / `browser_*`: lightweight Google Chrome fallback via local AppleScript; no extension required
- `ext_*`: enhanced Chrome tab context and interaction through the optional unpacked Chrome extension
- `web_*`: Brave search plus Firecrawl-backed search, scrape, crawl, map, extract, interact, and add-to-knowledge
- `knowledge_*`: local source library, chunk search, source fetch, summary, study guide, quiz, flashcards
- `ext_*_job`: durable asynchronous Chrome extension operations

Firecrawl-backed tools require `FIRECRAWL_API_KEY`; Brave search requires
`BRAVE_SEARCH_API_KEY`. If the relevant key is missing, the tools remain visible
but return `web_ops_not_configured`.

## Chrome Context

The browser capability is layered:

- `browser_*` and `chrome_*` are the stable fallback. They read the front Google Chrome tab through local AppleScript and keep working even when no extension is installed.
- `ext_*` uses `src/chrome_extension/` plus a local WebSocket bridge on `127.0.0.1:8765`. It adds real tab listing, DOM reads, selection reads, screenshots, navigation, clicking, form filling, opt-in JavaScript execution, and short page-change listening.

Install the Python dependencies in the service environment so the bridge can import `websockets`:

```bash
.venv/bin/python -m pip install -e .
```

Start the service, then load the unpacked extension from:

```text
src/chrome_extension
```

The extension popup needs a bridge token. It is not written into this README
because it is derived from the local `.env` `MCP_AUTH_SECRET`. Copy the current
token to the macOS clipboard with:

```bash
scripts/extension_token.sh
```

Then paste it into the extension popup's token field.

To print the token manually instead, run:

```bash
source .env
PYTHONPATH=src .venv/bin/python - <<'PY'
from mcp4chatgpt.ext_bridge import _derive_token
import os
print(_derive_token(os.environ["MCP_AUTH_SECRET"]))
PY
```

By default screenshots are saved under `data/screenshots/` and MCP returns the
file path instead of embedding the full image payload. `ext_run_js` remains
disabled until you explicitly enable "Allow JS execution" in the extension
popup. Direct User Scripts execution requires Chrome 135 or newer. On Chrome
138 and newer, also open the extension's details page and enable Chrome's
"Allow User Scripts" setting. The tool prefers `chrome.userScripts.execute` in
Chrome's isolated User Scripts world, so target-page CSP does not require
`unsafe-eval`. A MAIN-world `chrome.scripting.executeScript` path is retained
only as a compatibility fallback when the User Scripts API is unavailable.
Requiring the per-extension User Scripts permission is an intentional security
and compatibility decision for this project's local modern-Chrome target, not
a defect or a reason to reverse the execution order. See
[`docs/chrome_extension.md`](docs/chrome_extension.md#user-scripts-兼容性设计决策)
for the rationale and official Chrome references.

## Command Execution Modes

### Background Shell Mode

Tool:

- `local_run_command`

Characteristics:

- Runs in the background under an allowed cwd.
- Does not display in the current Terminal window.
- Returns stdout/stderr to ChatGPT.
- Writes a local execution log to `logs/commands.jsonl`.

Use `local_command_log_tail` to read recent background command logs through MCP.

### Visible Terminal Mode

Tools:

- `terminal_run_command`
- `terminal_send_input`

Characteristics:

- Writes into the front Terminal.app, iTerm2, or Termius tab.
- The user can see the command or input in the real terminal window.
- `terminal_run_command` sends a visible command and presses Return.
- `terminal_send_input` can set `press_return=false` to paste without executing.
- Best for explicit requests to run or paste something in the visible terminal.

## HTTPS Exposure

Recommended:

```bash
scripts/start.sh
scripts/start_tunnel.sh
```

Cloudflare Tunnel routes `https://mcp.runzhe.uk` to the local service at
`http://127.0.0.1:8766`. Its config is in
`deploy/cloudflared-mcp4chatgpt.yml`.

The Caddy configs for `m6.ic2id.fun` are retained only as a legacy IPv6/DDNS
deployment option, not the recommended ChatGPT Web path.

The included launchd plist is a manual template only. It is configured with
`RunAtLoad=false` and `KeepAlive=false` by default so it does not become a
login background item unless you explicitly install and modify it.

## Safety Notes

This is a full local-ops server. It can read/write allowed files and run allowed commands. Keep it behind OAuth and HTTPS. Set `MCP_ALLOWED_ROOTS` narrowly. The HTTP server rejects unknown `Host` headers by default; use `MCP_ALLOWED_HOSTS` only for additional trusted reverse-proxy hostnames.

Browser research tools are intentionally operator-trusted by default on this self-hosted, on-demand MCP. They may navigate directly to localhost, RFC1918/private IPs, CGNAT/Tailscale-style addresses, `.local` names, and single-label intranet hosts. Set `MCP_BROWSER_RESEARCH_STRICT_NETWORK=1` only if you want the older restrictive network preflight; `MCP_BROWSER_RESEARCH_ALLOW_HOSTS` remains available as an exception list in that strict mode. Strict-mode archive attachments validate every redirect and use direct connections pinned to a checked DNS address.

co-te tools reuse `/Users/vickers/Documents/MCP_Creator/codex_work_with_apps/co-te.py`; macOS Automation, Accessibility, and Apple Notes Full Disk Access permissions still apply to the process running this server.

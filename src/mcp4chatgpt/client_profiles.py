"""Server-side per-principal tool authorization profiles.

Client-side ``enabledTools`` only filters what a client displays to the model.
These profiles enforce least-privilege boundaries on the server through
``CallContext.allowed_tools`` for both ``tools/list`` and ``tools/call``
(including legacy aliases and ``capability_call`` dispatch).
"""
from __future__ import annotations

import functools
import re

PROFILE_FULL = "full"
PROFILE_PROBE = "probe"
PROFILE_WEB_KNOWLEDGE = "web_knowledge"
PROFILE_ANTIGRAVITY = "antigravity"
PROFILE_ANTIGRAVITY_LOCAL = "antigravity_local"

_CLIENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

PROBE_TOOLS: frozenset[str] = frozenset({
    "server_info",
    "status_dashboard",
})

WEB_KNOWLEDGE_TOOLS: frozenset[str] = frozenset({
    "server_info",
    "status_dashboard",
    "search_web",
    "read_webpage",
    "ext_connection_status",
    "ext_web_rag",
    "ext_archive_webpage",
    "web_archive_search",
    "web_archive_fetch",
    "web_archive_versions",
    "web_archive_snapshots",
    "web_archive_attachments",
    "web_add_to_knowledge",
    "knowledge_add_source",
    "knowledge_list_sources",
    "knowledge_search",
    "knowledge_fetch",
    "knowledge_summarize",
    "knowledge_study_guide",
})

ANTIGRAVITY_TOOLS: frozenset[str] = frozenset({
    "server_info",
    "status_dashboard",
    "search_web",
    "read_webpage",
    "ext_connection_status",
    "ext_web_rag",
    "ext_archive_webpage",
    "web_archive_search",
    "web_archive_fetch",
    "web_add_to_knowledge",
    "knowledge_add_source",
    "knowledge_list_sources",
    "knowledge_search",
    "knowledge_fetch",
    "knowledge_summarize",
    "local_list_jobs",
    "local_job_status",
    "local_job_logs",
    "coding_task_inspect",
    "local_worktree_list",
    "local_worktree_status",
    "pdf_inspect",
    "pdf_search_text",
})

ANTIGRAVITY_LOCAL_EXT_TOOLS: frozenset[str] = frozenset({
    "ext_list_tabs",
    "ext_get_active_tab",
    "ext_get_dom",
    "ext_get_element_state",
    "ext_get_selection",
    "ext_screenshot",
    "ext_navigate",
    "ext_click_element",
    "ext_fill_input",
    "ext_run_js",
    "ext_listen_changes",
})

ANTIGRAVITY_LOCAL_TOOLS: frozenset[str] = ANTIGRAVITY_TOOLS | ANTIGRAVITY_LOCAL_EXT_TOOLS

CLIENT_PROFILE_ALLOWLISTS: dict[str, frozenset[str] | None] = {
    PROFILE_FULL: None,
    PROFILE_PROBE: PROBE_TOOLS,
    PROFILE_WEB_KNOWLEDGE: WEB_KNOWLEDGE_TOOLS,
    PROFILE_ANTIGRAVITY: ANTIGRAVITY_TOOLS,
    PROFILE_ANTIGRAVITY_LOCAL: ANTIGRAVITY_LOCAL_TOOLS,
}

VALID_CLIENT_PROFILES: frozenset[str] = frozenset(CLIENT_PROFILE_ALLOWLISTS)
LOOPBACK_ONLY_PROFILES: frozenset[str] = frozenset({PROFILE_ANTIGRAVITY_LOCAL})


def parse_static_client_profiles(raw: str) -> tuple[tuple[str, str], ...]:
    """Parse ``name=profile,name=profile`` mappings for static MCP clients."""
    text = str(raw or "").strip()
    if not text:
        return ()
    profiles: dict[str, str] = {}
    for entry in text.split(","):
        item = entry.strip()
        if not item:
            continue
        name, sep, profile = item.partition("=")
        name = name.strip()
        profile = profile.strip().lower()
        if not sep or not _CLIENT_NAME_RE.fullmatch(name):
            raise ValueError(
                "MCP_STATIC_CLIENT_PROFILES requires entries in name=profile format."
            )
        if name in profiles:
            raise ValueError(f"Duplicate client name in MCP_STATIC_CLIENT_PROFILES: {name}")
        if profile not in VALID_CLIENT_PROFILES:
            allowed = ", ".join(sorted(VALID_CLIENT_PROFILES))
            raise ValueError(
                f"Unknown client profile {profile!r} for {name!r}; expected one of: {allowed}"
            )
        profiles[name] = profile
    return tuple(profiles.items())


@functools.lru_cache(maxsize=128)
def profile_for_principal(
    client_id: str,
    static_client_profiles: tuple[tuple[str, str], ...],
) -> str:
    """Resolve the active authorization profile name for a principal."""
    if not static_client_profiles or not client_id:
        return PROFILE_FULL
    mapping = dict(static_client_profiles)
    if client_id == "static-mcp":
        return mapping.get("default", PROFILE_FULL)
    if client_id.startswith("static-mcp:"):
        name = client_id.partition(":")[2]
        return mapping.get(name, mapping.get("default", PROFILE_FULL))
    return PROFILE_FULL


def allowed_tools_for_principal(
    client_id: str,
    static_client_profiles: tuple[tuple[str, str], ...],
) -> frozenset[str] | None:
    """Return the server-side tool allowlist for a principal, or None for full access."""
    profile = profile_for_principal(client_id, static_client_profiles)
    return CLIENT_PROFILE_ALLOWLISTS[profile]


def is_loopback_only_principal(
    client_id: str,
    static_client_profiles: tuple[tuple[str, str], ...],
) -> bool:
    """Return True when the principal's profile requires direct loopback transport."""
    return profile_for_principal(client_id, static_client_profiles) in LOOPBACK_ONLY_PROFILES

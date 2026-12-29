"""MCP activity helpers for the DiscVault Next backend.

These helpers track how API/MCP clients authenticate and which MCP tools are
exposed. They are extracted from ``next_app.py`` so that the profile and audit
domains can reuse them without importing the oversized application module.
``next_app.py`` re-imports every name defined here to preserve its public
surface (tests and older modules continue to import the same names from
``next_app``).
"""

from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import os
import re
from typing import Any

from flask import Flask, Response, request
import requests as http_requests

try:  # pragma: no cover - exercised indirectly by both layouts
    from .next_mcp_oauth import resolve_assertion_actor
    from .next_mcp_oauth_http import mcp_oauth_proxy_decision
    from .next_audit import api_audit_metadata, audit_event, redact_sensitive_payload, request_ip_details
    from .next_auth import next_auth_current_api_token_user
    from .next_common import parse_int_arg, response, table_exists
    from .next_import import clean_text
except ImportError:  # pragma: no cover - supports gunicorn next_app:app
    from next_mcp_oauth import resolve_assertion_actor
    from next_mcp_oauth_http import mcp_oauth_proxy_decision
    from next_audit import api_audit_metadata, audit_event, redact_sensitive_payload, request_ip_details
    from next_auth import next_auth_current_api_token_user
    from next_common import parse_int_arg, response, table_exists
    from next_import import clean_text


# The statistics tools all read the same endpoint (/api/next/stats/personal),
# so they are named once and reused by the route that gates it. They were added
# to the MCP server in #654 but never to this catalogue, which is the list the
# server checks every call against -- so all five answered "Permission denied"
# for every role, owner included, with no permission that could grant them.
MCP_STATISTICS_TOOL_NAMES = (
    "get_collection_stats_detailed",
    "get_top_formats",
    "get_top_genres",
    "get_top_directors",
    "get_top_actors",
)

# Every tool the MCP server may offer. A name missing here is refused by
# execute_tool() in app/mcp-server/server.py no matter what the caller holds:
# tests/test_next_mcp_tool_catalog.py keeps the two lists identical.
MCP_TOOL_NAMES = (
    "search_collection",
    "get_collection_stats",
    "get_movie_details",
    "add_movie",
    "delete_movie",
    "lookup_barcode",
    "list_all_movies",
    "get_watchlist",
    "get_watch_history",
    "get_groups",
    *MCP_STATISTICS_TOOL_NAMES,
)

MCP_STATISTICS_TOOL_PERMISSIONS = tuple(
    f"mcp.tool.{tool}" for tool in MCP_STATISTICS_TOOL_NAMES
)

# Where the MCP server listens, seen from the API process.
#
# The default is the all-in-one image, where supervisord runs the API and the
# MCP server in one network namespace and loopback is right. A split deployment
# runs the MCP server in its own container, where 127.0.0.1 is the API's own
# loopback and always refuses -- so /mcp answered "MCP server is not reachable"
# there no matter how healthy the MCP server was, and no setting could move the
# address. app/deploy/next/docker-compose.yml sets this to next-mcp:6090.
#
# Note this is the *container* address, not the published one: changing
# DISCVAULT_NEXT_MCP_PORT republishes the host port and leaves 6090 inside.
MCP_PROXY_DEFAULT_URL = "http://127.0.0.1:6090"


def mcp_proxy_base_url() -> str:
    """Base URL the /mcp proxy forwards to, from DISCVAULT_MCP_URL.

    Read per request rather than at import so a deployment can change it
    without a rebuild. A value without a scheme is treated as http, because
    `next-mcp:6090` is the obvious thing to write and requests rejects it with
    an error that names neither the variable nor the omission.
    """
    configured = str(os.environ.get("DISCVAULT_MCP_URL") or "").strip().rstrip("/")
    if not configured:
        return MCP_PROXY_DEFAULT_URL
    if "://" not in configured:
        return f"http://{configured}"
    return configured


MCP_IOS_CLIENT_PATTERNS = ("ios", "discvault-ios", "discvault/ios")
MCP_ANDROID_CLIENT_PATTERNS = ("android", "discvault-android", "discvault/android")
MCP_WEB_CLIENT_PATTERNS = ("mozilla/", "chrome/", "safari/", "firefox/", "edg/", "applewebkit/")
MCP_LOG_SENSITIVE_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
    "api-key",
    "apikey",
    "api_key",
    "access-token",
    "access_token",
    "refreshtoken",
    "refresh-token",
    "refresh_token",
    "session",
    "sessionid",
    "session-id",
    "session_id",
    "private-key",
    "private_key",
    "secret",
    "token",
    "password",
}
MCP_LOG_SENSITIVE_REPLACEMENTS = (
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(authorization|cookie|api[_-]?key|access[_-]?token|refresh[_-]?token|session[_-]?id|private[_-]?key)\s*[:=]\s*[^,\s;}]+"
        ),
        r"\1=[REDACTED]",
    ),
)
MCP_FORWARD_HEADER_NAMES = (
    "X-DiscVault-Client-IP",
    "CF-Connecting-IP",
    "True-Client-IP",
    "Fastly-Client-IP",
    "Fly-Client-IP",
    "X-Azure-ClientIP",
    "X-Real-IP",
    "X-Client-IP",
    "X-Cluster-Client-IP",
    "X-Forwarded-For",
    "X-Original-Forwarded-For",
    "Forwarded",
)


def _next_app():
    """Return ``next_app`` lazily to keep MCP helpers importable in tests."""
    try:  # pragma: no cover - import shape depends on runtime layout
        from . import next_app
    except ImportError:  # pragma: no cover - supports gunicorn next_app:app
        import next_app
    return next_app


def mcp_request_api_token_value() -> str:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    for header in ("X-DiscVault-Api-Token", "X-API-Key"):
        value = str(request.headers.get(header) or "").strip()
        if value:
            return value
    return ""


def mcp_log_text(value: Any, *, maximum: int = 500) -> str:
    text = clean_text(value)
    if not text:
        return ""
    for pattern, replacement in MCP_LOG_SENSITIVE_REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text[:maximum]


def mcp_public_ip_text(value: Any) -> str:
    text = mcp_log_text(value, maximum=80)
    if not text:
        return ""
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return ""
    return str(parsed) if parsed.is_global else ""


def mcp_proxy_forward_headers() -> dict[str, str]:
    forwarded: dict[str, str] = {}
    for header in MCP_FORWARD_HEADER_NAMES:
        value = mcp_log_text(request.headers.get(header), maximum=500)
        if value:
            forwarded[header] = value
    public_ip = mcp_public_ip_text((request_ip_details() or {}).get("ip"))
    if public_ip:
        forwarded["X-DiscVault-Client-IP"] = public_ip
        forwarded.setdefault("X-Real-IP", public_ip)
        forwarded.setdefault("X-Forwarded-For", public_ip)
    return forwarded


def mcp_redact_metadata_value(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = str(key).strip().lower()
            if normalized_key in MCP_LOG_SENSITIVE_KEYS:
                redacted[str(key)] = "[REDACTED]" if item not in (None, "") else item
            else:
                redacted[str(key)] = mcp_redact_metadata_value(item)
        return redacted
    if isinstance(value, list):
        return [mcp_redact_metadata_value(item) for item in value]
    if isinstance(value, str):
        return mcp_log_text(value, maximum=2000)
    return value


def mcp_log_first(metadata: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, list):
            for item in value:
                text = mcp_log_text(item, maximum=160)
                if text:
                    return text
            continue
        text = mcp_log_text(value, maximum=160)
        if text:
            return text
    return ""


def mcp_log_level(row: dict[str, Any], metadata: dict[str, Any]) -> str:
    event_type = mcp_log_text(row.get("event_type"), maximum=120).lower()
    if "failed" in event_type or "error" in event_type:
        return "error"
    try:
        response_status = int(metadata.get("responseStatus") or metadata.get("status") or 0)
    except (TypeError, ValueError):
        response_status = 0
    if response_status >= 500:
        return "error"
    if response_status >= 400:
        return "warning"
    return "info"


def mcp_log_timestamp(row: dict[str, Any], metadata: dict[str, Any]) -> Any:
    value = (
        row.get("created_at")
        or metadata.get("timestamp")
        or metadata.get("created_at")
        or metadata.get("logged_at")
        or metadata.get("occurred_at")
        or metadata.get("time")
        or metadata.get("date")
    )
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if isinstance(value, (int, float)):
        return value
    return mcp_log_text(value, maximum=80)


def mcp_log_ip_address(row: dict[str, Any], metadata: dict[str, Any]) -> str:
    direct = mcp_public_ip_text(mcp_log_first(metadata, "requestIp", "request_ip", "remote_ip", "remoteIp", "ip_address", "host"))
    if direct:
        return direct
    candidates = metadata.get("requestIpCandidates")
    if isinstance(candidates, list):
        for item in candidates:
            if not isinstance(item, dict):
                continue
            ip = mcp_public_ip_text(item.get("ip"))
            if ip:
                return ip
    return mcp_public_ip_text(row.get("request_ip") or "")


def mcp_log_status_code(metadata: dict[str, Any]) -> int | None:
    try:
        status_code = int(metadata.get("responseStatus") or metadata.get("status") or 0)
    except (TypeError, ValueError):
        return None
    return status_code or None


def mcp_log_event(row: dict[str, Any], metadata: dict[str, Any]) -> str:
    explicit = mcp_log_first(metadata, "event", "eventName", "mcpEvent")
    if explicit:
        return explicit
    event_type = mcp_log_text(row.get("event_type"), maximum=120).lower()
    if "failed" in event_type or "error" in event_type:
        return "tool_call.failed"
    if event_type == "mcp.catalog_read":
        return "catalog.read"
    if event_type.startswith("mcp.request"):
        status_code = mcp_log_status_code(metadata)
        return "tool_call.failed" if status_code and status_code >= 400 else "tool_call.completed"
    if event_type:
        return event_type.replace("mcp.", "mcp.")
    return "tool_call.completed"


def mcp_safe_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    if not metadata:
        return safe
    request_id = mcp_log_first(metadata, "request_id", "requestId", "correlationId", "traceId")
    if request_id:
        safe["request_id"] = request_id
    if metadata.get("mcpSessionId") or metadata.get("session_id") or metadata.get("sessionId"):
        safe["session_id"] = "[REDACTED]"
    duration_ms = metadata.get("duration_ms") or metadata.get("durationMs") or metadata.get("elapsed_ms")
    if duration_ms is not None:
        safe["duration_ms"] = duration_ms
    status_code = mcp_log_status_code(metadata)
    if status_code is not None:
        safe["status_code"] = status_code
    transport = mcp_log_first(metadata, "transport", "protocol")
    safe["transport"] = transport or "http"
    if "request" in metadata:
        safe["input"] = mcp_redact_metadata_value(redact_sensitive_payload(metadata.get("request")))
    result = metadata.get("result") or metadata.get("response")
    if result is not None:
        safe["result"] = mcp_redact_metadata_value(redact_sensitive_payload(result))
    error = metadata.get("proxyError") or metadata.get("error")
    if error:
        safe["error"] = mcp_log_text(error, maximum=500)
    server = metadata.get("server") or metadata.get("serverInfo")
    if server is not None:
        safe["server"] = mcp_redact_metadata_value(redact_sensitive_payload(server))
    command = mcp_log_first(metadata, "command")
    if command:
        safe["command"] = command
    methods = metadata.get("mcpMethods")
    if isinstance(methods, list) and methods:
        safe["methods"] = [mcp_log_text(item, maximum=160) for item in methods if mcp_log_text(item, maximum=160)]
    tools = metadata.get("mcpTools")
    if isinstance(tools, list) and tools:
        safe["tools"] = [mcp_log_text(item, maximum=160) for item in tools if mcp_log_text(item, maximum=160)]
    endpoint = mcp_log_first(metadata, "endpoint", "mcpPath", "path")
    if endpoint:
        safe["endpoint"] = endpoint
    query = metadata.get("query")
    if isinstance(query, dict) and query:
        safe["query"] = mcp_redact_metadata_value(redact_sensitive_payload(query))
    api_token_name = mcp_log_first(metadata, "apiTokenName")
    if api_token_name:
        safe["api_token_name"] = api_token_name
    api_token_scopes = metadata.get("apiTokenScopes")
    if isinstance(api_token_scopes, list) and api_token_scopes:
        safe["api_token_scopes"] = [mcp_log_text(item, maximum=80) for item in api_token_scopes if mcp_log_text(item, maximum=80)]
    api_token_permissions = metadata.get("apiTokenPermissions")
    if isinstance(api_token_permissions, list) and api_token_permissions:
        safe["api_token_permissions"] = [
            mcp_log_text(item, maximum=120) for item in api_token_permissions if mcp_log_text(item, maximum=120)
        ]
    return mcp_redact_metadata_value(redact_sensitive_payload(safe))


def mcp_activity_log_entry(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    tool_name = mcp_log_first(metadata, "tool_name", "toolName", "mcpTools", "tool", "command")
    method = mcp_log_first(metadata, "method", "mcpMethods")
    path = mcp_log_first(metadata, "mcpPath", "path", "endpoint")
    user_agent = mcp_log_text(row.get("user_agent") or metadata.get("agent"), maximum=240)
    client = mcp_activity_log_client(metadata, user_agent)
    agent = mcp_log_first(metadata, "mcpClient", "client", "apiTokenName", "agent") or user_agent or "Custom MCP Client"
    ip_address = mcp_log_ip_address(row, metadata)
    safe_metadata = mcp_safe_metadata(metadata)
    if ip_address and "ip_address" not in safe_metadata:
        safe_metadata["ip_address"] = ip_address
    return {
        "id": str(row.get("id") or ""),
        "timestamp": mcp_log_timestamp(row, metadata),
        "level": mcp_log_level(row, metadata),
        "event": mcp_log_event(row, metadata),
        "message": mcp_log_text(row.get("summary") or metadata.get("message") or "MCP activity", maximum=500),
        "source": mcp_log_text(metadata.get("source") or row.get("category") or "mcp", maximum=80) or "mcp",
        "client": client,
        "agent": agent,
        "user_agent": user_agent,
        "ip_address": ip_address,
        "tool_name": tool_name,
        "method": method,
        "path": path,
        "metadata": safe_metadata,
    }


def mcp_activity_log_client(metadata: dict[str, Any], user_agent: str) -> str:
    explicit = mcp_log_first(metadata, "client", "mcpClient")
    if explicit:
        return explicit
    user_agent_lower = user_agent.lower()
    if user_agent_lower:
        if any(pattern in user_agent_lower for pattern in MCP_IOS_CLIENT_PATTERNS):
            return "DiscVault iOS"
        if any(pattern in user_agent_lower for pattern in MCP_ANDROID_CLIENT_PATTERNS):
            return "DiscVault Android"
        if any(pattern in user_agent_lower for pattern in MCP_WEB_CLIENT_PATTERNS):
            return "Web client"
    return mcp_log_first(metadata, "apiTokenName", "agent") or "Custom MCP Client"


def mcp_activity_log_is_ios(entry: dict[str, Any]) -> bool:
    haystack = " ".join(
        str(entry.get(key) or "").lower()
        for key in ("source", "client", "user_agent")
    )
    return any(pattern in haystack for pattern in MCP_IOS_CLIENT_PATTERNS)


def register_next_mcp_routes(flask_app: Flask, *, connect) -> None:  # pragma: no cover - Flask integration
    """Register the MCP proxy routes on *flask_app*.

    ``connect`` must be a callable that returns a database connection context
    manager (i.e. the ``connect`` closure defined in ``next_app.py``).
    """

    @flask_app.get("/api/next/mcp/logs")
    def next_mcp_logs():
        limit = parse_int_arg("limit", 50, minimum=1, maximum=100)
        query_limit = min(limit * 3, 300)
        with connect() as conn:
            actor = _next_app().require_any_next_permission(conn, ("mcp.logs.view", "admin.view_audit"))
            # Owner and admin read the whole log, everyone else their own entries.
            own_sql, own_params = "", ()
            if actor.get("role") not in {"owner", "admin"}:
                own_sql, own_params = "AND actor_user_id = %s", (actor.get("id"),)
            if not table_exists(conn, "audit_events"):
                return response({"logs": []})
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        id,
                        event_type,
                        category,
                        summary,
                        metadata,
                        request_ip,
                        user_agent,
                        created_at
                    FROM audit_events
                    WHERE (category = 'mcp'
                       OR event_type LIKE 'mcp.%%'
                       OR event_type LIKE 'api.mcp_%%')
                      {own_sql}
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (*own_params, query_limit),
                )
                rows = cur.fetchall()
        logs: list[dict[str, Any]] = []
        for row in rows:
            entry = mcp_activity_log_entry(row)
            if mcp_activity_log_is_ios(entry):
                continue
            logs.append(entry)
            if len(logs) >= limit:
                break
        return response({"logs": logs})

    def mcp_proxy_request(path: str = "/mcp"):
        base_url = mcp_proxy_base_url()
        target = f"{base_url}{path}"
        body_bytes = request.get_data()
        body_json = request.get_json(silent=True) if body_bytes else None
        bearer_actor: dict[str, Any] | None = None
        api_token = mcp_request_api_token_value()
        # Who may speak MCP: a dvapi_ API token (unchanged) or an AI app that
        # holds an OAuth access token. Anything else -- a session JWT in
        # particular -- is refused here, before the bridge is reached.
        assertion = ""
        if path != "/health":
            with connect() as conn:
                decision = mcp_oauth_proxy_decision(conn, api_token, table_exists)
            if decision["action"] == "deny":
                return decision["response"]
            assertion = decision.get("assertion") or ""
        if assertion:
            with connect() as conn:
                bearer_actor = resolve_assertion_actor(conn, assertion)
        elif api_token:
            with connect() as conn:
                bearer_actor = next_auth_current_api_token_user(conn, api_token)
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower()
            in {
                "accept",
                "authorization",
                "content-type",
                "mcp-session-id",
            }
        }
        if assertion:
            for key in [k for k in headers if k.lower() == "authorization"]:
                del headers[key]
            headers["Authorization"] = f"Bearer {assertion}"
        headers.update(mcp_proxy_forward_headers())
        try:
            proxied = http_requests.request(
                request.method,
                target,
                data=body_bytes,
                headers=headers,
                timeout=60,
            )
        except http_requests.RequestException as exc:
            if bearer_actor:
                with connect() as conn:
                    audit_event(
                        conn,
                        event_type="mcp.request_failed",
                        category="mcp",
                        actor=bearer_actor,
                        target_type="api_access_token",
                        target_id=(bearer_actor.get("apiToken") or {}).get("id"),
                        summary=f"MCP proxy failed: {exc}",
                        metadata=api_audit_metadata(
                            bearer_actor,
                            command=f"mcp.{request.method.lower()}",
                            request_payload=body_json if isinstance(body_json, (dict, list)) else None,
                            extra={
                                "category": "mcp",
                                "mcpPath": path,
                                "proxyTarget": base_url,
                                "proxyError": str(exc),
                            },
                        ),
                    )
            return response(
                {
                    "status": "error",
                    "error": "MCP server is not reachable",
                    "detail": str(exc),
                    # Naming where it looked turns "not reachable" into a
                    # fixable statement: the address is DISCVAULT_MCP_URL.
                    "target": base_url,
                },
                503,
            )
        if bearer_actor:
            messages = body_json if isinstance(body_json, list) else ([body_json] if isinstance(body_json, dict) else [])
            methods: list[str] = []
            tools: list[str] = []
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                method = clean_text(msg.get("method"))
                if method:
                    methods.append(method)
                params = msg.get("params")
                if isinstance(params, dict):
                    tool_name = clean_text(params.get("name"))
                    if tool_name:
                        tools.append(tool_name)
            command = tools[0] if tools else (methods[0] if methods else f"mcp.{request.method.lower()}")
            metadata = api_audit_metadata(
                bearer_actor,
                command=command,
                request_payload=body_json if isinstance(body_json, (dict, list)) else None,
                extra={
                    "category": "mcp",
                    "mcpPath": path,
                    "mcpMethods": methods,
                    "mcpTools": tools,
                    "mcpSessionId": request.headers.get("Mcp-Session-Id") or proxied.headers.get("Mcp-Session-Id"),
                    "responseStatus": proxied.status_code,
                    "responseContentType": proxied.headers.get("Content-Type"),
                },
            )
            with connect() as conn:
                audit_event(
                    conn,
                    event_type="mcp.request",
                    category="mcp",
                    actor=bearer_actor,
                    target_type="mcp_oauth_grant" if assertion else "api_access_token",
                    target_id=(bearer_actor.get("apiToken") or {}).get("id"),
                    summary=f"MCP {command} -> {proxied.status_code}",
                    metadata=metadata,
                )
        response_headers = {}
        # Only echo known-safe MCP protocol content types to prevent reflective XSS.
        _SAFE_MCP_CONTENT_TYPES = ("application/json", "text/event-stream")
        content_type = proxied.headers.get("Content-Type", "")
        if any(safe in content_type for safe in _SAFE_MCP_CONTENT_TYPES):
            response_headers["Content-Type"] = content_type
        else:
            response_headers["Content-Type"] = "application/json"
        mcp_session_id = proxied.headers.get("Mcp-Session-Id")
        if mcp_session_id:
            response_headers["Mcp-Session-Id"] = mcp_session_id
        return Response(proxied.content, status=proxied.status_code, headers=response_headers)

    @flask_app.route("/mcp", methods=["GET", "POST", "DELETE"])
    def mcp_proxy():
        return mcp_proxy_request("/mcp")

    @flask_app.route("/mcp/", methods=["GET", "POST", "DELETE"])
    def mcp_proxy_trailing_slash():
        return mcp_proxy_request("/mcp")

    @flask_app.route("/mcp/<path:subpath>", methods=["GET", "POST", "DELETE"])
    def mcp_proxy_subpath(subpath: str):
        cleaned = clean_text(subpath).strip("/")
        return mcp_proxy_request(f"/mcp/{cleaned}" if cleaned else "/mcp")

    @flask_app.get("/mcp-health")
    def mcp_health_proxy():
        return mcp_proxy_request("/health")

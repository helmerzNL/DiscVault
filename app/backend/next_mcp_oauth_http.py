"""HTTP side of the MCP OAuth server: well-known documents, /oauth/*, the
management API behind the profile's "AI apps" tab, and the ``/mcp`` bearer
check used by the proxy in ``next_mcp_activity``.

The rules and the store live in ``next_mcp_oauth``. Spec: App-Guidance
``projects/discvault/specs/mcp-oauth-ai-apps.md``.
"""

from __future__ import annotations

import html
import json
import os
import threading
import time
from collections import deque
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlsplit

from flask import Flask, Response, request
from itsdangerous import BadSignature, URLSafeTimedSerializer

try:  # pragma: no cover - both layouts are used
    from . import next_mcp_oauth as oauth
    from .next_auth import next_auth_current_session_user, next_auth_effective_enabled
    from .next_audit import request_is_behind_trusted_proxy, trusted_client_ip
    from .next_common import response
except ImportError:  # pragma: no cover
    import next_mcp_oauth as oauth
    from next_auth import next_auth_current_session_user, next_auth_effective_enabled
    from next_audit import request_is_behind_trusted_proxy, trusted_client_ip
    from next_common import response


SETTING_ENABLED = "mcp_oauth.enabled"
SETTING_URL = "mcp_oauth.public_base_url"
ENV_URL = "DISCVAULT_PUBLIC_URL"
MCP_PATH = "/mcp"
SCOPE = "mcp"
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type, Mcp-Protocol-Version, Mcp-Session-Id",
    "Access-Control-Expose-Headers": "WWW-Authenticate, Mcp-Session-Id",
    "Access-Control-Max-Age": "600",
}
REGISTRATION_LIMIT = 30  # registrations per address per 10 minutes
# Behind a proxy that is not configured as trusted every caller has its address.
SHARED_REGISTRATION_LIMIT = 300
_registration_log: dict[str, deque] = {}
_registration_lock = threading.Lock()


# ---------------------------------------------------------------------------
# settings, address and availability


def _setting(conn, key: str, default: Any = None) -> Any:
    try:
        from .next_settings_store import _setting_value
    except ImportError:  # pragma: no cover
        from next_settings_store import _setting_value
    return _setting_value(conn, key, default)


def _write_setting(conn, key: str, value: Any, actor_id: Any) -> None:
    try:
        from .next_settings_store import _delete_setting, _set_setting
    except ImportError:  # pragma: no cover
        from next_settings_store import _delete_setting, _set_setting
    if value is None:
        _delete_setting(conn, key)
    else:
        _set_setting(conn, key, value, actor_id=actor_id)


def detected_base_url() -> str:
    """What the request says the public address is (proxy headers first)."""

    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
    host = (request.headers.get("X-Forwarded-Host") or "").split(",", 1)[0].strip()
    if proto not in {"http", "https"}:
        proto = request.scheme
    candidate = f"{proto}://{host or request.host}"
    try:
        return oauth.normalize_public_base_url(candidate)
    except ValueError:
        return f"{request.scheme}://localhost"


def effective_base_url(conn) -> tuple[str, str]:
    """(address, source) with precedence setting -> environment -> detected."""

    stored = str(_setting(conn, SETTING_URL, "") or "").strip()
    if stored:
        try:
            return oauth.normalize_public_base_url(stored), "setting"
        except ValueError:
            pass
    env = os.environ.get(ENV_URL, "").strip()
    if env:
        try:
            return oauth.normalize_public_base_url(env), "environment"
        except ValueError:
            pass
    return detected_base_url(), "detected"


def availability(conn, table_exists) -> str:
    """``on``, ``off`` (switched off by the owner) or ``no_login``.

    With no login there is nobody to consent and an open endpoint would be
    exactly what the framework warns about, so the server is inert then.
    """

    if not next_auth_effective_enabled(conn, table_exists):
        return "no_login"
    if _setting(conn, SETTING_ENABLED, True) is False:
        return "off"
    return "on"


def _reason_text(state: str) -> str:
    return {
        "no_login": "AI apps need login to be switched on: with no login there is nobody to give permission.",
        "off": "AI apps are switched off by the owner of this server.",
    }.get(state, "")


def _json(payload: dict[str, Any], status: int = 200, *, cors: bool = True, headers: dict[str, str] | None = None):
    resp = Response(json.dumps(payload), status=status, mimetype="application/json")
    resp.headers["Cache-Control"] = "no-store"
    if cors:
        resp.headers.update(CORS_HEADERS)
    for key, value in (headers or {}).items():
        resp.headers[key] = value
    return resp


def _oauth_error(exc: oauth.OAuthError):
    return _json({"error": exc.error, "error_description": exc.description}, exc.status)


def _unavailable(state: str):
    return _json({"error": "not_found", "error_description": _reason_text(state)}, 404)


def mcp_url(base: str) -> str:
    return base + MCP_PATH


def resource_metadata_url(base: str) -> str:
    return base + "/.well-known/oauth-protected-resource"


def www_authenticate(base: str, *, invalid_token: bool = False) -> str:
    parts = [f'resource_metadata="{resource_metadata_url(base)}"']
    if invalid_token:
        parts.insert(0, 'error="invalid_token"')
    return "Bearer " + ", ".join(parts)


# ---------------------------------------------------------------------------
# /mcp bearer check (called by the proxy)


def audit_oauth_failure(conn, summary: str, **metadata: Any) -> None:
    """Record a refused OAuth step where the owner already looks for MCP trouble
    (Profile > API & MCP > Activity). Without this a connector that "signed in
    but was refused" leaves nothing to read: the refusal happened in a request
    no screen shows. Never records a code, token or verifier."""

    try:
        from .next_audit import audit_event
    except ImportError:  # pragma: no cover
        from next_audit import audit_event
    try:
        audit_event(
            conn,
            event_type="mcp.oauth_failed",
            category="mcp",
            summary=summary[:300],
            metadata={"category": "mcp", "oauth": True, **{k: v for k, v in metadata.items() if v}},
        )
    except Exception:  # diagnostics must never break the flow
        pass


def classify_mcp_bearer(token: str) -> str:
    if token.startswith("dvapi_"):
        return "api_token"
    if token.startswith(oauth.ACCESS_PREFIX):
        return "oauth"
    return "other" if token else "none"


def mcp_oauth_proxy_decision(conn, bearer: str, table_exists) -> dict[str, Any]:
    """What the ``/mcp`` proxy does with this bearer.

    ``{"action": "pass"}``            -- a dvapi_ API token, or no token on an
                                         instance where OAuth is off: unchanged.
    ``{"action": "assertion", ...}``  -- a live OAuth access token: forward a
                                         bridge assertion instead of the token.
    ``{"action": "deny", ...}``       -- 401, with the discovery challenge when
                                         OAuth is on.
    """

    state = availability(conn, table_exists)
    base, _source = effective_base_url(conn)
    kind = classify_mcp_bearer(bearer)
    if kind == "api_token":
        return {"action": "pass"}
    challenge = state == "on"
    if kind == "none":
        if challenge:
            return {"action": "deny", "response": mcp_challenge_response(base, invalid_token=False)}
        return {"action": "pass"}
    if kind == "oauth" and challenge:
        grant = oauth.authenticate_access_token(conn, bearer, expected_resource=mcp_url(base))
        if grant is not None:
            return {"action": "assertion", "assertion": oauth.mint_assertion(grant["id"], grant["user_id"])}
    # An unknown, expired or revoked OAuth token, OAuth switched off, or a bearer
    # of a kind /mcp never accepted (a session JWT).
    audit_oauth_failure(
        conn, f"/mcp refused a {kind} bearer", reason="oauth_off" if not challenge else "token_not_valid", bearerKind=kind
    )
    if challenge:
        return {"action": "deny", "response": mcp_challenge_response(base, invalid_token=True)}
    return {
        "action": "deny",
        "response": _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}}, 401),
    }


def mcp_challenge_response(base: str, *, invalid_token: bool):
    body = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32001, "message": "Unauthorized: a DiscVault API token or an AI-app connection is required"},
    }
    return _json(body, 401, headers={"WWW-Authenticate": www_authenticate(base, invalid_token=invalid_token)})


# ---------------------------------------------------------------------------
# consent page


def _consent_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(oauth._signing_secret().decode("utf-8"), salt="discvault-mcp-consent")


def _callback_source(redirect_uri: str) -> str:
    parts = urlsplit(redirect_uri)
    if parts.scheme in {"http", "https"}:
        return f"{parts.scheme}://{parts.netloc}"
    return f"{parts.scheme}:"


def _page(title: str, body: str, *, form_action: str = "'self'", status: int = 200) -> Response:
    doc = (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title>"
        "<style>"
        ":root{color-scheme:light dark;--bg:#f6f7f9;--fg:#15171a;--card:#fff;--line:#d9dde3;--accent:#2a5bd7;--muted:#5b6470}"
        "@media(prefers-color-scheme:dark){:root{--bg:#101215;--fg:#eef0f3;--card:#181b20;--line:#2c3138;--accent:#7aa2ff;--muted:#9aa4b0}}"
        "body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:16px;box-sizing:border-box}"
        "main{background:var(--card);border:1px solid var(--line);border-radius:14px;max-width:460px;width:100%;padding:24px}"
        "h1{font-size:1.25rem;margin:0 0 12px}ul{padding-left:1.2rem}li{margin:4px 0}.muted{color:var(--muted);font-size:.9rem}"
        ".row{display:flex;gap:12px;margin-top:20px}button{flex:1;font:inherit;padding:12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}"
        "button.primary{background:var(--accent);border-color:var(--accent);color:#fff}"
        "</style></head><body><main>" + body + "</main></body></html>"
    )
    resp = Response(doc, status=status, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    # Not "no-referrer": Chromium then sends `Origin: null` on the same-origin
    # consent POST, and the Origin check (rightly) refuses it. same-origin keeps
    # the real Origin here and still sends no Referer to the callback.
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; "
        f"form-action {form_action}; frame-ancestors 'none'"
    )
    return resp


def _error_page(t: Callable[..., str], message: str) -> Response:
    return _page(
        t("mcpOauth.consent.errorTitle", "This connection cannot be completed"),
        f"<h1>{html.escape(t('mcpOauth.consent.errorTitle', 'This connection cannot be completed'))}</h1>"
        f"<p>{html.escape(message)}</p>",
        status=400,
    )


def _redirect(target: str) -> Response:
    resp = Response("", status=302)
    resp.headers["Location"] = target
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _with_params(uri: str, params: dict[str, str]) -> str:
    sep = "&" if "?" in uri else "?"
    return uri + sep + urlencode({k: v for k, v in params.items() if v is not None})


def _same_origin_post(base: str) -> bool:
    """The consent POST must come from this app. Absent Origin is accepted only
    together with a same-origin Referer or Sec-Fetch-Site; the session cookie is
    additionally SameSite=Lax."""

    origin = request.headers.get("Origin")
    expected = urlsplit(base)
    if origin:
        o = urlsplit(origin)
        if (o.scheme, o.netloc) == (expected.scheme, expected.netloc):
            return True
        # An installation reached through its own LAN address while a public
        # address is configured: accept the address this request was made to.
        return (o.scheme, o.netloc) == (request.scheme, request.host)
    return request.headers.get("Sec-Fetch-Site", "") in {"same-origin"}


# ---------------------------------------------------------------------------
# routes


def register_mcp_oauth_routes(
    flask_app: Flask,
    *,
    connect,
    table_exists,
    translate: Callable[..., str],
    pick_locale: Callable[[], str],
    require_user: Callable[[Any], dict[str, Any]],
    require_owner: Callable[[Any], dict[str, Any]],
) -> None:  # pragma: no cover - Flask integration, exercised by the e2e script

    def t_for_request() -> Callable[..., str]:
        locale = pick_locale()
        return lambda key, default=None, **params: translate(locale, key, default, **params)

    def gate(conn):
        state = availability(conn, table_exists)
        base, _source = effective_base_url(conn)
        return state, base

    def preflight():
        resp = Response("", status=204)
        resp.headers.update(CORS_HEADERS)
        return resp

    # -- discovery ---------------------------------------------------------

    @flask_app.route("/.well-known/oauth-protected-resource", methods=["GET", "OPTIONS"])
    @flask_app.route("/.well-known/oauth-protected-resource/mcp", methods=["GET", "OPTIONS"])
    def mcp_oauth_protected_resource():
        if request.method == "OPTIONS":
            return preflight()
        with connect() as conn:
            state, base = gate(conn)
        if state != "on":
            return _unavailable(state)
        return _json(
            {
                "resource": mcp_url(base),
                "authorization_servers": [base],
                "scopes_supported": [SCOPE],
                "bearer_methods_supported": ["header"],
                "resource_name": "DiscVault",
            }
        )

    @flask_app.route("/.well-known/oauth-authorization-server", methods=["GET", "OPTIONS"])
    @flask_app.route("/.well-known/oauth-authorization-server/mcp", methods=["GET", "OPTIONS"])
    def mcp_oauth_server_metadata():
        if request.method == "OPTIONS":
            return preflight()
        with connect() as conn:
            state, base = gate(conn)
        if state != "on":
            return _unavailable(state)
        return _json(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "revocation_endpoint": f"{base}/oauth/revoke",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [SCOPE],
                "authorization_response_iss_parameter_supported": True,
            }
        )

    # -- registration -------------------------------------------------------

    @flask_app.route("/oauth/register", methods=["POST", "OPTIONS"])
    def mcp_oauth_register():
        if request.method == "OPTIONS":
            return preflight()
        with connect() as conn:
            state, _base = gate(conn)
            if state != "on":
                return _unavailable(state)
            ip = trusted_client_ip() or "?"
            forwarded = bool(request.headers.get("X-Forwarded-For")) and not request_is_behind_trusted_proxy()
            limit = SHARED_REGISTRATION_LIMIT if forwarded else REGISTRATION_LIMIT
            now = time.monotonic()
            with _registration_lock:
                log = _registration_log.setdefault(ip, deque())
                while log and now - log[0] > 600:
                    log.popleft()
                if len(log) >= limit:
                    return _json({"error": "temporarily_unavailable", "error_description": "Too many registrations"}, 429)
                log.append(now)
            if request.content_length and request.content_length > 20_000:
                return _json({"error": "invalid_client_metadata", "error_description": "Body too large"}, 413)
            try:
                meta = oauth.register_client(conn, request.get_json(silent=True))
            except oauth.OAuthError as exc:
                return _oauth_error(exc)
        return _json(meta, 201)

    # -- authorize -----------------------------------------------------------

    def _read_authorize_params() -> dict[str, str]:
        source = request.args
        return {k: str(source.get(k) or "") for k in (
            "response_type", "client_id", "redirect_uri", "state", "code_challenge",
            "code_challenge_method", "resource", "scope",
        )}

    @flask_app.get("/oauth/authorize")
    def mcp_oauth_authorize():
        t = t_for_request()
        p = _read_authorize_params()
        with connect() as conn:
            state, base = gate(conn)
            if state != "on":
                return _error_page(t, t("mcpOauth.consent.unavailable", "AI apps are not available on this server."))
            # client_id and redirect_uri first, and never redirect on failure:
            # that would make this endpoint an open redirect.
            client = oauth.get_client(conn, p["client_id"])
            if client is None or not p["redirect_uri"] or not oauth.redirect_uri_matches(
                list(client["redirect_uris"] or []), p["redirect_uri"]
            ):
                audit_oauth_failure(
                    conn, "authorize refused: unknown client or redirect_uri not registered",
                    clientId=p["client_id"], redirectUri=p["redirect_uri"][:200],
                )
                return _error_page(t, t("mcpOauth.consent.badClient", "The app that sent you here is not registered, or its return address is not allowed."))

            def fail(error: str, description: str):
                audit_oauth_failure(
                    conn, f"authorize refused: {error}", error=error, description=description,
                    clientName=client["client_name"], resource=p["resource"][:200], scope=p["scope"][:100],
                )
                params = {"error": error, "error_description": description, "iss": base}
                if p["state"]:
                    params["state"] = p["state"]
                return _redirect(_with_params(p["redirect_uri"], params))

            if p["response_type"] != "code":
                return fail("unsupported_response_type", "Only response_type=code is supported")
            if p["code_challenge_method"] != "S256" or not oauth.valid_code_challenge(p["code_challenge"]):
                return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
            wanted = mcp_url(base)
            resource = p["resource"].rstrip("/") if p["resource"] else wanted
            if resource not in {wanted, base}:
                return fail("invalid_target", "resource must be the DiscVault MCP address")
            if p["scope"] and set(p["scope"].split()) - {SCOPE}:
                return fail("invalid_scope", "Only the 'mcp' scope exists")

            user = next_auth_current_session_user(conn)
            if user is None:
                query = request.query_string.decode("utf-8", "replace")
                nxt = "/oauth/authorize" + ("?" + query if query else "")
                return _redirect("/?next=" + quote(nxt, safe=""))

            blob = _consent_serializer().dumps(
                {
                    "c": client["client_id"], "r": p["redirect_uri"], "ch": p["code_challenge"],
                    "res": wanted, "s": p["state"], "u": str(user["id"]),
                }
            )
            name = html.escape(client["client_name"])
            bullets = "".join(
                f"<li>{html.escape(t(key, default))}</li>"
                for key, default in (
                    ("mcpOauth.consent.canSearch", "Search and read your collection, watchlist and statistics"),
                    ("mcpOauth.consent.canAdd", "Add a title to your collection when you ask for it"),
                )
            )
            body = (
                f"<h1>{html.escape(t('mcpOauth.consent.title', 'Connect {app} to DiscVault?', app=client['client_name']))}</h1>"
                f"<p class=\"muted\">{html.escape(t('mcpOauth.consent.asUser', 'Signed in as {user}', user=user.get('display_name') or user.get('username') or ''))}</p>"
                f"<p><strong>{name}</strong> {html.escape(t('mcpOauth.consent.mayDo', 'will be able to, on your behalf:'))}</p><ul>{bullets}</ul>"
                f"<p>{html.escape(t('mcpOauth.consent.cannot', 'It cannot delete anything, and it never gets more than you can do yourself.'))}</p>"
                f"<p class=\"muted\">{html.escape(t('mcpOauth.consent.revoke', 'You can disconnect it at any time under Profile, AI apps.'))}</p>"
                "<form method=\"post\" action=\"/oauth/authorize\">"
                f"<input type=\"hidden\" name=\"request\" value=\"{html.escape(blob, quote=True)}\">"
                "<div class=\"row\">"
                f"<button type=\"submit\" name=\"decision\" value=\"deny\">{html.escape(t('mcpOauth.consent.deny', 'Cancel'))}</button>"
                f"<button class=\"primary\" type=\"submit\" name=\"decision\" value=\"allow\">{html.escape(t('mcpOauth.consent.allow', 'Allow'))}</button>"
                "</div></form>"
            )
            # The registered callback is on another origin than this page. Some
            # browsers apply form-action to the redirect chain, so the validated
            # callback -- and only that -- joins the policy for this page.
            return _page(
                t("mcpOauth.consent.title", "Connect {app} to DiscVault?", app=client["client_name"]),
                body,
                form_action=f"'self' {_callback_source(p['redirect_uri'])}",
            )

    @flask_app.post("/oauth/authorize")
    def mcp_oauth_authorize_decision():
        t = t_for_request()
        with connect() as conn:
            state, base = gate(conn)
            if state != "on":
                return _error_page(t, t("mcpOauth.consent.unavailable", "AI apps are not available on this server."))
            if not _same_origin_post(base):
                audit_oauth_failure(
                    conn, "consent POST refused: origin check",
                    origin=request.headers.get("Origin", "")[:200], expected=base,
                )
                return _error_page(t, t("mcpOauth.consent.forged", "This request did not come from DiscVault."))
            try:
                data = _consent_serializer().loads(request.form.get("request", ""), max_age=oauth.CONSENT_TTL_SECONDS)
            except BadSignature:
                audit_oauth_failure(conn, "consent POST refused: request expired or invalid")
                return _error_page(t, t("mcpOauth.consent.expired", "This permission request expired. Start the connection again from the app."))
            user = next_auth_current_session_user(conn)
            if user is None or str(user["id"]) != data.get("u"):
                audit_oauth_failure(conn, "consent POST refused: not the user who was shown the page")
                return _error_page(t, t("mcpOauth.consent.otherUser", "You are signed in as someone else than when this page was shown. Start again."))
            client = oauth.get_client(conn, data.get("c"))
            if client is None or not oauth.redirect_uri_matches(list(client["redirect_uris"] or []), data.get("r", "")):
                return _error_page(t, t("mcpOauth.consent.badClient", "The app that sent you here is not registered, or its return address is not allowed."))
            params = {"iss": base}
            if data.get("s"):
                params["state"] = data["s"]
            if request.form.get("decision") != "allow":
                params.update(error="access_denied", error_description="The user denied the request")
                return _redirect(_with_params(data["r"], params))
            if data["res"].rstrip("/") != mcp_url(base):
                return _error_page(t, t("mcpOauth.consent.expired", "This permission request expired. Start the connection again from the app."))
            try:
                params["code"] = oauth.issue_code(
                    conn, client_id=client["client_id"], user_id=user["id"], redirect_uri=data["r"],
                    code_challenge=data["ch"], resource=data["res"],
                )
            except oauth.OAuthError:
                return _error_page(t, t("mcpOauth.consent.badClient", "The app that sent you here is not registered, or its return address is not allowed."))
            return _redirect(_with_params(data["r"], params))

    # -- token / revoke ------------------------------------------------------

    def _form_or_json() -> dict[str, Any]:
        if request.is_json:
            body = request.get_json(silent=True)
            return body if isinstance(body, dict) else {}
        return {k: v for k, v in request.form.items()}

    @flask_app.route("/oauth/token", methods=["POST", "OPTIONS"])
    def mcp_oauth_token():
        if request.method == "OPTIONS":
            return preflight()
        data = _form_or_json()
        with connect() as conn:
            state, base = gate(conn)
            if state != "on":
                return _unavailable(state)
            expected = mcp_url(base)
            client_id = str(data.get("client_id") or "")
            try:
                if oauth.get_client(conn, client_id) is None:
                    raise oauth.OAuthError("invalid_client", "Unknown client_id", 401)
                grant_type = data.get("grant_type")
                if grant_type == "authorization_code":
                    tokens = oauth.exchange_code(
                        conn, client_id=client_id, code=str(data.get("code") or ""),
                        redirect_uri=str(data.get("redirect_uri") or ""),
                        code_verifier=str(data.get("code_verifier") or ""),
                        resource=str(data.get("resource") or "") or None, expected_resource=expected,
                    )
                elif grant_type == "refresh_token":
                    tokens = oauth.refresh_tokens(
                        conn, client_id=client_id, refresh_token=str(data.get("refresh_token") or ""),
                        expected_resource=expected,
                    )
                else:
                    raise oauth.OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")
            except oauth.OAuthError as exc:
                conn.commit()
                audit_oauth_failure(
                    conn, f"token request refused: {exc.error}", error=exc.error, description=exc.description,
                    grantType=str(data.get("grant_type") or "")[:40], clientId=client_id[:60],
                    resource=str(data.get("resource") or "")[:200], expected=expected,
                )
                conn.commit()
                return _oauth_error(exc)
        return _json(tokens)

    @flask_app.route("/oauth/revoke", methods=["POST", "OPTIONS"])
    def mcp_oauth_revoke():
        if request.method == "OPTIONS":
            return preflight()
        data = _form_or_json()
        with connect() as conn:
            state, _base = gate(conn)
            if state != "on":
                return _unavailable(state)
            oauth.revoke_token(conn, data.get("token"))
        return _json({})

    # -- management API (profile -> AI apps) -----------------------------------

    def tools_payload() -> list[dict[str, str]]:
        return [
            {"name": name, "kind": kind}
            for name, kind in oauth.MCP_TOOL_KINDS.items()
            if kind != "destructive"
        ]

    def iso(value: Any) -> str | None:
        return value.isoformat() if value is not None else None

    @flask_app.get("/api/next/mcp/oauth/status")
    def mcp_oauth_status():
        with connect() as conn:
            user = require_user(conn)
            state = availability(conn, table_exists)
            base, source = effective_base_url(conn)
            try:
                owner = require_owner(conn) is not None
            except Exception:
                owner = False
            apps = oauth.list_user_grants(conn, user["id"]) if user.get("id") and state == "on" else []
            payload = {
                "status": "ok",
                "state": state,
                "reason": _reason_text(state),
                "isOwner": owner,
                "enabled": _setting(conn, SETTING_ENABLED, True) is not False,
                "mcpUrl": mcp_url(base),
                "publicUrl": base,
                "publicUrlSource": source,
                "detectedUrl": detected_base_url(),
                "storedUrl": str(_setting(conn, SETTING_URL, "") or ""),
                "https": base.startswith("https://"),
                "tools": tools_payload(),
                "apps": [
                    {"id": str(a["id"]), "name": a["client_name"], "connectedAt": iso(a["created_at"]), "lastUsedAt": iso(a["last_used_at"])}
                    for a in apps
                ],
            }
        return response(payload)

    @flask_app.put("/api/next/mcp/oauth/settings")
    def mcp_oauth_settings():
        body = request.get_json(silent=True) or {}
        with connect() as conn:
            owner = require_owner(conn)
            if "enabled" in body:
                if not isinstance(body["enabled"], bool):
                    return response({"status": "error", "error": "enabled must be true or false"}, 400)
                _write_setting(conn, SETTING_ENABLED, body["enabled"], owner.get("id"))
            if "publicBaseUrl" in body:
                raw = str(body["publicBaseUrl"] or "").strip()
                if raw:
                    try:
                        normalized = oauth.normalize_public_base_url(raw)
                    except ValueError as exc:
                        return response({"status": "error", "error": str(exc)}, 400)
                    _write_setting(conn, SETTING_URL, normalized, owner.get("id"))
                else:
                    _write_setting(conn, SETTING_URL, None, owner.get("id"))
        return response({"status": "ok"})

    @flask_app.delete("/api/next/mcp/oauth/apps/<grant_id>")
    def mcp_oauth_revoke_app(grant_id: str):
        with connect() as conn:
            user = require_user(conn)
            try:
                done = oauth.revoke_user_grant(conn, user["id"], grant_id)
            except Exception:
                done = False
        return response({"status": "ok" if done else "error", **({} if done else {"error": "App not found"})}, 200 if done else 404)

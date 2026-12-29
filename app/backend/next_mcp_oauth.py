"""OAuth 2.1 store and rules for the MCP endpoint ("AI apps").

No HTTP and no Flask here: clients, codes, grants (token families), PKCE,
rotation, revocation and the short-lived *bridge assertion* that carries an
OAuth grant to the REST API. ``next_mcp_oauth_http`` owns the routes.

Spec: App-Guidance ``projects/discvault/specs/mcp-oauth-ai-apps.md``.

Two credentials, deliberately apart:

* ``dvapi_`` -- the user's own API token (``api_access_tokens``). Unchanged.
* ``dvoa_`` / ``dvor_`` -- OAuth access / refresh tokens issued to an AI app
  after the user consented. They are accepted on ``/mcp`` only. The REST API
  does not know the prefix, so it answers 401 -- which is the point.

A ``dvoa_`` token never reaches the REST API. The ``/mcp`` proxy verifies it
here and forwards a ``dvmcp_`` assertion instead: HMAC-signed, 60 seconds,
naming a grant. ``resolve_assertion_actor`` turns that back into an actor with
the grant's permission ceiling, re-checking on every request that the grant is
alive, the user is active and the credential epoch is unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

try:
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - import-only environments
    class Jsonb:  # type: ignore[no-redef]
        def __init__(self, value: Any) -> None:
            self.value = value


CODE_PREFIX = "dvoc_"
ACCESS_PREFIX = "dvoa_"
REFRESH_PREFIX = "dvor_"
ASSERTION_PREFIX = "dvmcp_"

CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
ASSERTION_TTL_SECONDS = 60
CONSENT_TTL_SECONDS = 600
UNUSED_CLIENT_TTL = timedelta(days=1)
MAX_CLIENTS = 500
# A client this new may still be waiting for its user to sign in and consent.
FRESH_CLIENT_GRACE = timedelta(minutes=15)
MAX_REDIRECT_URIS = 10
MAX_REDIRECT_URI_LENGTH = 2000
MAX_CLIENT_NAME_LENGTH = 80
# last_used_at is a "when did it last do something" answer, not a heartbeat:
# writing it on every request would turn each tool call into two writes.
LAST_USED_RESOLUTION = timedelta(seconds=60)

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
REFUSED_SCHEMES = {"javascript", "data", "file", "ftp", "ws", "wss", "vbscript", "blob", "about"}

# What each MCP tool does to the collection. This is the classification the
# capability ceiling hangs on, and the reason a new tool cannot slip in: a test
# requires every name in MCP_TOOL_NAMES to be listed here, and pins the
# destructive and creating sets, so a tool that deletes or writes has to be
# classified on purpose.
MCP_TOOL_KINDS: dict[str, str] = {
    "search_collection": "read",
    "get_collection_stats": "read",
    "get_movie_details": "read",
    "add_movie": "creates",
    "delete_movie": "destructive",
    "lookup_barcode": "read",
    "list_all_movies": "read",
    "get_watchlist": "read",
    "get_watch_history": "read",
    "get_groups": "read",
    "get_collection_stats_detailed": "read",
    "get_top_formats": "read",
    "get_top_genres": "read",
    "get_top_directors": "read",
    "get_top_actors": "read",
}


class OAuthError(Exception):
    """An OAuth protocol error, rendered by the HTTP layer as RFC 6749 JSON."""

    def __init__(self, error: str, description: str = "", status: int = 400) -> None:
        super().__init__(description or error)
        self.error = error
        self.description = description or error
        self.status = status


# ---------------------------------------------------------------------------
# primitives


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hash_secret(value: str) -> str:
    """SHA-256 of a random 256-bit secret. No salt needed: the input is not a
    password, it cannot be guessed, and the hash has to be a lookup key."""

    return hashlib.sha256(f"discvault-mcp-oauth:{value}".encode("utf-8")).hexdigest()


def new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signing_secret() -> bytes:
    try:
        from .next_auth import _jwt_secret
    except ImportError:  # pragma: no cover - supports gunicorn next_app:app
        from next_auth import _jwt_secret
    return f"discvault-mcp-oauth-signing:{_jwt_secret()}".encode("utf-8")


# ---------------------------------------------------------------------------
# redirect URIs and client registration


def validate_redirect_uri(value: Any) -> str:
    """Return the redirect URI if it is acceptable, else raise ``OAuthError``.

    https; http only for loopback; a custom app scheme (``vscode://``,
    ``cursor://``); never javascript/data/file/ftp/ws, fragments, whitespace or
    anything over 2000 characters. ``http://localhost.evil.com`` must fail: the
    host is compared as a whole, never as a prefix.
    """

    uri = value if isinstance(value, str) else ""
    bad = OAuthError("invalid_redirect_uri", "redirect_uri is not acceptable")
    if not uri or len(uri) > MAX_REDIRECT_URI_LENGTH or any(ch.isspace() for ch in uri) or "\x00" in uri:
        raise bad
    try:
        parts = urlsplit(uri)
        _ = parts.port  # raises ValueError on a bad port
    except ValueError as exc:
        raise bad from exc
    scheme = parts.scheme.lower()
    if not scheme or scheme in REFUSED_SCHEMES or parts.fragment or "#" in uri:
        raise bad
    if parts.username is not None or parts.password is not None:
        raise bad
    if scheme == "https":
        if not parts.hostname:
            raise bad
        return uri
    if scheme == "http":
        if (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
            raise bad
        return uri
    # Custom app scheme: RFC 3986 scheme syntax, and something after it.
    if not all(ch.isalnum() or ch in "+-." for ch in scheme) or not (parts.netloc or parts.path):
        raise bad
    return uri


def _is_loopback(uri: str) -> bool:
    parts = urlsplit(uri)
    return parts.scheme.lower() == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def redirect_uri_matches(registered: list[str], presented: str) -> bool:
    """Exact match; for loopback only the port may differ (RFC 8252 7.3)."""

    for candidate in registered:
        if candidate == presented:
            return True
        if _is_loopback(candidate) and _is_loopback(presented):
            a, b = urlsplit(candidate), urlsplit(presented)
            if (
                (a.hostname or "").lower() == (b.hostname or "").lower()
                and a.path == b.path
                and a.query == b.query
            ):
                return True
    return False


def clean_client_name(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text[:MAX_CLIENT_NAME_LENGTH] or "AI assistant"


def cleanup_clients(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM mcp_oauth_clients WHERE first_grant_at IS NULL AND created_at < now() - %s::interval",
            (f"{int(UNUSED_CLIENT_TTL.total_seconds())} seconds",),
        )
        cur.execute("DELETE FROM mcp_oauth_codes WHERE expires_at < now() - interval '1 hour'")


def register_client(conn, payload: Any) -> dict[str, Any]:
    """RFC 7591, public clients only. Bounded, because it is unauthenticated."""

    if not isinstance(payload, dict):
        raise OAuthError("invalid_client_metadata", "Registration body must be a JSON object")
    method = payload.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise OAuthError("invalid_client_metadata", "Only public clients (token_endpoint_auth_method none) are supported")
    grant_types = payload.get("grant_types") or ["authorization_code"]
    if not isinstance(grant_types, list) or not set(grant_types) <= {"authorization_code", "refresh_token"}:
        raise OAuthError("invalid_client_metadata", "Unsupported grant_types")
    response_types = payload.get("response_types") or ["code"]
    if not isinstance(response_types, list) or set(response_types) != {"code"}:
        raise OAuthError("invalid_client_metadata", "Unsupported response_types")
    uris = payload.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
        raise OAuthError("invalid_redirect_uri", f"Provide 1 to {MAX_REDIRECT_URIS} redirect_uris")
    checked = [validate_redirect_uri(uri) for uri in uris]
    name = clean_client_name(payload.get("client_name"))

    cleanup_clients(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM mcp_oauth_clients")
        count = int(cur.fetchone()["n"])
        if count >= MAX_CLIENTS:
            # Make room by dropping the oldest clients that never received a
            # grant and are no longer fresh. A client that has tokens is never
            # evicted.
            cur.execute(
                """
                DELETE FROM mcp_oauth_clients WHERE client_id IN (
                    SELECT client_id FROM mcp_oauth_clients
                    WHERE first_grant_at IS NULL AND created_at < now() - %s::interval
                    ORDER BY created_at
                    LIMIT %s
                )
                -- Checked again on the row itself: consent may have given this
                -- client a grant while the delete waited for it.
                AND first_grant_at IS NULL
                """,
                (f"{int(FRESH_CLIENT_GRACE.total_seconds())} seconds", count - MAX_CLIENTS + 1),
            )
            cur.execute("SELECT COUNT(*) AS n FROM mcp_oauth_clients")
            if int(cur.fetchone()["n"]) >= MAX_CLIENTS:
                raise OAuthError("temporarily_unavailable", "Too many registered clients; try again later", 503)
        client_id = "dvc_" + secrets.token_urlsafe(18)
        cur.execute(
            "INSERT INTO mcp_oauth_clients (client_id, client_name, redirect_uris) VALUES (%s, %s, %s)",
            (client_id, name, Jsonb(checked)),
        )
    return {
        "client_id": client_id,
        "client_name": name,
        "redirect_uris": checked,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_id_issued_at": int(time.time()),
    }


def get_client(conn, client_id: Any) -> dict[str, Any] | None:
    if not isinstance(client_id, str) or not client_id or len(client_id) > 100:
        return None
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM mcp_oauth_clients WHERE client_id=%s", (client_id,))
        return cur.fetchone()


# ---------------------------------------------------------------------------
# credential epoch and the capability ceiling


def credential_epoch(conn, user_id: Any) -> str | None:
    """A fingerprint of the user's credential state, or None for no such user.

    DiscVault has no session-epoch column, so this is derived: the legacy
    password hash, the TOTP secret and its confirmation, the set of passkey ids
    and the account status. Any change there ends that user's AI apps and
    nobody else's. It is stricter than strictly needed (adding a passkey also
    disconnects assistants); the safe failure is "the assistant asks again".
    """

    with conn.cursor() as cur:
        cur.execute("SELECT status FROM users WHERE id=%s", (user_id,))
        user = cur.fetchone()
        if user is None:
            return None
        parts: list[str] = [f"status={user['status']}"]
        cur.execute("SELECT password_hash FROM legacy_password_credentials WHERE user_id=%s", (user_id,))
        row = cur.fetchone()
        parts.append(f"pw={row['password_hash'] if row else ''}")
        cur.execute(
            "SELECT encode(nonce, 'hex') AS nonce, confirmed_at FROM legacy_totp_credentials WHERE user_id=%s",
            (user_id,),
        )
        row = cur.fetchone()
        parts.append(f"totp={row['nonce']}:{row['confirmed_at']}" if row else "totp=")
        cur.execute("SELECT id FROM passkey_credentials WHERE user_id=%s ORDER BY id", (user_id,))
        parts.append("pk=" + ",".join(str(r["id"]) for r in cur.fetchall()))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def grant_permission_keys() -> list[str]:
    """The ceiling of every OAuth grant: ``mcp.use`` and each non-destructive
    tool. ``delete_movie`` is never granted to an AI app, whatever the role."""

    keys = ["mcp.use"]
    keys.extend(f"mcp.tool.{name}" for name, kind in MCP_TOOL_KINDS.items() if kind != "destructive")
    return keys


# ---------------------------------------------------------------------------
# PKCE, codes, tokens


def resource_matches(presented: str, stored: str) -> bool:
    """RFC 8707 ``resource`` at the token endpoint: the MCP URL it was issued
    for, or that URL's origin. /oauth/authorize accepts both spellings, so the
    token endpoint must too -- a client that named the origin there would
    otherwise be refused with invalid_target when it redeems the code."""

    parts = urlsplit(stored)
    origin = f"{parts.scheme}://{parts.netloc}"
    return presented.rstrip("/") in {stored.rstrip("/"), origin}


def pkce_s256(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def valid_code_challenge(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 43 <= len(value) <= 128
        and all(ch.isalnum() or ch in "-._~" for ch in value)
    )


def valid_code_verifier(value: Any) -> bool:
    return valid_code_challenge(value)


def issue_code(
    conn,
    *,
    client_id: str,
    user_id: Any,
    redirect_uri: str,
    code_challenge: str,
    resource: str,
) -> str:
    epoch = credential_epoch(conn, user_id)
    if epoch is None:
        raise OAuthError("access_denied", "User no longer exists")
    code = new_secret(CODE_PREFIX)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO mcp_oauth_codes
                (code_hash, client_id, user_id, redirect_uri, code_challenge, resource, credential_epoch, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (hash_secret(code), client_id, user_id, redirect_uri, code_challenge, resource, epoch, _now() + CODE_TTL),
        )
        cur.execute(
            "UPDATE mcp_oauth_clients SET first_grant_at=COALESCE(first_grant_at, now()) WHERE client_id=%s",
            (client_id,),
        )
    return code


def _token_response(access: str, refresh: str) -> dict[str, Any]:
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh,
        "scope": "mcp",
    }


def _revoke_grant(conn, grant_id: Any, reason: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE mcp_oauth_grants SET revoked_at=COALESCE(revoked_at, now()), revoked_reason=COALESCE(revoked_reason, %s) WHERE id=%s",
            (reason, grant_id),
        )


def exchange_code(
    conn,
    *,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    resource: str | None,
    expected_resource: str,
) -> dict[str, Any]:
    """Authorization-code grant. Order of checks follows the framework page.

    Callers must ``conn.commit()`` after an ``OAuthError`` as well: reuse
    detection revokes a family, and that write must survive the raise.
    """

    bad = OAuthError("invalid_grant", "Authorization code is invalid, expired or already used")
    if not isinstance(code, str) or not code.startswith(CODE_PREFIX):
        raise bad
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM mcp_oauth_codes WHERE code_hash=%s FOR UPDATE", (hash_secret(code),))
        row = cur.fetchone()
        if row is None or row["client_id"] != client_id:
            raise bad
        if row["used_at"] is not None:
            # A code presented twice means a copy leaked: revoke what it made.
            cur.execute(
                "UPDATE mcp_oauth_grants SET revoked_at=COALESCE(revoked_at, now()), revoked_reason=COALESCE(revoked_reason, 'code_reuse') "
                "WHERE client_id=%s AND user_id=%s AND created_at >= %s",
                (client_id, row["user_id"], row["used_at"] - timedelta(seconds=1)),
            )
            conn.commit()
            raise bad
        if row["expires_at"] <= _now():
            raise bad
        if row["redirect_uri"] != redirect_uri:
            raise bad
        if not valid_code_verifier(code_verifier) or not hmac.compare_digest(
            pkce_s256(code_verifier), row["code_challenge"]
        ):
            raise OAuthError("invalid_grant", "PKCE verification failed")
        if resource and not resource_matches(resource, row["resource"]):
            raise OAuthError("invalid_target", "resource does not match the authorization request")
        if row["resource"].rstrip("/") != expected_resource.rstrip("/"):
            raise OAuthError("invalid_target", "The server address changed since consent; ask permission again")
        epoch = credential_epoch(conn, row["user_id"])
        if epoch is None or epoch != row["credential_epoch"]:
            raise OAuthError("invalid_grant", "The account changed since consent; ask permission again")
        cur.execute("UPDATE mcp_oauth_codes SET used_at=now() WHERE code_hash=%s", (row["code_hash"],))
        access, refresh = new_secret(ACCESS_PREFIX), new_secret(REFRESH_PREFIX)
        now = _now()
        cur.execute(
            """
            INSERT INTO mcp_oauth_grants
                (client_id, user_id, resource, credential_epoch, permission_keys,
                 access_hash, access_expires_at, refresh_hash, refresh_expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                client_id, row["user_id"], row["resource"], epoch, Jsonb(grant_permission_keys()),
                hash_secret(access), now + ACCESS_TTL, hash_secret(refresh), now + REFRESH_TTL,
            ),
        )
    return _token_response(access, refresh)


def refresh_tokens(conn, *, client_id: str, refresh_token: str, expected_resource: str) -> dict[str, Any]:
    """Refresh-token grant with rotation and reuse detection (whole family)."""

    bad = OAuthError("invalid_grant", "Refresh token is invalid, expired or revoked")
    if not isinstance(refresh_token, str) or not refresh_token.startswith(REFRESH_PREFIX):
        raise bad
    digest = hash_secret(refresh_token)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM mcp_oauth_grants WHERE (refresh_hash=%s OR previous_refresh_hash=%s) AND client_id=%s FOR UPDATE",
            (digest, digest, client_id),
        )
        row = cur.fetchone()
        if row is None:
            raise bad
        if row["revoked_at"] is not None:
            raise bad
        if row["refresh_hash"] != digest:
            # An already-rotated token again: a copy leaked. Revoke the family
            # and commit *before* raising, or the revocation is rolled back.
            _revoke_grant(conn, row["id"], "refresh_reuse")
            conn.commit()
            raise bad
        if row["refresh_expires_at"] <= _now():
            raise bad
        if row["resource"].rstrip("/") != expected_resource.rstrip("/"):
            raise OAuthError("invalid_target", "The server address changed since consent; ask permission again")
        epoch = credential_epoch(conn, row["user_id"])
        if epoch is None or epoch != row["credential_epoch"]:
            _revoke_grant(conn, row["id"], "credentials_changed")
            conn.commit()
            raise OAuthError("invalid_grant", "The account changed since consent; ask permission again")
        access, refresh = new_secret(ACCESS_PREFIX), new_secret(REFRESH_PREFIX)
        now = _now()
        cur.execute(
            """
            UPDATE mcp_oauth_grants
            SET access_hash=%s, access_expires_at=%s,
                previous_refresh_hash=refresh_hash, refresh_hash=%s, refresh_expires_at=%s
            WHERE id=%s
            """,
            (hash_secret(access), now + ACCESS_TTL, hash_secret(refresh), now + REFRESH_TTL, row["id"]),
        )
    return _token_response(access, refresh)


def revoke_token(conn, token: Any) -> None:
    """RFC 7009: never errors. Revoking any token of a family revokes the family."""

    if not isinstance(token, str) or not token:
        return
    digest = hash_secret(token)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE mcp_oauth_grants SET revoked_at=COALESCE(revoked_at, now()), revoked_reason=COALESCE(revoked_reason, 'revoked') "
            "WHERE access_hash=%s OR refresh_hash=%s OR previous_refresh_hash=%s",
            (digest, digest, digest),
        )


def authenticate_access_token(conn, token: Any, *, expected_resource: str) -> dict[str, Any] | None:
    """The grant row if ``token`` is a live OAuth access token, else None.

    Valid only when the row exists, is not revoked, has not expired, belongs to
    an active user whose credential epoch is unchanged, and was issued for this
    server address. Touches ``last_used_at`` (at most once a minute).
    """

    if not isinstance(token, str) or not token.startswith(ACCESS_PREFIX) or len(token) > 200:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.*, u.username, u.display_name, c.client_name
            FROM mcp_oauth_grants g
            JOIN users u ON u.id = g.user_id AND u.status = 'active'
            JOIN mcp_oauth_clients c ON c.client_id = g.client_id
            WHERE g.access_hash=%s AND g.revoked_at IS NULL AND g.access_expires_at > now()
            """,
            (hash_secret(token),),
        )
        row = cur.fetchone()
        if row is None:
            return None
        if row["resource"].rstrip("/") != expected_resource.rstrip("/"):
            return None
        if credential_epoch(conn, row["user_id"]) != row["credential_epoch"]:
            _revoke_grant(conn, row["id"], "credentials_changed")
            return None
        _touch(conn, row)
    return row


def _touch(conn, row: dict[str, Any]) -> None:
    last = row.get("last_used_at")
    if last is not None and _now() - last < LAST_USED_RESOLUTION:
        return
    with conn.cursor() as cur:
        cur.execute("UPDATE mcp_oauth_grants SET last_used_at=now() WHERE id=%s", (row["id"],))


def list_user_grants(conn, user_id: Any) -> list[dict[str, Any]]:
    """The current user's apps only. The owner sees their own, never others'."""

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.id, c.client_name, g.created_at, g.last_used_at
            FROM mcp_oauth_grants g JOIN mcp_oauth_clients c ON c.client_id = g.client_id
            WHERE g.user_id=%s AND g.revoked_at IS NULL AND g.refresh_expires_at > now()
            ORDER BY g.created_at DESC
            """,
            (user_id,),
        )
        return list(cur.fetchall())


def revoke_user_grant(conn, user_id: Any, grant_id: Any) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE mcp_oauth_grants SET revoked_at=now(), revoked_reason='user' WHERE id=%s AND user_id=%s AND revoked_at IS NULL",
            (grant_id, user_id),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# the bridge assertion


def mint_assertion(grant_id: Any, user_id: Any, *, now: float | None = None, secret: bytes | None = None) -> str:
    payload = _b64url(
        json.dumps({"g": str(grant_id), "u": str(user_id), "exp": int((now or time.time()) + ASSERTION_TTL_SECONDS)}).encode()
    )
    mac = hmac.new(secret or _signing_secret(), payload.encode("ascii"), hashlib.sha256).digest()
    return f"{ASSERTION_PREFIX}{payload}.{_b64url(mac)}"


def verify_assertion(token: Any, *, now: float | None = None, secret: bytes | None = None) -> dict[str, str] | None:
    if not isinstance(token, str) or not token.startswith(ASSERTION_PREFIX) or len(token) > 500:
        return None
    body = token[len(ASSERTION_PREFIX):]
    try:
        payload, mac = body.split(".", 1)
        expected = hmac.new(secret or _signing_secret(), payload.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64url_decode(mac), expected):
            return None
        data = json.loads(_b64url_decode(payload))
        if int(data["exp"]) < (now or time.time()):
            return None
        return {"grant_id": str(data["g"]), "user_id": str(data["u"])}
    except (ValueError, KeyError, TypeError, UnicodeError):
        return None


def resolve_assertion_actor(conn, token: Any) -> dict[str, Any] | None:
    """The actor a ``dvmcp_`` bearer stands for, or None.

    Same shape ``next_auth_current_api_token_user`` returns, with the grant's
    ceiling as the token's permission keys -- so the web UI's own permission
    code (role intersected with token keys) decides, not a copy of it.
    Re-checked per request: revoking a grant stops it at once rather than
    after the assertion's 60 seconds.
    """

    claims = verify_assertion(token)
    if claims is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.id AS grant_id, g.user_id, g.credential_epoch, g.permission_keys, c.client_name,
                   u.id, u.username, u.display_name, u.first_name, u.last_name, u.status, u.created_at, u.updated_at
            FROM mcp_oauth_grants g
            JOIN users u ON u.id = g.user_id AND u.status = 'active'
            JOIN mcp_oauth_clients c ON c.client_id = g.client_id
            WHERE g.id=%s AND g.user_id=%s AND g.revoked_at IS NULL AND g.refresh_expires_at > now()
            """,
            (claims["grant_id"], claims["user_id"]),
        )
        row = cur.fetchone()
    if row is None or credential_epoch(conn, row["user_id"]) != row["credential_epoch"]:
        return None
    keys = [str(k) for k in (row["permission_keys"] or [])]
    actor = {k: row[k] for k in ("id", "username", "display_name", "first_name", "last_name", "status", "created_at", "updated_at")}
    actor["apiToken"] = {
        "id": row["grant_id"],
        "name": row["client_name"],
        "scopes": ["mcp"],
        "permissionKeys": keys,
        "clientKind": "oauth",
    }
    return actor


# ---------------------------------------------------------------------------
# public address


def normalize_public_base_url(value: Any) -> str:
    """``http(s)://host[:port]`` only: no path, query, credentials or fragment."""

    text = str(value or "").strip()
    error = ValueError("Enter an address like https://discvault.example.com (no path)")
    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise error
    if parts.path not in {"", "/"} or parts.query or parts.fragment or parts.username or parts.password or "#" in text:
        raise error
    try:
        port = parts.port
    except ValueError as exc:
        raise error from exc
    host = parts.hostname.lower()
    try:
        if ipaddress.ip_address(host).version == 6:
            host = f"[{host}]"
    except ValueError:
        pass
    return f"{parts.scheme.lower()}://{host}" + (f":{port}" if port else "")

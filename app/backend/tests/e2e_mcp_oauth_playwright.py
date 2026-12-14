"""Real browser flow for MCP OAuth ("AI apps"): API + bridge + Chromium.

Not a unittest (the name does not match test_*.py); run it directly:

    python tests/e2e_mcp_oauth_playwright.py [screenshot-dir]

Needs DATABASE_URL (migrated), JWT_SECRET, `pip install playwright` and a
Chromium (`playwright install chromium`, or PLAYWRIGHT_CHROMIUM_EXECUTABLE).

What it proves that mocks cannot:
* the flow STARTS LOGGED OUT, lands on the app's login screen with ``next``,
  and after login the SPA returns to the consent page (a foreign ``next`` is
  ignored) -- the half of the login redirect that once shipped missing;
* a real click on Allow and Cancel, with the callback on ANOTHER ORIGIN, ends on
  that callback with code/state/iss (or access_denied) and no CSP violation;
* PKCE exchange, then ``tools/list`` and a real tool call through the real
  /mcp proxy and the real bridge, as the consenting user; ``delete_movie`` is
  refused although the user is the owner;
* the AI apps tab lists the app with a real last-used time, and revoking it
  ends access at once.
"""

import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

DATABASE_URL = os.environ["DATABASE_URL"]
os.environ.setdefault("JWT_SECRET", "e2e-secret-not-for-production")
SHOTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


API_PORT, MCP_PORT, CB_PORT = free_port(), free_port(), free_port()
API = f"http://127.0.0.1:{API_PORT}"
CALLBACK = f"http://127.0.0.1:{CB_PORT}/callback"
VERIFIER = secrets.token_urlsafe(48)
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()

callbacks: list[dict] = []


class Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/callback":  # not the browser's favicon request
            callbacks.append({k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()})
        body = b"<html><body><h1 id='cb'>callback reached</h1></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def http(method, url, *, json_body=None, form=None, headers=None):
    data, hdrs = None, dict(headers or {})
    if json_body is not None:
        data, hdrs["Content-Type"] = json.dumps(json_body).encode(), "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(), dict(exc.headers)


def check(condition, message):
    print(("ok   " if condition else "FAIL ") + message)
    if not condition:
        raise SystemExit(f"e2e failed: {message}")


def wait_for(url, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except urllib.error.HTTPError:
            return
        except Exception:
            time.sleep(0.5)
    raise SystemExit(f"timeout waiting for {url}")


def mcp(token, method, params=None, rid=1):
    status, body, headers = http(
        "POST", f"{API}/mcp", json_body={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    return status, (json.loads(body) if body.startswith("{") else body), headers


def main():
    db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
    previous = db.execute("SELECT value FROM app_settings WHERE key='auth_enabled'").fetchone()
    user = db.execute(
        "INSERT INTO users (username, display_name) VALUES (%s, 'E2E Owner') RETURNING id",
        (f"e2e-owner-{uuid.uuid4()}",),
    ).fetchone()["id"]
    db.execute("INSERT INTO passkey_credentials (id, user_id, public_key) VALUES (%s, %s, %s)", (f"e2e-{uuid.uuid4()}", user, b"k"))
    db.execute("INSERT INTO user_roles (user_id, role_id) SELECT %s, id FROM roles WHERE key='owner'", (user,))
    db.execute(
        "INSERT INTO app_settings (key, value, is_secret) VALUES ('auth_enabled', 'true'::jsonb, false) "
        "ON CONFLICT (key) DO UPDATE SET value='true'::jsonb"
    )
    env = dict(os.environ, PORT=str(API_PORT), DISCVAULT_MCP_URL=f"http://127.0.0.1:{MCP_PORT}",
               RP_ID="127.0.0.1", RP_ORIGINS=API, DISCVAULT_INSTALLATION_COUNT="off")
    procs = [
        subprocess.Popen([sys.executable, "-m", "gunicorn", "--bind", f"127.0.0.1:{API_PORT}", "--workers", "2", "next_app:app"],
                         cwd=BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
        subprocess.Popen([sys.executable, str(BACKEND.parent / "mcp-server" / "server.py"), "--http", "--host", "127.0.0.1", "--port", str(MCP_PORT)],
                         env=dict(env, DISCVAULT_API=API), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
    ]
    cb_server = HTTPServer(("127.0.0.1", CB_PORT), Callback)
    threading.Thread(target=cb_server.serve_forever, daemon=True).start()
    try:
        wait_for(f"{API}/api/next/health")
        wait_for(f"http://127.0.0.1:{MCP_PORT}/health")
        run(db, user)
        print("e2e passed")
    finally:
        for p in procs:
            p.terminate()
        cb_server.shutdown()
        db.execute("DELETE FROM users WHERE id=%s", (user,))
        db.execute("DELETE FROM mcp_oauth_clients WHERE client_name LIKE 'e2e-%'")
        if previous is None:
            db.execute("DELETE FROM app_settings WHERE key='auth_enabled'")
        else:
            db.execute("UPDATE app_settings SET value=%s WHERE key='auth_enabled'", (psycopg.types.json.Jsonb(previous["value"]),))


def run(db, user):
    import jwt as pyjwt

    cookie = pyjwt.encode(
        {"sub": str(user), "usr": "e2e", "iat": int(time.time()), "exp": int(time.time()) + 3600},
        os.environ["JWT_SECRET"], algorithm="HS256",
    )
    # discovery, as a connector would do it
    status, body, headers = http("POST", f"{API}/mcp", json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    check(status == 401 and 'resource_metadata="' in headers.get("WWW-Authenticate", ""), "/mcp without a token answers 401 with resource_metadata")
    meta = json.loads(http("GET", f"{API}/.well-known/oauth-authorization-server")[1])
    check(meta["code_challenge_methods_supported"] == ["S256"], "authorization-server metadata advertises S256")

    def register(name):
        s, b, _ = http("POST", meta["registration_endpoint"], json_body={"client_name": name, "redirect_uris": [CALLBACK]})
        check(s == 201, f"registered {name}")
        return json.loads(b)["client_id"]

    def authorize_url(client_id, state):
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": state,
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"{API}/mcp",
        })
        return f"{API}/oauth/authorize?{q}"

    with sync_playwright() as pw:
        exe = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        browser = pw.chromium.launch(**({"executable_path": exe} if exe else {}), args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1100, "height": 900})
        ctx.add_init_script("window.__csp = []; document.addEventListener('securitypolicyviolation', e => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));")
        page = ctx.new_page()
        console_csp = []
        page.on("console", lambda m: console_csp.append(m.text) if "Content Security Policy" in m.text else None)

        # 1. start logged out ------------------------------------------------
        client_id = register("e2e-Claude")
        url = authorize_url(client_id, "state-allow")
        page.goto(url)
        page.wait_for_url("**/?next=*")
        check("/oauth/authorize" in urllib.parse.unquote(page.url) and "oauth/authorize" not in page.url.split("?")[0],
              "logged out: sent to the app with next=/oauth/authorize...")
        page.wait_for_selector("#appOidcLoginButton, #appLoginPasskeyButton, .login-primary", state="attached", timeout=30000)
        if SHOTS:
            page.screenshot(path=str(SHOTS / "1-logged-out-login.png"))

        # 2. log in (session cookie, as the passkey ceremony ends) and come back
        ctx.add_cookies([{"name": "dv_next_session", "value": cookie, "url": API}])
        page.reload()
        page.wait_for_url("**/oauth/authorize?*", timeout=30000)
        page.wait_for_selector("button[value=allow]")
        check("E2E Owner" in page.inner_text("main"), "after login the SPA returned to the consent page, as the logged-in user")
        csp = ctx.request.get(page.url).headers.get("content-security-policy", "")  # the page's own CSP forbids fetch()
        check(f"form-action 'self' http://127.0.0.1:{CB_PORT}" in csp and "frame-ancestors 'none'" in csp, "consent CSP allows only the registered callback origin")
        if SHOTS:
            page.screenshot(path=str(SHOTS / "2-consent.png"))

        # foreign next is ignored
        other = ctx.new_page()
        other.goto(f"{API}/?next=https://evil.example/oauth/authorize")
        other.wait_for_timeout(2500)
        check(urllib.parse.urlsplit(other.url).netloc == f"127.0.0.1:{API_PORT}", "a foreign next value is ignored")
        other.close()

        # 3. real click on Allow, callback on another origin -------------------
        page.click("button[value=allow]")
        try:
            page.wait_for_url(f"{CALLBACK}*", timeout=15000)
        except Exception:
            print("DEBUG url:", page.url, "| csp:", page.evaluate("window.__csp"), "| console:", console_csp, "| body:", page.inner_text("body")[:600])
            raise
        check(page.inner_text("#cb") == "callback reached", "the browser ended on the callback (no form-action block)")
        got = callbacks[-1]
        check(got.get("state") == "state-allow" and got.get("iss") == API and got.get("code", "").startswith("dvoc_"), "callback carries code, state and iss")
        check(page.evaluate("window.__csp.length") == 0 and not console_csp, "no CSP violation on allow")

        # 4. tokens and the real MCP chain ------------------------------------------
        s, b, _ = http("POST", meta["token_endpoint"], form={
            "grant_type": "authorization_code", "client_id": client_id, "code": got["code"],
            "redirect_uri": CALLBACK, "code_verifier": VERIFIER, "resource": f"{API}/mcp"})
        check(s == 200, "PKCE code exchange")
        tokens = json.loads(b)
        s, listing, _ = mcp(tokens["access_token"], "tools/list")
        names = {t["name"] for t in listing["result"]["tools"]}
        check(s == 200 and "search_collection" in names, "tools/list works through the real proxy and bridge")
        s, called, _ = mcp(tokens["access_token"], "tools/call", {"name": "get_collection_stats", "arguments": {}}, 2)
        text = json.dumps(called)
        check(s == 200 and "Permission denied" not in text and "Authentication failed" not in text, "a tool call reaches the REST API as the consenting user")
        s, denied, _ = mcp(tokens["access_token"], "tools/call", {"name": "delete_movie", "arguments": {"movie_id": "x"}}, 3)
        check("Permission denied" in json.dumps(denied), "delete_movie is refused for an OAuth app, although the user is the owner")
        s, _, _ = http("GET", f"{API}/api/next/mcp/catalog", headers={"Authorization": f"Bearer {tokens['access_token']}"})
        check(s == 401, "the OAuth token is not accepted by the web API")
        s, _, _ = http("POST", f"{API}/mcp", json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                       headers={"Authorization": f"Bearer {cookie}"})
        check(s == 401, "a session JWT is not accepted on /mcp")

        # 5. AI apps tab: connected app with a real last use --------------------------
        page.goto(f"{API}/profile")
        page.wait_for_selector("[data-profile-tab=aiapps]", state="visible", timeout=30000)
        page.click("[data-profile-tab=aiapps]")
        page.wait_for_selector("#aiAppsConnected li button", timeout=15000)
        listed = page.inner_text("#aiAppsConnected")
        check("e2e-Claude" in listed and "Never used" not in listed, "Connected apps lists the app with a real last-used time")
        check(page.input_value("#aiAppsMcpUrl") == f"{API}/mcp", "the MCP address is shown, ready to copy")
        check(page.is_visible("#aiAppsSettingsCard"), "the owner sees the settings card")
        if SHOTS:
            page.screenshot(path=str(SHOTS / "3-ai-apps-tab.png"), full_page=True)
        page.once("dialog", lambda d: d.accept())
        page.click("#aiAppsConnected li button")
        page.wait_for_selector("#aiAppsConnected li.muted", timeout=15000)
        s, _, _ = mcp(tokens["access_token"], "tools/list")
        check(s == 401, "revoking the app ends its access at once")

        # 6. deny ---------------------------------------------------------------------
        second = register("e2e-ChatGPT")
        page.goto(authorize_url(second, "state-deny"))
        page.wait_for_selector("button[value=deny]")
        page.click("button[value=deny]")
        page.wait_for_url(f"{CALLBACK}*", timeout=15000)
        denial = callbacks[-1]
        check(denial.get("error") == "access_denied" and denial.get("state") == "state-deny" and "code" not in denial, "Cancel returns access_denied without a code")
        check(page.evaluate("window.__csp.length") == 0 and not console_csp, "no CSP violation on deny")
        browser.close()


if __name__ == "__main__":
    main()

"""Auth: bearer token, passcode login + session cookie, lockout, CSRF header, hook secret."""
from __future__ import annotations

from test_server_fakes import API_TOKEN, HOOK_SECRET, PASSCODE, bearer, client, hook_headers, make_hub

from hub import server


def test_health_is_public_and_reveals_nothing():
    c = client(make_hub())
    r = c.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["authenticated"] is False and body["login_configured"] is True
    assert API_TOKEN not in r.text and HOOK_SECRET not in r.text


def test_api_requires_auth():
    c = client(make_hub())
    for path in ("/api/sessions", "/api/alerts", "/api/stats", "/api/search?q=x", "/api/digest", "/api/profiles"):
        assert c.get(path).status_code == 401, path
    assert c.post("/api/alerts/ack-all").status_code == 401


def test_bearer_token():
    c = client(make_hub())
    assert c.get("/api/sessions", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.get("/api/sessions", headers={"Authorization": "Basic " + API_TOKEN}).status_code == 401
    assert c.get("/api/sessions", headers=bearer()).status_code == 200
    assert c.get("/api/health", headers=bearer()).json()["authenticated"] is True


def test_login_sets_strict_httponly_cookie_and_cookie_authenticates():
    c = client(make_hub())
    r = c.post("/api/login", json={"passcode": PASSCODE})
    assert r.status_code == 200
    sc = r.headers["set-cookie"].lower()
    assert "hub_session=" in sc and "httponly" in sc and "samesite=strict" in sc and "max-age=2592000" in sc
    assert "secure" not in sc  # plain http on 127.0.0.1
    assert c.get("/api/sessions").status_code == 200
    assert c.get("/api/health").json()["authenticated"] is True


def test_cookie_is_secure_behind_tailscale_https():
    c = client(make_hub())
    r = c.post("/api/login", json={"passcode": PASSCODE}, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_cookie_writes_need_ui_header():
    c = client(make_hub())
    c.post("/api/login", json={"passcode": PASSCODE})
    assert c.post("/api/alerts/ack-all").status_code == 403
    assert c.post("/api/alerts/ack-all", headers={"X-Hub-UI": "1"}).status_code == 200
    # bearer clients (CLI/MCP) do not need it
    c2 = client(make_hub())
    assert c2.post("/api/alerts/ack-all", headers=bearer()).status_code == 200


def test_wrong_passcode_and_lockout_after_five_failures():
    hub = make_hub()
    c = client(hub)
    for i in range(4):
        r = c.post("/api/login", json={"passcode": "nope"})
        assert r.status_code == 401
        assert r.json()["attempts_left"] == 4 - i
    r = c.post("/api/login", json={"passcode": "nope"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    # even the right passcode is refused while locked out
    r = c.post("/api/login", json={"passcode": PASSCODE})
    assert r.status_code == 429
    assert c.get("/api/sessions").status_code == 401
    # another tailnet peer (tailscale serve appends it to X-Forwarded-For) is not locked out
    r = c.post("/api/login", json={"passcode": PASSCODE}, headers={"X-Forwarded-For": "100.64.0.7"})
    assert r.status_code == 200


def test_lockout_expires_after_window():
    now = [1000.0]
    lim = server.LoginLimiter(clock=lambda: now[0])
    for _ in range(5):
        lim.fail("a")
    assert lim.locked_for("a") > 0
    now[0] += 599
    assert lim.locked_for("a") > 0
    now[0] += 2
    assert lim.locked_for("a") == 0


def test_spoofed_forwarded_prefix_does_not_dodge_lockout():
    hub = make_hub()
    c = client(hub)
    for i in range(5):
        c.post("/api/login", json={"passcode": "nope"},
               headers={"X-Forwarded-For": f"1.2.3.{i}, 100.64.0.9"})
    r = c.post("/api/login", json={"passcode": PASSCODE}, headers={"X-Forwarded-For": "9.9.9.9, 100.64.0.9"})
    assert r.status_code == 429


def test_global_lockout_caps_distributed_guessing():
    lim = server.LoginLimiter(per_client=5, global_max=30)
    for i in range(30):
        lim.fail(f"peer{i}")
    assert lim.locked_for("fresh-peer") > 0


def test_no_passcode_set():
    hub = make_hub()
    hub.cfg.passcode_hash = None
    c = client(hub)
    assert c.get("/api/health").json()["login_configured"] is False
    r = c.post("/api/login", json={"passcode": PASSCODE})
    assert r.status_code == 503 and "passcode" in r.json()["error"]


def test_logout_revokes_cookie():
    c = client(make_hub())
    c.post("/api/login", json={"passcode": PASSCODE})
    cookie = c.cookies.get("hub_session")
    assert c.post("/api/logout").status_code == 200
    c.cookies.set("hub_session", cookie)  # replaying the old cookie must fail
    assert c.get("/api/sessions").status_code == 401


def test_new_passcode_signs_everyone_out():
    hub = make_hub()
    c = client(hub)
    c.post("/api/login", json={"passcode": PASSCODE})
    assert c.get("/api/sessions").status_code == 200
    hub.cfg.passcode_hash = "scrypt$changed"
    assert c.get("/api/sessions").status_code == 401


def test_forged_and_expired_cookies_rejected():
    hub = make_hub()
    c = client(hub)
    good = hub.signer.issue()
    issued, nonce, sig = good.split(".")
    for bad in (f"{issued}.{nonce}.AAAA", f"{int(issued) + 5}.{nonce}.{sig}", "garbage", ""):
        c.cookies.set("hub_session", bad)
        assert c.get("/api/sessions").status_code == 401, bad
    old = int(issued) - server.COOKIE_MAX_AGE - 10
    body = f"{old}.{nonce}"
    import hashlib
    import hmac
    sig_old = server._b64(hmac.new(hub.signer._key(), body.encode(), hashlib.sha256).digest())
    c.cookies.set("hub_session", f"{body}.{sig_old}")
    assert c.get("/api/sessions").status_code == 401


def test_hook_needs_secret_and_localhost():
    hub = make_hub()
    body = {"hook_event_name": "Stop", "session_id": "s"}
    local = client(hub)
    assert local.post("/api/hook", json=body).status_code == 403
    assert local.post("/api/hook", json=body, headers={"X-Hub-Secret": "wrong"}).status_code == 403
    assert local.post("/api/hook", json=body, headers=bearer()).status_code == 403  # bearer is not enough
    assert local.post("/api/hook", json=body, headers=hook_headers()).status_code == 200
    # the right secret from anywhere but 127.0.0.1 is refused
    remote = client(hub, host="100.64.0.5")
    assert remote.post("/api/hook", json=body, headers=hook_headers()).status_code == 403
    # ...and so is anything that came through a proxy (tailscale serve connects from 127.0.0.1)
    for h in ({"X-Forwarded-For": "100.64.0.5"}, {"Tailscale-User-Login": "me@example.com"}, {"Forwarded": "for=1.2.3.4"}):
        assert local.post("/api/hook", json=body, headers=hook_headers(**h)).status_code == 403, h


def test_admin_shutdown_is_local_bearer_only():
    hub = make_hub()
    c = client(hub)
    c.post("/api/login", json={"passcode": PASSCODE})
    assert c.post("/api/admin/shutdown", headers={"X-Hub-UI": "1"}).status_code == 403  # cookie is not enough
    assert c.post("/api/admin/shutdown", headers={**bearer(), "X-Forwarded-For": "1.2.3.4"}).status_code == 403
    assert c.post("/api/admin/shutdown", headers=bearer()).status_code == 409  # not under `serve`
    called = []
    hub.request_exit = lambda: called.append(1)
    assert c.post("/api/admin/shutdown", headers=bearer()).status_code == 200
    assert hub.stopping.is_set()


def test_security_headers_present():
    c = client(make_hub())
    r = c.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/api/health").headers["cache-control"] == "no-store"

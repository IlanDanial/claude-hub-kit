"""The connector's only way into the hub: its HTTP API on 127.0.0.1 (the port in the hub's
config.json), authenticated with the api_token from that file (read fresh on every call, so a
rotated token is picked up without a restart). No hub module is imported for data access and
the hub's DuckDB is never opened, so the connector can't collide with the hub or with DuckDB's
file lock."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError


class HubError(ToolError):
    """A user-facing error, returned to the model as an error tool result."""


def _detail(r: httpx.Response) -> str:
    try:
        body = r.json()
        if isinstance(body, dict):
            for k in ("error", "detail"):
                if body.get(k):
                    return str(body[k])[:500]
        return json.dumps(body)[:500]
    except ValueError:
        return (r.text or "").strip()[:500] or r.reason_phrase


class HubAPI:
    def __init__(self, base_url: str, config_path: str | Path, *, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.config_path = Path(config_path)
        self._transport = transport

    def token(self) -> str | None:
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        tok = raw.get("api_token") if isinstance(raw, dict) else None
        return tok if isinstance(tok, str) and tok else None

    async def request(self, method: str, path: str, *, params: dict | None = None, body: Any = None,
                      timeout: float = 30.0, ok_statuses: tuple[int, ...] = ()) -> httpx.Response:
        token = self.token()
        if not token:
            raise HubError("Claude Hub is not set up on the PC (no api_token in its config.json), so the "
                           "connector can't reach it.")
        params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=timeout, trust_env=False,
                                         transport=self._transport) as client:
                r = await client.request(method, path, params=params or None, json=body,
                                         headers={"Authorization": f"Bearer {token}"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise HubError("Claude Hub is not running on the PC right now (nothing answered on its local port). "
                           "Its scheduled task restarts it by itself; try again in a minute.") from None
        except httpx.TimeoutException:
            raise HubError(f"Claude Hub did not answer within {timeout:.0f} s; it may be busy. Try again shortly.") \
                from None
        except httpx.HTTPError as e:
            raise HubError(f"Could not talk to Claude Hub: {type(e).__name__}.") from None
        if r.status_code in ok_statuses:
            return r
        if r.status_code in (401, 403):
            raise HubError("Claude Hub refused the connector's API token (config.json was regenerated?). "
                           "Restart the connector on the PC.")
        if r.status_code == 404:
            d = _detail(r)
            if d == "Not Found":
                raise HubError(f"This hub version has no {method} {path.split('?')[0]} yet (the dispatcher routes "
                               "arrive with the next hub restart).")
            raise HubError(f"Not found: {d}")
        if r.status_code >= 400:
            raise HubError(f"Claude Hub said no (HTTP {r.status_code}): {_detail(r)}")
        return r

    def get_sync(self, path: str, timeout: float = 3.0) -> Any:
        """A blocking GET for start-up (the account list the tool descriptions are worded from).
        The parsed JSON, or None for any failure: the hub down or still starting, no token, an
        older hub without the route. Never raises."""
        token = self.token()
        if not token or self._transport is not None:    # an injected (async) transport: tests
            return None
        try:
            with httpx.Client(base_url=self.base_url, timeout=timeout, trust_env=False) as client:
                r = client.get(path, headers={"Authorization": f"Bearer {token}"})
            return r.json() if r.status_code == 200 and r.content else None
        except (httpx.HTTPError, ValueError):
            return None

    async def json(self, method: str, path: str, **kw) -> Any:
        r = await self.request(method, path, **kw)
        try:
            return r.json() if r.content else {}
        except ValueError:
            raise HubError(f"Claude Hub sent an unreadable answer for {path}.") from None

    async def post_alert(self, kind: str, title: str, detail: str, *, needs_user: bool = True) -> bool:
        """Raise a hub alert (profile 'connector') through POST /api/alerts; returns False when
        the hub can't take it (down, or an older hub without the route)."""
        try:
            r = await self.request("POST", "/api/alerts", body={
                "profile": "connector", "kind": kind, "title": title, "detail": detail, "needs_user": needs_user,
            }, timeout=10.0, ok_statuses=(404, 405, 422))
        except HubError:
            return False
        return r.status_code < 300

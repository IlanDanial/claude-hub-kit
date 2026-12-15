"""Claude Code hook -> Claude Hub forwarder.

Installed as an async command hook (SessionStart, SessionEnd, Notification,
Stop, StopFailure, UserPromptSubmit) in every profile's settings.json by
`python -m hub.setup hooks install`.  It reads the hook JSON from stdin and POSTs
it, unchanged, to http://127.0.0.1:<port>/api/hook with:

    X-Hub-Secret   hook_secret from <data dir>/config.json
    X-Hub-Profile  $CLAUDE_CONFIG_DIR ("" = the standard config folder)
    X-Msg-Socket   $CLAUDE_CODE_MESSAGING_SOCKET (when set)
    X-Msg-Token    $CLAUDE_CODE_MESSAGING_TOKEN  (when set, together with the socket)

The data dir is, in this order: the `--data-dir <folder>` argument (setup adds it
to the hook command when the hub's data dir is not the standard one),
$CLAUDE_HUB_DATA_DIR, then <home>/.claude-hub.  Other arguments are ignored
(`--hub-hook` only marks the command as the hub's, for setup).

Why a command hook and not an `http` hook: verified on Claude Code 2.1.341 that
http hooks (a) never fire for SessionStart and (b) interpolate
CLAUDE_CONFIG_DIR and CLAUDE_CODE_MESSAGING_SOCKET but NOT
CLAUDE_CODE_MESSAGING_TOKEN, which only exists in the env of command hooks.

Rules: stdlib only, 2 s network timeout, prints nothing, ALWAYS exits 0, and
never logs secret values.  If the hub is down the event is simply dropped.
Set CLAUDE_HUB_HOOK_DEBUG=1 to append error types (never values) to
<data dir>/logs/forward.log.
"""

import os
import sys

TIMEOUT_S = 2.0
DEFAULT_PORT = 8787


def _arg(name: str, argv=None) -> str:
    """The value after `name` on the command line ("" when it is not there)."""
    argv = sys.argv[1:] if argv is None else argv
    for i, a in enumerate(argv[:-1]):
        if a == name:
            return argv[i + 1]
    return ""


def _hub_dir() -> str:
    return (_arg("--data-dir") or os.environ.get("CLAUDE_HUB_DATA_DIR") or os.environ.get("CLAUDE_HUB_DIR")
            or os.path.join(os.path.expanduser("~"), ".claude-hub"))


def _debug(msg: str) -> None:
    if os.environ.get("CLAUDE_HUB_HOOK_DEBUG") != "1":
        return
    try:
        d = os.path.join(_hub_dir(), "logs")
        os.makedirs(d, exist_ok=True)
        import time

        with open(os.path.join(d, "forward.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _read_stdin() -> bytes:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return b"{}"
        data = sys.stdin.buffer.read()
        return data if data.strip() else b"{}"
    except Exception:
        return b"{}"


def _load_config() -> dict:
    import json

    path = os.environ.get("CLAUDE_HUB_CONFIG") or os.path.join(_hub_dir(), "config.json")
    with open(path, "r", encoding="utf-8-sig") as f:   # a byte-order mark is fine (PowerShell writes one)
        cfg = json.load(f)
    return cfg if isinstance(cfg, dict) else {}


def _header_safe(value: str) -> str:
    # http.client encodes header values as latin-1; drop anything else rather than crash.
    try:
        value.encode("latin-1")
        return value
    except UnicodeEncodeError:
        return value.encode("latin-1", "replace").decode("latin-1")


def build_headers(cfg: dict, env=None) -> dict:
    env = os.environ if env is None else env
    headers = {
        "Content-Type": "application/json",
        "X-Hub-Secret": str(cfg.get("hook_secret") or ""),
        "X-Hub-Profile": _header_safe(env.get("CLAUDE_CONFIG_DIR", "") or ""),
    }
    sock = env.get("CLAUDE_CODE_MESSAGING_SOCKET") or ""
    token = env.get("CLAUDE_CODE_MESSAGING_TOKEN") or ""
    if sock:
        headers["X-Msg-Socket"] = _header_safe(sock)
        if token:
            headers["X-Msg-Token"] = _header_safe(token)
    return headers


def forward(body: bytes, cfg: dict, env=None) -> int:
    """POST body to the hub. Returns the HTTP status (0 on any failure)."""
    import http.client

    secret = cfg.get("hook_secret")
    if not secret:
        _debug("no hook_secret in config")
        return 0
    port = int(os.environ.get("CLAUDE_HUB_PORT") or cfg.get("port") or DEFAULT_PORT)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_S)
    try:
        conn.request("POST", "/api/hook", body=body, headers=build_headers(cfg, env))
        resp = conn.getresponse()
        resp.read()
        if resp.status >= 300:
            _debug(f"hub answered HTTP {resp.status}")
        return resp.status
    finally:
        conn.close()


def main() -> None:
    try:
        body = _read_stdin()
        forward(body, _load_config())
    except BaseException as e:  # noqa: BLE001 - a hook must never fail
        try:
            _debug(f"forward failed: {type(e).__name__}")
        except BaseException:
            pass


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            sys.stdout.flush()
        except BaseException:
            pass
        os._exit(0)

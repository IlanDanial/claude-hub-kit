"""ops\\stop-hub.ps1 and ops\\start-rc.ps1 -Stop: whom they contact and what they end.

stop-hub.ps1 carries this data folder's API token in its shutdown request, so it first makes sure
that what listens on the port is a Claude Hub (GET /api/health); another program gets no token
and is left alone. A data folder without config.json has no hub: nothing is contacted at all.

start-rc.ps1 -Stop ends every Remote Control server this data folder's supervisor started (found
by the rc-<id>.log in this data folder's logs that its wrapper writes to), also for a profile
that config.json no longer connects or no longer has, and never one of another data folder.

Windows PowerShell 5.1 with a fake home and temp data folders (-HubDir). The "hub" and the
"other program" are small listeners in this test on free ports; the "servers" are stand-ins
(cmd.exe wrappers around ping) that this test starts and always ends. No real hub, no real
Remote Control server and no scheduled task is touched.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OPS = ROOT / "ops"
PS = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
TOKEN = "t" * 32                                  # a fake token, built here
HUB_HEALTH = {"ok": True, "service": "claude-hub", "version": "0.0-test", "uptime_s": 1,
              "login_configured": False, "authenticated": False}

pytestmark = pytest.mark.skipif(sys.platform != "win32" or not PS.is_file(), reason="Windows PowerShell 5.1 is needed")


def run_ps(script: Path, *args, home: Path, timeout: int = 180) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC_"))}
    env["USERPROFILE"] = str(home)
    return subprocess.run([str(PS), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script),
                           *[str(a) for a in args]], capture_output=True, env=env, timeout=timeout, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL)


def write_config(data: Path, **raw) -> None:
    data.mkdir(parents=True, exist_ok=True)
    raw.setdefault("api_token", TOKEN)
    raw.setdefault("hook_secret", "h" * 32)
    (data / "config.json").write_text(json.dumps(raw, indent=2), encoding="utf-8")


def tree(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*")) if folder.exists() else []


class Listener:
    """Something that listens on a free port of this PC and writes down every connection and
    every request. With `health` it answers GET /api/health with that JSON; with `hub` it also
    takes the shutdown request and then stops listening, as a hub does. Everything else: 404."""

    def __init__(self, health=None, hub: bool = False):
        self.health, self.hub = health, hub
        self.connections = 0
        self.requests: list[tuple[str, str, str | None]] = []       # (method, path, Authorization header)
        self._closed = threading.Event()
        me = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def setup(self):
                me.connections += 1
                super().setup()

            def log_message(self, *args):
                pass

            def answer(self, status: int, body: bytes, kind: str = "application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def handle_any(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                me.requests.append((self.command, self.path, self.headers.get("Authorization")))
                if me.health is not None and self.command == "GET" and self.path == "/api/health":
                    self.answer(200, json.dumps(me.health).encode("utf-8"))
                elif me.hub and self.command == "POST" and self.path == "/api/admin/shutdown":
                    self.answer(200, b'{"ok": true}')
                    threading.Thread(target=me.close, daemon=True).start()
                else:
                    self.answer(404, b"nothing here", "text/plain")

            do_GET = do_POST = handle_any

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def listening(self) -> bool:
        with socket.socket() as s:
            s.settimeout(2)
            return s.connect_ex(("127.0.0.1", self.port)) == 0

    def close(self) -> None:
        if not self._closed.is_set():
            self._closed.set()
            self.server.shutdown()
            self.server.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


# ------------------------------------------------------------------------------------- stop-hub.ps1
@pytest.mark.parametrize("health", [None, {"ok": True, "service": "another-service"}, {"status": "up"}],
                         ids=["no-health-route", "another-service", "other-json"])
def test_stop_hub_sends_no_token_to_a_listener_that_is_not_a_hub(home, tmp_path, health):
    data = tmp_path / "data"
    with Listener(health=health) as other:
        write_config(data, port=other.port)
        p = run_ps(OPS / "stop-hub.ps1", "-HubDir", data, home=home)
        assert p.returncode == 0, p.stdout + p.stderr
        assert other.requests == [("GET", "/api/health", None)]            # asked what it is; no token, no shutdown
        assert "127.0.0.1:%d is not a Claude Hub" % other.port in p.stdout
        assert "token was not sent" in p.stdout and "belongs to another program" in p.stdout
        assert "Asked the hub to shut down" not in p.stdout and "Ended" not in p.stdout
        assert other.listening()                                          # and it was left alone
    assert tree(data) == ["config.json"]


def test_stop_hub_asks_a_claude_hub_to_shut_down_with_the_token(home, tmp_path):
    data = tmp_path / "data"
    with Listener(health=HUB_HEALTH, hub=True) as hub:
        write_config(data, port=hub.port)
        p = run_ps(OPS / "stop-hub.ps1", "-HubDir", data, home=home)
        assert p.returncode == 0, p.stdout + p.stderr
        assert hub.requests == [("GET", "/api/health", None), ("POST", "/api/admin/shutdown", "Bearer " + TOKEN)]
        assert "Asked the hub to shut down." in p.stdout and "Claude Hub is stopped." in p.stdout
        assert not hub.listening()
    assert tree(data) == ["config.json"]


@pytest.mark.parametrize("folder_there", [True, False])
def test_stop_hub_without_config_json_contacts_nothing(home, tmp_path, folder_there):
    """No config.json in the data folder: no hub was set up for it, so no port is asked, not the
    one named with -Port either (and so never the standard port, which may be another hub's)."""
    data = tmp_path / "data"
    if folder_there:
        data.mkdir()
        (data / "notes.txt").write_text("a folder that is no hub's\n", encoding="utf-8")
    before = tree(data)
    with Listener(health=HUB_HEALTH, hub=True) as hub:                     # a hub of somebody else
        for extra in ([], ["-DryRun"], ["-IncludeRC"]):
            p = run_ps(OPS / "stop-hub.ps1", "-HubDir", data, "-Port", hub.port, *extra, home=home)
            assert p.returncode == 0, p.stdout + p.stderr
            assert "No config.json in %s" % data in p.stdout.replace("DRY RUN: no config.json", "No config.json")
            assert "nothing to stop" in p.stdout and "127.0.0.1" not in p.stdout
        assert hub.connections == 0 and hub.requests == []
        assert hub.listening()
    assert tree(data) == before


# ------------------------------------------------------------------------------------- start-rc.ps1 -Stop
def stand_in(log: Path) -> subprocess.Popen:
    """What the Remote Control supervisor starts, with ping in place of claude: a cmd.exe wrapper
    whose command line redirects into `log`. It ends by itself after two minutes."""
    log.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen('cmd.exe /d /s /c "ping -n 120 127.0.0.1 >> "%s" 2>&1"' % log,
                            creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)


def end_tree(proc: subprocess.Popen) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        pass


def gone(proc: subprocess.Popen, seconds: float = 15) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.2)
    return proc.poll() is not None


def test_start_rc_stop_ends_what_this_data_folders_supervisor_started(home, tmp_path):
    """Profiles: zz-now is connected to Duet in config.json, zz-former is in it but no longer
    connected, zz-gone is not in it any more. A server of each still runs, and one of zz-gone
    for ANOTHER data folder."""
    data, other = tmp_path / "data", tmp_path / "other-data"
    write_config(data, port=18799, profiles=[
        {"id": "zz-now", "config_dir": str(home / ".claude-now"), "remote_control": True},
        {"id": "zz-former", "config_dir": str(home / ".claude-former"), "remote_control": False}])
    procs = {}
    try:
        for name, log in (("now", data / "logs" / "rc-zz-now.log"), ("former", data / "logs" / "rc-zz-former.log"),
                          ("gone", data / "logs" / "rc-zz-gone.log"), ("elsewhere", other / "logs" / "rc-zz-gone.log")):
            procs[name] = stand_in(log)
        time.sleep(1.0)
        assert all(p.poll() is None for p in procs.values())

        p = run_ps(OPS / "start-rc.ps1", "-Stop", "-DryRun", "-HubDir", data, home=home)
        assert p.returncode == 0, p.stdout + p.stderr
        assert "would stop the Remote Control supervisor of data dir %s" % data in p.stdout
        assert "of: zz-now" in p.stdout and "zz-former, zz-gone" in p.stdout
        assert all(q.poll() is None for q in procs.values())               # a dry run ends nothing

        # named profiles only: as before, nothing else is ended
        p = run_ps(OPS / "start-rc.ps1", "-Stop", "-Profiles", "zz-now", "-HubDir", data, home=home)
        assert p.returncode == 0, p.stdout + p.stderr
        assert "[zz-now] stopped" in p.stdout and "zz-former" not in p.stdout and "zz-gone" not in p.stdout
        assert gone(procs["now"]) and all(procs[n].poll() is None for n in ("former", "gone", "elsewhere"))

        p = run_ps(OPS / "start-rc.ps1", "-Stop", "-HubDir", data, home=home)
        assert p.returncode == 0, p.stdout + p.stderr
        lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        assert lines[0] == "[zz-now] was not running"
        assert lines[1].startswith("[zz-former] stopped (") and lines[2].startswith("[zz-gone] stopped (")
        assert "config.json no longer" in lines[1] and len(lines) == 3
        assert gone(procs["former"]) and gone(procs["gone"])
        assert procs["elsewhere"].poll() is None                           # another data folder's: never touched

        p = run_ps(OPS / "start-rc.ps1", "-Stop", "-HubDir", data, home=home)   # again: nothing left
        assert p.returncode == 0 and [ln.strip() for ln in p.stdout.splitlines() if ln.strip()] == ["[zz-now] was not running"]
        assert procs["elsewhere"].poll() is None
    finally:
        for proc in procs.values():
            end_tree(proc)

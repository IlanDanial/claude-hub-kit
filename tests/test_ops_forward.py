"""hooks/forward.py: forwards the hook JSON with the right headers, finds the right data dir,
and never fails. Every hub here is a small recorder on a free port; every config is in tmp_path."""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hub import setup

ROOT = Path(__file__).resolve().parents[1]
FORWARD = ROOT / "hooks" / "forward.py"
_spec = importlib.util.spec_from_file_location("forward", FORWARD)
fwd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fwd)

TEAM_DIR = r"C:\Users\alex\.claude-team"


class Recorder:
    def __init__(self, status=200, delay=0.0):
        self.status, self.delay, self.hits = status, delay, []
        rec = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                rec.hits.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if rec.delay:
                    time.sleep(rec.delay)
                self.send_response(rec.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = Recorder()
    yield s
    s.close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_config(folder: Path, port, secret="s3cret", bom=False):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / "config.json"
    text = json.dumps({"hook_secret": secret, "port": port, "api_token": "x" * 20})
    p.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return p


def clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC"))}
    env.update(extra or {})
    return env


def run_forward(tmp_path, cfg_path, stdin=b'{"hook_event_name":"Stop","session_id":"abc"}', extra_env=None,
                timeout=10, args=()):
    env = clean_env({"CLAUDE_HUB_CONFIG": str(cfg_path), "CLAUDE_HUB_DIR": str(tmp_path)})
    env.update(extra_env or {})
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, str(FORWARD), *args], input=stdin, capture_output=True, env=env,
                       timeout=timeout)
    return p, time.monotonic() - t0


def test_build_headers_token_only_with_socket():
    cfg = {"hook_secret": "s"}
    h = fwd.build_headers(cfg, {})
    assert h["X-Hub-Secret"] == "s" and h["X-Hub-Profile"] == ""
    assert "X-Msg-Socket" not in h and "X-Msg-Token" not in h
    h = fwd.build_headers(cfg, {"CLAUDE_CODE_MESSAGING_TOKEN": "t"})
    assert "X-Msg-Token" not in h
    h = fwd.build_headers(cfg, {"CLAUDE_CONFIG_DIR": TEAM_DIR,
                                "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\LOCAL\cc-msg-ab",
                                "CLAUDE_CODE_MESSAGING_TOKEN": "t"})
    assert h["X-Hub-Profile"] == TEAM_DIR
    assert h["X-Msg-Socket"] == r"\\.\pipe\LOCAL\cc-msg-ab" and h["X-Msg-Token"] == "t"


def test_forwards_body_and_headers(tmp_path, server):
    cfg = make_config(tmp_path, server.port)
    body = b'{"hook_event_name":"SessionStart","session_id":"s1","source":"startup"}'
    p, _ = run_forward(tmp_path, cfg, stdin=body, extra_env={
        "CLAUDE_CONFIG_DIR": TEAM_DIR,
        "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\LOCAL\cc-msg-01",
        "CLAUDE_CODE_MESSAGING_TOKEN": "tok"})
    assert p.returncode == 0 and p.stdout == b""
    assert len(server.hits) == 1
    hit = server.hits[0]
    assert hit["path"] == "/api/hook" and hit["body"] == body
    assert hit["headers"]["X-Hub-Secret"] == "s3cret"
    assert hit["headers"]["X-Hub-Profile"] == TEAM_DIR
    assert hit["headers"]["X-Msg-Socket"] == r"\\.\pipe\LOCAL\cc-msg-01"
    assert hit["headers"]["X-Msg-Token"] == "tok"


def test_default_profile_sends_empty_profile(tmp_path, server):
    p, _ = run_forward(tmp_path, make_config(tmp_path, server.port))
    assert p.returncode == 0
    assert server.hits[0]["headers"].get("X-Hub-Profile", "") == ""


def test_data_dir_argument_wins(tmp_path, server):
    """setup adds `--data-dir X` to the hook command when the data dir is not the standard one;
    it beats CLAUDE_HUB_DATA_DIR (another hub's) and the standard folder."""
    mine = tmp_path / "mine"
    make_config(mine, server.port, secret="mine")
    decoy = Recorder()
    try:
        make_config(tmp_path / "other", decoy.port, secret="other")
        env = clean_env({"CLAUDE_HUB_DATA_DIR": str(tmp_path / "other"), "USERPROFILE": str(tmp_path / "home")})
        p = subprocess.run([sys.executable, str(FORWARD), "--hub-hook", "--data-dir", str(mine)],
                           input=b"{}", capture_output=True, env=env, timeout=10)
        assert p.returncode == 0 and p.stdout == b""
        assert len(server.hits) == 1 and server.hits[0]["headers"]["X-Hub-Secret"] == "mine"
        assert decoy.hits == []
    finally:
        decoy.close()


def test_hub_dir_order_without_argument(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["forward.py", "--hub-hook"])
    monkeypatch.setenv("CLAUDE_HUB_DATA_DIR", str(tmp_path / "a"))
    assert fwd._hub_dir() == str(tmp_path / "a")
    monkeypatch.setattr(sys, "argv", ["forward.py", "--hub-hook", "--data-dir", str(tmp_path / "b")])
    assert fwd._hub_dir() == str(tmp_path / "b")


def test_config_with_byte_order_mark(tmp_path, server):
    """A config.json saved by Windows PowerShell starts with a BOM; the forwarder reads it."""
    p, _ = run_forward(tmp_path, make_config(tmp_path, server.port, bom=True))
    assert p.returncode == 0 and len(server.hits) == 1


def test_the_hook_command_setup_writes_reaches_the_hub(tmp_path, server):
    """The exact words hub.setup puts into settings.json (with this interpreter instead of the
    .venv's pythonw) deliver an event to the hub of that data dir."""
    data = tmp_path / "data"
    make_config(data, server.port, secret="from-setup")
    ctx = setup.Ctx(home=tmp_path / "home", data_dir=data)
    argv = setup.hook_argv(ctx)
    assert argv[1].endswith("hooks/forward.py") and setup.HOOK_MARK in argv
    assert argv[argv.index("--data-dir") + 1] == str(data).replace("\\", "/")
    hook = setup.hub_hook(argv)
    assert hook["async"] is True and hook["timeout"] == setup.HOOK_TIMEOUT_S
    words = [hook["command"]] + hook["args"] if "args" in hook else hook["command"].split(" ")
    words[0] = sys.executable
    p = subprocess.run(words, input=b'{"hook_event_name":"Stop"}', capture_output=True,
                       env=clean_env({"USERPROFILE": str(tmp_path / "home")}), timeout=10)
    assert p.returncode == 0 and p.stdout == b""
    assert len(server.hits) == 1 and server.hits[0]["headers"]["X-Hub-Secret"] == "from-setup"


def test_hub_down_exits_zero_fast(tmp_path):
    p, dt = run_forward(tmp_path, make_config(tmp_path, free_port()))
    assert p.returncode == 0 and p.stdout == b"" and dt < 5


def test_missing_config_exits_zero(tmp_path):
    p, _ = run_forward(tmp_path, tmp_path / "nope.json")
    assert p.returncode == 0 and p.stdout == b""


def test_garbage_config_and_stdin_exit_zero(tmp_path, server):
    cfg = tmp_path / "config.json"
    cfg.write_text("{{{", encoding="utf-8")
    p, _ = run_forward(tmp_path, cfg, stdin=b"\x00\xff not json")
    assert p.returncode == 0 and server.hits == []
    p, _ = run_forward(tmp_path, make_config(tmp_path, server.port), stdin=b"")
    assert p.returncode == 0 and server.hits[-1]["body"] == b"{}"


def test_http_error_exits_zero(tmp_path):
    s = Recorder(status=500)
    try:
        p, _ = run_forward(tmp_path, make_config(tmp_path, s.port))
        assert p.returncode == 0 and len(s.hits) == 1
    finally:
        s.close()


def test_slow_hub_times_out_within_budget(tmp_path):
    s = Recorder(delay=6)
    try:
        p, dt = run_forward(tmp_path, make_config(tmp_path, s.port), timeout=15)
        assert p.returncode == 0
        assert dt < fwd.TIMEOUT_S + 2.5  # well inside the hook's own 3 s kill + slack for startup
    finally:
        s.close()


def test_no_secret_means_no_request(tmp_path, server):
    p, _ = run_forward(tmp_path, make_config(tmp_path, server.port, secret=""))
    assert p.returncode == 0 and server.hits == []


def test_debug_log_never_contains_secrets(tmp_path):
    secret = "S" + "UPERSECRET" + "x" * 8
    token = "T" + "OKENVALUE" + "y" * 8
    cfg = make_config(tmp_path, free_port(), secret=secret)
    p, _ = run_forward(tmp_path, cfg, extra_env={"CLAUDE_HUB_HOOK_DEBUG": "1",
                                                 "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\x",
                                                 "CLAUDE_CODE_MESSAGING_TOKEN": token})
    assert p.returncode == 0
    log = (tmp_path / "logs" / "forward.log").read_text(encoding="utf-8")
    assert "forward failed" in log
    assert secret not in log and token not in log

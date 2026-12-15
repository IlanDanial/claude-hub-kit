"""CLI: client commands say "hub not running"; ingest refuses while the server owns the DB."""
from __future__ import annotations

import socket

from test_server_fakes import make_cfg

from hub import cli


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_client_commands_report_hub_not_running(monkeypatch, capsys):
    cfg = make_cfg()
    cfg.port = _free_port()
    monkeypatch.setattr(cli, "_cfg", lambda: cfg)
    for argv in (["status"], ["sessions"], ["alerts", "--since", "1h"], ["digest", "--since", "1h"],
                 ["search", "foo"], ["send", "team", "abc", "hi"], ["stop"]):
        assert cli.main(argv) == cli.EXIT_DOWN, argv
        assert capsys.readouterr().out.strip() == "hub not running"


def test_ingest_refuses_while_server_runs(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_cfg", make_cfg)
    monkeypatch.setattr(cli, "is_running", lambda cfg, port=None: True)
    assert cli.main(["ingest", "--once", "--max-seconds", "5"]) == 1
    assert "refusing" in capsys.readouterr().out


def test_serve_refuses_second_instance(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_cfg", make_cfg)
    monkeypatch.setattr(cli, "is_running", lambda cfg, port=None: True)
    assert cli.main(["serve", "--port", "8788"]) == 1
    assert "already running" in capsys.readouterr().out


def test_passcode_mismatch_changes_nothing(monkeypatch, capsys):
    answers = iter(["secret-1", "secret-2"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    import hub.config as config
    called = []
    monkeypatch.setattr(config, "set_passcode", lambda pw: called.append(pw))
    assert cli.main(["passcode"]) == 1
    assert called == [] and "do not match" in capsys.readouterr().out

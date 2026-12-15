"""ops/install_hooks.py: a short way to run `python -m hub.setup hooks`.

The wrapper only turns its own words into hub.setup's; what hooks setup writes, and how it puts
a settings file back, is hub.setup's job (tests/test_setup.py and tests/test_ops_forward.py).
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("install_hooks", ROOT / "ops" / "install_hooks.py")
ih = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ih)


@pytest.fixture
def seen(monkeypatch):
    calls = []
    monkeypatch.setattr(ih.setup, "main", lambda argv=None: calls.append(list(argv)) or 0)
    return calls


@pytest.mark.parametrize("argv, want", [
    ([], ["hooks", "install"]),
    (["--dry-run"], ["hooks", "install", "--dry-run"]),
    (["--uninstall"], ["hooks", "uninstall"]),
    (["--uninstall", "--dry-run", "--diff"], ["hooks", "uninstall", "--dry-run", "--diff"]),
    (["--settings", r"C:\Users\alex\x.json", "--profiles", "team"],
     ["hooks", "install", "--settings", r"C:\Users\alex\x.json", "--profiles", "team"]),
    (["--home", r"C:\Users\alex", "--data-dir", r"C:\Users\alex\hub-data"],
     ["hooks", "install", "--home", r"C:\Users\alex", "--data-dir", r"C:\Users\alex\hub-data"]),
])
def test_words_are_passed_to_hub_setup(seen, argv, want):
    assert ih.main(argv) == 0
    assert seen == [want]


def test_exit_code_is_hub_setups(monkeypatch):
    monkeypatch.setattr(ih.setup, "main", lambda argv=None: 2)
    assert ih.main([]) == 2


def test_runs_as_a_script_from_any_folder(tmp_path):
    env = {k: v for k, v in __import__("os").environ.items() if k.upper() != "PYTHONPATH"}
    p = subprocess.run([sys.executable, str(ROOT / "ops" / "install_hooks.py"), "--help"], cwd=str(tmp_path),
                       capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0
    assert "install" in p.stdout and "uninstall" in p.stdout and "--dry-run" in p.stdout

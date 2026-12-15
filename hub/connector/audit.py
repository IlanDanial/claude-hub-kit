"""Audit log: one JSON object per line in <hub data dir>\\logs\\connector.jsonl
(rotated to connector.jsonl.1 at 10 MB).

Every tool call (grant id, tool, an argument summary, the result, the client IP, duration),
every OAuth event (registration, passcode success/failure, lockout, token issue/refresh/
revoke) and every refused request from outside Anthropic's ranges. Never a token, code,
passcode or secret: argument values are summarised and scrubbed.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_BYTES = 10 * 1024 * 1024
_SECRET_KEYS = re.compile(r"(token|secret|passcode|password|authorization|api[_-]?key|cookie|code_verifier)", re.I)
_SECRET_TEXT = [
    (re.compile(r"\bhubc_(?:at|rt|code)_[A-Za-z0-9_\-]{8,}"), "hubc_***"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"), "sk-ant-***"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{8,}=*"), "Bearer ***"),
    (re.compile(r"(?i)\b(gh[pousr]_[A-Za-z0-9]{20,})"), "gh_***"),
]


def scrub_text(s: str) -> str:
    for rx, rep in _SECRET_TEXT:
        s = rx.sub(rep, s)
    return s


def summarize(value: Any, max_str: int = 160, depth: int = 0) -> Any:
    """A loggable summary of tool arguments: long strings cut (with their length), secret-looking
    keys masked, secret-looking substrings scrubbed."""
    if depth > 3:
        return "…"
    if isinstance(value, dict):
        return {str(k): ("***" if _SECRET_KEYS.search(str(k)) else summarize(v, max_str, depth + 1))
                for k, v in list(value.items())[:30]}
    if isinstance(value, (list, tuple)):
        out = [summarize(v, max_str, depth + 1) for v in list(value)[:20]]
        if len(value) > 20:
            out.append(f"… +{len(value) - 20}")
        return out
    if isinstance(value, str):
        s = scrub_text(value)
        return s if len(s) <= max_str else s[:max_str] + f"… ({len(s)} chars)"
    return value


class Audit:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> dict:
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
               "event": event}
        rec.update({k: v for k, v in fields.items() if v is not None})
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with self._lock:
            try:
                if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
                    self.path.replace(self.path.with_name(self.path.name + ".1"))
            except OSError:
                pass
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return rec

    def tail(self, n: int = 50, event: str | None = None) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for ln in reversed(lines):
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if event is None or rec.get("event") == event:
                out.append(rec)
                if len(out) >= n:
                    break
        return list(reversed(out))


def now_s() -> float:
    return time.time()

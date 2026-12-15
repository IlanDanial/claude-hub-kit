"""How many more Claude sessions fit on this PC right now, based on live free RAM.

There is no fixed cap anywhere in the hub; this is the recommendation instead. It measures
what Claude sessions on this machine actually use (not a guess), keeps a safety reserve
for Windows and other apps, and divides what is left.

    python -m hub.capacity          # human summary
    python -m hub.capacity --json   # machine-readable
"""
from __future__ import annotations

import ctypes
import json
import math
import subprocess
import sys
import time
from ctypes import wintypes

GB = 1024 ** 3
MB = 1024 ** 2

# Fallback per-session cost when no session is running to measure.
DEFAULT_SESSION_BYTES = 250 * MB
# Never plan to use the last slice of RAM: max(3 GB, 10% of total).
MIN_RESERVE_BYTES = 3 * GB
RESERVE_FRACTION = 0.10

_cache: tuple[float, dict] | None = None
_CACHE_SECONDS = 30


class _MemStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def memory() -> dict:
    """Total and available physical RAM, plus available commit (RAM + page file)."""
    st = _MemStatus()
    st.dwLength = ctypes.sizeof(_MemStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        raise OSError("GlobalMemoryStatusEx failed")
    return {
        "total": st.ullTotalPhys,
        "available": st.ullAvailPhys,
        "commit_available": st.ullAvailPageFile,
        "load_pct": st.dwMemoryLoad,
    }


_PS = (
    "Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | ForEach-Object { "
    "$p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; if ($p) { "
    "[pscustomobject]@{ pid = $_.ProcessId; ws = $p.WorkingSet64; cmd = $_.CommandLine } } } "
    "| ConvertTo-Json -Compress"
)


def _kind(cmd: str) -> str:
    c = (cmd or "").lower()
    if "windowsapps" in c:
        return "desktop-app"
    if "remote-control" in c:
        return "rc-server"
    if " daemon " in c or "--bg-pty-host" in c:
        return "daemon"
    return "session"


def claude_processes() -> list[dict]:
    """Every claude.exe with its working set and kind (session, rc-server, daemon, desktop-app)."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _PS],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return []
    if not out:
        return []
    rows = json.loads(out)
    if isinstance(rows, dict):
        rows = [rows]
    return [{"pid": r["pid"], "bytes": int(r["ws"] or 0), "kind": _kind(r.get("cmd") or "")} for r in rows]


def _p75(values: list[int]) -> int:
    s = sorted(values)
    return s[min(len(s) - 1, math.ceil(0.75 * len(s)) - 1)]


def recommend(use_cache: bool = True) -> dict:
    """Live recommendation for how many more Claude sessions to start.

    per_session uses the 75th percentile of running sessions' working sets, because
    sessions grow as their context grows, so the median under-plans.
    """
    global _cache
    now = time.monotonic()
    if use_cache and _cache and now - _cache[0] < _CACHE_SECONDS:
        return _cache[1]

    mem = memory()
    procs = claude_processes()
    sessions = [p["bytes"] for p in procs if p["kind"] == "session" and p["bytes"] > 50 * MB]
    per_session = max(_p75(sessions), 150 * MB) if sessions else DEFAULT_SESSION_BYTES
    reserve = max(MIN_RESERVE_BYTES, int(mem["total"] * RESERVE_FRACTION))
    spare = mem["available"] - reserve
    more = max(0, spare // per_session)

    if spare <= 0:
        level = "critical"
        advice = "Below the safety reserve: don't start sessions; close idle ones."
    elif more < 3:
        level = "tight"
        advice = f"Room for about {more} more; consider closing idle sessions first."
    else:
        level = "ok"
        advice = f"Room for about {more} more sessions."

    by_kind: dict[str, dict] = {}
    for p in procs:
        k = by_kind.setdefault(p["kind"], {"count": 0, "bytes": 0})
        k["count"] += 1
        k["bytes"] += p["bytes"]

    result = {
        "level": level,
        "recommended_additional_sessions": int(more),
        "advice": advice,
        "available_gb": round(mem["available"] / GB, 1),
        "total_gb": round(mem["total"] / GB, 1),
        "reserve_gb": round(reserve / GB, 1),
        "per_session_mb": int(per_session / MB),
        "measured_from_sessions": len(sessions),
        "running_sessions": len(sessions),
        "claude_processes": {k: {"count": v["count"], "mb": int(v["bytes"] / MB)} for k, v in by_kind.items()},
    }
    _cache = (now, result)
    return result


def summary(r: dict | None = None) -> str:
    r = r or recommend()
    procs = ", ".join(f"{k} {v['count']} ({v['mb']} MB)" for k, v in sorted(r["claude_processes"].items()))
    return (
        f"[{r['level']}] {r['advice']}\n"
        f"Free RAM {r['available_gb']} GB of {r['total_gb']} GB; reserve {r['reserve_gb']} GB; "
        f"~{r['per_session_mb']} MB per session (p75 of {r['measured_from_sessions']} running).\n"
        f"Claude processes: {procs or 'none'}"
    )


if __name__ == "__main__":
    rec = recommend(use_cache=False)
    print(json.dumps(rec, indent=2) if "--json" in sys.argv else summary(rec))

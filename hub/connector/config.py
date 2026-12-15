"""Connector configuration: <hub data dir>\\connector.json (the data dir is <home>\\.claude-hub
unless CLAUDE_HUB_DATA_DIR says otherwise).

Created with the defaults below on first `serve` (never overwritten afterwards; edit it and
restart the connector). CLAUDE_HUB_CONNECTOR_CONFIG points at another file (tests, the local
verification run).

Two things are never assumed in code:

* `public_url`, the https address claude.ai reaches this connector at. There is no default
  host name: when the file is first created it is filled in from `tailscale status --json`
  (this PC's own tailnet name, https on port 443), and left empty if Tailscale can't be asked.
  The connector refuses to start with an empty `public_url`.
* The accounts it may dispatch to. They come from the hub (`GET /api/profiles`: the profiles
  with dispatch=true in the hub's config.json). `dispatch_profiles` here can only narrow that
  list (null, the default, means every account the hub allows).

The connector's own state never goes in the hub's files: SQLite `connector.db` and the audit
log `logs\\connector.jsonl`. The hub's config.json is only READ, for the API token and port
(hub_config_path) and for the passcode hash (passcode_config_path, the same file by default).
"""
from __future__ import annotations

import ipaddress
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def home() -> Path:
    """The user's home folder (USERPROFILE), read on every call."""
    return Path(os.environ.get("USERPROFILE") or Path.home())


def data_dir() -> Path:
    """The hub's data dir: CLAUDE_HUB_DATA_DIR, else <home>\\.claude-hub (as hub/config.py)."""
    return Path(os.environ.get("CLAUDE_HUB_DATA_DIR") or (home() / ".claude-hub"))


_data_dir = data_dir        # (functions below take a `data_dir` argument of their own)
HOME = home()               # as they were at import; prefer the functions
DATA_DIR = data_dir()
CONFIG_NAME = "connector.json"
DEFAULT_HUB_PORT = 8787     # the hub's default port, used only when its config.json can't be read

# Anthropic's published OUTBOUND ranges (what claude.ai connectors connect from), verified on
# 2026-12-11 at https://platform.claude.com/docs/en/api/ip-addresses#outbound-ip-addresses.
ANTHROPIC_OUTBOUND_RANGES = ["160.79.104.0/21", "153.61.208.0/20"]
IP_RANGES_SOURCE = "https://platform.claude.com/docs/en/api/ip-addresses (outbound, verified 2026-12-11)"
# The hosted Claude apps' OAuth callback (claude.ai web, Desktop, mobile, Cowork).
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
# claude.ai only connects to MCP servers on port 443 (support.claude.com article 11175166), so
# the public URL is https://<this PC's tailnet name> with no port (Tailscale Funnel on 443).
DEFAULT_PORT = 8790

DEFAULTS: dict = {
    "host": "127.0.0.1",
    "port": DEFAULT_PORT,
    "public_url": "",                     # required to serve; detected from Tailscale on first run
    "hub_url": None,                      # null: http://127.0.0.1:<port from the hub's config.json>
    "hub_config_path": None,              # null: <data dir>\config.json (api_token, port)
    "passcode_config_path": None,         # null: same as hub_config_path (passcode_hash)
    "db_path": None,                      # null: <data dir>\connector.db
    "audit_log": None,                    # null: <data dir>\logs\connector.jsonl
    "allowed_ip_ranges": ANTHROPIC_OUTBOUND_RANGES,
    "allowed_ip_ranges_source": IP_RANGES_SOURCE,
    "allow_loopback": True,               # direct local callers (no X-Forwarded-For) pass the filter
    "trusted_proxies": ["127.0.0.1", "::1"],   # tailscaled: its X-Forwarded-For is the real client
    "extra_allowed_hosts": [],
    "redirect_uris": [CLAUDE_CALLBACK],
    "dispatch_profiles": None,            # null: every account the hub dispatches to; a list narrows it
    "tokens": {
        "access_ttl_s": 3600,
        "refresh_ttl_days": 30,           # sliding: every refresh starts a new period
        "grant_max_days": 180,            # then the user signs in again
        "auth_code_ttl_s": 300,
        "pending_ttl_s": 900,             # how long the passcode form stays valid
        "refresh_reuse_grace_s": 120,     # a retried refresh within this window is not theft
    },
    "rate_limits": {
        "calls_per_minute": 60,           # tool calls per grant
        "dispatches_per_hour": 20,        # hub_dispatch calls per grant
        "authorize_per_minute_per_ip": 30,
        "registrations_per_hour": 30,
        "max_clients": 200,
    },
    "lockout": {
        "per_ip_failures": 5, "per_ip_window_s": 900, "per_ip_lock_s": 900,
        "global_failures": 10, "global_window_s": 3600, "global_lock_s": 3600,
    },
    "refused_alert_interval_s": 3600,     # at most one "refused IPs" summary alert per interval
}


def _canon_url(url: str) -> str:
    """Lowercase scheme and host, no default port, no trailing slash, no query/fragment."""
    p = urlsplit(str(url).strip())
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"public_url must be an http(s) URL, got {url!r}")
    host = p.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = p.port
    if port and not ((p.scheme == "https" and port == 443) or (p.scheme == "http" and port == 80)):
        host = f"{host}:{port}"
    path = p.path.rstrip("/")
    return f"{p.scheme.lower()}://{host}{path}"


class ConnectorConfigError(ValueError):
    """connector.json lacks something the connector can't run without."""


def tailscale_exe() -> str | None:
    import shutil
    found = shutil.which("tailscale.exe") or shutil.which("tailscale")
    if found:
        return found
    cand = Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Tailscale" / "tailscale.exe"
    return str(cand) if cand.is_file() else None


def detect_public_url(timeout: float = 8.0) -> str:
    """https://<this PC's tailnet DNS name>, asked from `tailscale status --json` (Self.DNSName),
    or "" when Tailscale isn't installed, isn't signed in or doesn't answer. Nothing is cached
    and no host name is ever assumed."""
    import subprocess
    exe = tailscale_exe()
    if not exe:
        return ""
    try:
        res = subprocess.run([exe, "status", "--json"], capture_output=True, timeout=timeout,
                             stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    name = str(((data or {}).get("Self") or {}).get("DNSName") or "").strip().rstrip(".").lower()
    if not name or "." not in name or any(c.isspace() or c in "/:@" for c in name):
        return ""
    return "https://" + name


def _merge(defaults: dict, raw: dict) -> dict:
    out = dict(defaults)
    for k, v in (raw or {}).items():
        if isinstance(defaults.get(k), dict) and isinstance(v, dict):
            out[k] = {**defaults[k], **v}
        elif k in defaults:
            out[k] = v
    return out


@dataclass
class ConnectorConfig:
    data_dir: Path = field(default_factory=_data_dir)
    path: Path | None = None
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    public_url: str = ""
    hub_url: str | None = None
    hub_config_path: Path | None = None       # None: <data_dir>\config.json (set in __post_init__)
    passcode_config_path: Path | None = None  # None: the same file as hub_config_path
    db_path: Path | None = None               # None: <data_dir>\connector.db
    audit_log: Path | None = None             # None: <data_dir>\logs\connector.jsonl
    allowed_ip_ranges: list[str] = field(default_factory=lambda: list(ANTHROPIC_OUTBOUND_RANGES))
    allow_loopback: bool = True
    trusted_proxies: list[str] = field(default_factory=lambda: ["127.0.0.1", "::1"])
    extra_allowed_hosts: list[str] = field(default_factory=list)
    redirect_uris: list[str] = field(default_factory=lambda: [CLAUDE_CALLBACK])
    dispatch_profiles: list[str] | None = None    # None: all the hub allows; a list narrows it
    access_ttl_s: int = 3600
    refresh_ttl_days: float = 30
    grant_max_days: float = 180
    auth_code_ttl_s: int = 300
    pending_ttl_s: int = 900
    refresh_reuse_grace_s: int = 120
    calls_per_minute: int = 60
    dispatches_per_hour: int = 20
    authorize_per_minute_per_ip: int = 30
    registrations_per_hour: int = 30
    max_clients: int = 200
    per_ip_failures: int = 5
    per_ip_window_s: int = 900
    per_ip_lock_s: int = 900
    global_failures: int = 10
    global_window_s: int = 3600
    global_lock_s: int = 3600
    refused_alert_interval_s: int = 3600

    def __post_init__(self):
        self.data_dir = Path(self.data_dir)
        self.hub_config_path = Path(self.hub_config_path) if self.hub_config_path else self.data_dir / "config.json"
        self.passcode_config_path = (Path(self.passcode_config_path) if self.passcode_config_path
                                     else self.hub_config_path)
        self.db_path = Path(self.db_path) if self.db_path else self.data_dir / "connector.db"
        self.audit_log = Path(self.audit_log) if self.audit_log else self.data_dir / "logs" / "connector.jsonl"
        self.public_url = _canon_url(self.public_url) if str(self.public_url or "").strip() else ""
        self.networks = [ipaddress.ip_network(r, strict=False) for r in self.allowed_ip_ranges]

    def require_public_url(self) -> str:
        """The public URL, or ConnectorConfigError saying how to set it."""
        if not self.public_url:
            raise ConnectorConfigError(
                "public_url is not set in %s. Set it to the https address claude.ai will use for this PC "
                "(with Tailscale Funnel: https://<this PC's tailnet name>, as `tailscale status` shows it; "
                "no port, claude.ai only connects on 443), then start the connector again."
                % (self.path or "connector.json"))
        return self.public_url

    def may_dispatch(self, hub_ids: list[str]) -> list[str]:
        """The hub's dispatchable accounts, narrowed by this file's `dispatch_profiles` (if any)."""
        if self.dispatch_profiles is None:
            return list(hub_ids)
        return [i for i in hub_ids if i in self.dispatch_profiles]

    # ---- derived URLs
    @property
    def issuer(self) -> str:
        return self.public_url

    @property
    def resource_url(self) -> str:
        return self.public_url + "/mcp"

    @property
    def public_hostport(self) -> str:
        return self.public_url.split("://", 1)[1].split("/", 1)[0] if self.public_url else ""

    def allowed_hosts(self) -> set[str]:
        """Host header values accepted (DNS-rebinding guard): the public name and loopback."""
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}"}
        if self.public_url:
            hp = self.public_hostport.lower()
            hosts.add(hp)
            name = urlsplit(self.public_url).hostname or ""
            scheme_port = 443 if self.public_url.startswith("https://") else 80
            if ":" not in hp.rsplit("]", 1)[-1]:
                hosts.add(f"{name}:{scheme_port}")
        hosts.update(h.lower() for h in self.extra_allowed_hosts)
        return hosts

    def hub_base_url(self) -> str:
        if self.hub_url:
            return self.hub_url.rstrip("/")
        port = DEFAULT_HUB_PORT
        try:
            raw = json.loads(Path(self.hub_config_path).read_text(encoding="utf-8-sig"))
            if isinstance(raw.get("port"), int):
                port = raw["port"]
        except (OSError, ValueError):
            pass
        return f"http://127.0.0.1:{port}"

    def to_json(self) -> dict:
        return {
            "host": self.host, "port": self.port, "public_url": self.public_url, "hub_url": self.hub_url,
            "hub_config_path": str(self.hub_config_path), "passcode_config_path": str(self.passcode_config_path),
            "db_path": str(self.db_path), "audit_log": str(self.audit_log),
            "allowed_ip_ranges": self.allowed_ip_ranges, "allowed_ip_ranges_source": IP_RANGES_SOURCE,
            "allow_loopback": self.allow_loopback, "trusted_proxies": self.trusted_proxies,
            "extra_allowed_hosts": self.extra_allowed_hosts, "redirect_uris": self.redirect_uris,
            "dispatch_profiles": self.dispatch_profiles,
            "tokens": {"access_ttl_s": self.access_ttl_s, "refresh_ttl_days": self.refresh_ttl_days,
                       "grant_max_days": self.grant_max_days, "auth_code_ttl_s": self.auth_code_ttl_s,
                       "pending_ttl_s": self.pending_ttl_s, "refresh_reuse_grace_s": self.refresh_reuse_grace_s},
            "rate_limits": {"calls_per_minute": self.calls_per_minute,
                            "dispatches_per_hour": self.dispatches_per_hour,
                            "authorize_per_minute_per_ip": self.authorize_per_minute_per_ip,
                            "registrations_per_hour": self.registrations_per_hour,
                            "max_clients": self.max_clients},
            "lockout": {"per_ip_failures": self.per_ip_failures, "per_ip_window_s": self.per_ip_window_s,
                        "per_ip_lock_s": self.per_ip_lock_s, "global_failures": self.global_failures,
                        "global_window_s": self.global_window_s, "global_lock_s": self.global_lock_s},
            "refused_alert_interval_s": self.refused_alert_interval_s,
        }


def default_path() -> Path:
    env = os.environ.get("CLAUDE_HUB_CONNECTOR_CONFIG")
    return Path(env) if env else data_dir() / CONFIG_NAME


def _id_list(value) -> list[str] | None:
    """`dispatch_profiles` from the file: null/missing -> None (no narrowing); else a list of ids."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    return [str(x).strip().lower() for x in value if str(x).strip()] if isinstance(value, (list, tuple)) else None


def from_dict(raw: dict, *, data_dir: Path | None = None, path: Path | None = None) -> ConnectorConfig:
    d = _merge(DEFAULTS, raw)
    root = Path(data_dir) if data_dir else _data_dir()
    hub_cfg = Path(d["hub_config_path"]) if d.get("hub_config_path") else root / "config.json"
    t, rl, lo = d["tokens"], d["rate_limits"], d["lockout"]
    return ConnectorConfig(
        data_dir=root, path=path, host=str(d["host"]), port=int(d["port"]),
        public_url=str(d.get("public_url") or ""),
        hub_url=d.get("hub_url") or None, hub_config_path=hub_cfg,
        passcode_config_path=Path(d["passcode_config_path"]) if d.get("passcode_config_path") else hub_cfg,
        db_path=Path(d["db_path"]) if d.get("db_path") else root / "connector.db",
        audit_log=Path(d["audit_log"]) if d.get("audit_log") else root / "logs" / "connector.jsonl",
        allowed_ip_ranges=[str(x) for x in d["allowed_ip_ranges"]], allow_loopback=bool(d["allow_loopback"]),
        trusted_proxies=[str(x) for x in d["trusted_proxies"]],
        extra_allowed_hosts=[str(x) for x in d["extra_allowed_hosts"]],
        redirect_uris=[str(x) for x in d["redirect_uris"]],
        dispatch_profiles=_id_list(d.get("dispatch_profiles")),
        access_ttl_s=int(t["access_ttl_s"]), refresh_ttl_days=float(t["refresh_ttl_days"]),
        grant_max_days=float(t["grant_max_days"]), auth_code_ttl_s=int(t["auth_code_ttl_s"]),
        pending_ttl_s=int(t["pending_ttl_s"]), refresh_reuse_grace_s=int(t["refresh_reuse_grace_s"]),
        calls_per_minute=int(rl["calls_per_minute"]), dispatches_per_hour=int(rl["dispatches_per_hour"]),
        authorize_per_minute_per_ip=int(rl["authorize_per_minute_per_ip"]),
        registrations_per_hour=int(rl["registrations_per_hour"]), max_clients=int(rl["max_clients"]),
        per_ip_failures=int(lo["per_ip_failures"]), per_ip_window_s=int(lo["per_ip_window_s"]),
        per_ip_lock_s=int(lo["per_ip_lock_s"]), global_failures=int(lo["global_failures"]),
        global_window_s=int(lo["global_window_s"]), global_lock_s=int(lo["global_lock_s"]),
        refused_alert_interval_s=int(d["refused_alert_interval_s"]),
    )


def load(path: str | os.PathLike | None = None, *, create: bool = False,
         detect=detect_public_url) -> ConnectorConfig:
    """Read connector.json (missing keys take the defaults). With `create`, a missing file is
    written with the defaults first so the user has something to edit; its `public_url` is
    what `detect()` finds (this PC's tailnet address) or "" for the user to fill in."""
    p = Path(path) if path else default_path()
    raw: dict = {}
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        raw = data if isinstance(data, dict) else {}
    elif create:
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            found = str(detect() or "") if detect else ""
        except Exception:  # noqa: BLE001 - detection is a convenience only
            found = ""
        cfg = from_dict({"public_url": found}, data_dir=p.parent, path=p)
        fd, tmp = tempfile.mkstemp(prefix=".connector-", suffix=".tmp", dir=str(p.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg.to_json(), fh, indent=2)
            fh.write("\n")
        os.replace(tmp, p)
        return cfg
    return from_dict(raw, data_dir=p.parent, path=p)

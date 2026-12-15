"""The connector's own SQLite state (<hub data dir>\\connector.db).

Never the hub's DuckDB. Every secret (access/refresh token, authorization code, pending
authorization id) is stored only as its SHA-256 hash: they are 256-bit random strings, so a
plain hash is enough to make a stolen DB useless for calling the connector.

A *grant* is one successful passcode sign-in by one OAuth client (one "Connect" in claude.ai):
its authorization code, access tokens and the chain of rotated refresh tokens all hang off it,
and revoking the grant kills all of them. `python -m hub.connector tokens` lists grants.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(
    client_id TEXT PRIMARY KEY, info TEXT NOT NULL, client_name TEXT, created_at REAL NOT NULL,
    created_ip TEXT, last_used_at REAL);
CREATE TABLE IF NOT EXISTS pending(
    id_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, created_at REAL NOT NULL,
    expires_at REAL NOT NULL, ip TEXT);
CREATE TABLE IF NOT EXISTS grants(
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, client_name TEXT, scopes TEXT, resource TEXT,
    created_at REAL NOT NULL, created_ip TEXT, user_agent TEXT, expires_at REAL,
    last_used_at REAL, last_ip TEXT, calls INTEGER NOT NULL DEFAULT 0,
    revoked_at REAL, revoke_reason TEXT);
CREATE TABLE IF NOT EXISTS codes(
    code_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, client_id TEXT NOT NULL, data TEXT NOT NULL,
    expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens(
    token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, kind TEXT NOT NULL, client_id TEXT NOT NULL,
    scopes TEXT, resource TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    revoked_at REAL, rotated_at REAL, parent_hash TEXT);
CREATE INDEX IF NOT EXISTS tokens_grant ON tokens(grant_id);
CREATE INDEX IF NOT EXISTS tokens_parent ON tokens(parent_hash);
CREATE TABLE IF NOT EXISTS auth_failures(ts REAL NOT NULL, ip TEXT);
CREATE INDEX IF NOT EXISTS auth_failures_ts ON auth_failures(ts);
CREATE TABLE IF NOT EXISTS lockouts(key TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS events(ts REAL NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_kkt ON events(kind, key, ts);
CREATE TABLE IF NOT EXISTS refused(
    ip TEXT NOT NULL, path_group TEXT NOT NULL, count INTEGER NOT NULL, first_ts REAL, last_ts REAL,
    PRIMARY KEY (ip, path_group));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

DAY = 86400.0


def sha(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=10000")
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ------------------------------------------------------------------ helpers
    def _q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args=()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def _tx(self, fn):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                out = fn(self._db)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            return out

    def meta_get(self, key: str, default=None):
        rows = self._q("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def meta_set(self, key: str, value) -> None:
        self._x("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))

    # ------------------------------------------------------------------ OAuth clients (DCR)
    def add_client(self, client_id: str, info: dict, client_name: str | None, ip: str | None) -> None:
        self._x("INSERT INTO clients(client_id, info, client_name, created_at, created_ip) VALUES (?, ?, ?, ?, ?)",
                (client_id, json.dumps(info), client_name, time.time(), ip))

    def get_client(self, client_id: str) -> dict | None:
        rows = self._q("SELECT info FROM clients WHERE client_id=?", (client_id,))
        return json.loads(rows[0]["info"]) if rows else None

    def count_clients(self) -> int:
        return self._q("SELECT count(*) AS n FROM clients")[0]["n"]

    def prune_clients(self, keep: int) -> int:
        """Drop the oldest clients that hold no live grant until at most `keep` remain,
        plus any grant-less client older than 30 days."""
        now = time.time()

        def go(db):
            n = db.execute(
                "DELETE FROM clients WHERE created_at < ? AND client_id NOT IN "
                "(SELECT client_id FROM grants WHERE revoked_at IS NULL)", (now - 30 * DAY,)).rowcount
            total = db.execute("SELECT count(*) FROM clients").fetchone()[0]
            if total > keep:
                ids = [r[0] for r in db.execute(
                    "SELECT client_id FROM clients WHERE client_id NOT IN "
                    "(SELECT client_id FROM grants WHERE revoked_at IS NULL) ORDER BY created_at LIMIT ?",
                    (total - keep,)).fetchall()]
                for cid in ids:
                    db.execute("DELETE FROM clients WHERE client_id=?", (cid,))
                n += len(ids)
            return n
        return self._tx(go)

    # ------------------------------------------------------------------ pending authorizations
    def add_pending(self, client_id: str, params: dict, ip: str | None, ttl_s: float) -> str:
        raw = secrets.token_urlsafe(32)
        now = time.time()
        self._x("DELETE FROM pending WHERE expires_at < ?", (now,))
        self._x("INSERT INTO pending(id_hash, client_id, params, created_at, expires_at, ip) VALUES (?, ?, ?, ?, ?, ?)",
                (sha(raw), client_id, json.dumps(params), now, now + ttl_s, ip))
        return raw

    def get_pending(self, raw: str) -> dict | None:
        if not raw or len(raw) > 200:
            return None
        rows = self._q("SELECT * FROM pending WHERE id_hash=? AND expires_at >= ?", (sha(raw), time.time()))
        if not rows:
            return None
        r = dict(rows[0])
        r["params"] = json.loads(r["params"])
        return r

    def take_pending(self, raw: str) -> dict | None:
        """Consume a pending authorization (single use)."""
        p = self.get_pending(raw)
        if p is None:
            return None
        if self._x("DELETE FROM pending WHERE id_hash=?", (sha(raw),)) != 1:
            return None
        return p

    # ------------------------------------------------------------------ grants, codes, tokens
    def create_grant(self, client_id: str, client_name: str | None, scopes: list[str], resource: str | None,
                     ip: str | None, user_agent: str | None, max_days: float) -> str:
        now = time.time()
        for _ in range(5):
            gid = "g_" + secrets.token_hex(4)
            try:
                self._x("INSERT INTO grants(id, client_id, client_name, scopes, resource, created_at, created_ip, "
                        "user_agent, expires_at, last_used_at, last_ip) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (gid, client_id, client_name, " ".join(scopes), resource, now, ip, (user_agent or "")[:200],
                         now + max_days * DAY if max_days else None, None, None))
                return gid
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("could not allocate a grant id")

    def get_grant(self, grant_id: str) -> dict | None:
        rows = self._q("SELECT * FROM grants WHERE id=?", (grant_id,))
        return dict(rows[0]) if rows else None

    def grant_live(self, g: dict | None, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return bool(g) and g["revoked_at"] is None and (g["expires_at"] is None or g["expires_at"] > now)

    def add_code(self, grant_id: str, client_id: str, data: dict, ttl_s: float) -> str:
        raw = new_secret("hubc_code_")
        self._x("DELETE FROM codes WHERE expires_at < ?", (time.time() - 3600,))
        self._x("INSERT INTO codes(code_hash, grant_id, client_id, data, expires_at) VALUES (?, ?, ?, ?, ?)",
                (sha(raw), grant_id, client_id, json.dumps(data), time.time() + ttl_s))
        return raw

    def get_code(self, raw: str) -> dict | None:
        rows = self._q("SELECT * FROM codes WHERE code_hash=?", (sha(raw),))
        if not rows:
            return None
        r = dict(rows[0])
        r["data"] = json.loads(r["data"])
        return r

    def consume_code(self, code_hash: str) -> bool:
        return self._x("DELETE FROM codes WHERE code_hash=?", (code_hash,)) == 1

    def issue_tokens(self, grant_id: str, client_id: str, scopes: list[str], resource: str | None,
                     access_ttl_s: float, refresh_ttl_s: float, parent_hash: str | None = None) -> dict:
        now = time.time()
        g = self.get_grant(grant_id)
        cap = g["expires_at"] if g and g["expires_at"] else None
        a_exp = now + access_ttl_s
        r_exp = now + refresh_ttl_s
        if cap:
            a_exp, r_exp = min(a_exp, cap), min(r_exp, cap)
        access, refresh = new_secret("hubc_at_"), new_secret("hubc_rt_")
        sc = " ".join(scopes)

        def go(db):
            db.execute("INSERT INTO tokens(token_hash, grant_id, kind, client_id, scopes, resource, created_at, "
                       "expires_at, parent_hash) VALUES (?, ?, 'access', ?, ?, ?, ?, ?, ?)",
                       (sha(access), grant_id, client_id, sc, resource, now, a_exp, parent_hash))
            db.execute("INSERT INTO tokens(token_hash, grant_id, kind, client_id, scopes, resource, created_at, "
                       "expires_at, parent_hash) VALUES (?, ?, 'refresh', ?, ?, ?, ?, ?, ?)",
                       (sha(refresh), grant_id, client_id, sc, resource, now, r_exp, parent_hash))
        self._tx(go)
        return {"access_token": access, "refresh_token": refresh, "access_expires_at": a_exp,
                "refresh_expires_at": r_exp, "scopes": scopes}

    def get_token(self, raw: str, kind: str) -> dict | None:
        """The token row plus its grant's state, or None if unknown. Validity is the caller's call."""
        if not raw or len(raw) > 300:
            return None
        rows = self._q(
            "SELECT t.*, g.revoked_at AS grant_revoked_at, g.expires_at AS grant_expires_at, "
            "g.client_name AS client_name FROM tokens t JOIN grants g ON g.id = t.grant_id "
            "WHERE t.token_hash=? AND t.kind=?", (sha(raw), kind))
        return dict(rows[0]) if rows else None

    def mark_rotated(self, token_hash: str) -> bool:
        return self._x("UPDATE tokens SET rotated_at=? WHERE token_hash=? AND rotated_at IS NULL",
                       (time.time(), token_hash)) == 1

    def revoke_children(self, parent_hash: str) -> int:
        """Revoke the tokens minted from a refresh token (when a retried refresh supersedes them)."""
        return self._x("UPDATE tokens SET revoked_at=? WHERE parent_hash=? AND revoked_at IS NULL",
                       (time.time(), parent_hash))

    def revoke_grant(self, grant_id: str, reason: str) -> bool:
        now = time.time()

        def go(db):
            n = db.execute("UPDATE grants SET revoked_at=?, revoke_reason=? WHERE id=? AND revoked_at IS NULL",
                           (now, reason, grant_id)).rowcount
            db.execute("UPDATE tokens SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL", (now, grant_id))
            db.execute("DELETE FROM codes WHERE grant_id=?", (grant_id,))
            return n == 1
        return self._tx(go)

    def revoke_all(self, reason: str) -> list[str]:
        ids = [r["id"] for r in self._q("SELECT id FROM grants WHERE revoked_at IS NULL")]
        for gid in ids:
            self.revoke_grant(gid, reason)
        return ids

    def touch_grant(self, grant_id: str, ip: str | None) -> None:
        self._x("UPDATE grants SET last_used_at=?, last_ip=?, calls=calls+1 WHERE id=?", (time.time(), ip, grant_id))

    def list_grants(self, include_revoked: bool = False) -> list[dict]:
        now = time.time()
        sql = ("SELECT g.*, (SELECT max(expires_at) FROM tokens t WHERE t.grant_id=g.id AND t.kind='access' "
               "AND t.revoked_at IS NULL) AS access_expires_at, (SELECT max(expires_at) FROM tokens t "
               "WHERE t.grant_id=g.id AND t.kind='refresh' AND t.revoked_at IS NULL AND t.rotated_at IS NULL) "
               "AS refresh_expires_at FROM grants g")
        args: tuple = ()
        if not include_revoked:
            sql += " WHERE g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > ?)"
            args = (now,)
        sql += " ORDER BY g.created_at DESC"
        return [dict(r) for r in self._q(sql, args)]

    # ------------------------------------------------------------------ rate-limit counters
    def record(self, kind: str, key: str) -> None:
        self._x("INSERT INTO events(ts, kind, key) VALUES (?, ?, ?)", (time.time(), kind, key))

    def count(self, kind: str, key: str, window_s: float) -> int:
        return self._q("SELECT count(*) AS n FROM events WHERE kind=? AND key=? AND ts >= ?",
                       (kind, key, time.time() - window_s))[0]["n"]

    def oldest_in_window(self, kind: str, key: str, window_s: float) -> float | None:
        rows = self._q("SELECT min(ts) AS t FROM events WHERE kind=? AND key=? AND ts >= ?",
                       (kind, key, time.time() - window_s))
        return rows[0]["t"] if rows and rows[0]["t"] is not None else None

    def prune(self) -> None:
        now = time.time()
        self._x("DELETE FROM events WHERE ts < ?", (now - 2 * DAY,))
        self._x("DELETE FROM auth_failures WHERE ts < ?", (now - 2 * DAY,))
        self._x("DELETE FROM lockouts WHERE until < ?", (now - DAY,))
        self._x("DELETE FROM pending WHERE expires_at < ?", (now,))
        self._x("DELETE FROM codes WHERE expires_at < ?", (now - 3600,))
        self._x("DELETE FROM tokens WHERE expires_at < ? AND kind='access'", (now - DAY,))

    # ------------------------------------------------------------------ passcode failures / lockouts
    def add_failure(self, ip: str | None) -> None:
        self._x("INSERT INTO auth_failures(ts, ip) VALUES (?, ?)", (time.time(), ip))

    def failures(self, window_s: float, ip: str | None = None) -> int:
        since = time.time() - window_s
        if ip is None:
            return self._q("SELECT count(*) AS n FROM auth_failures WHERE ts >= ?", (since,))[0]["n"]
        return self._q("SELECT count(*) AS n FROM auth_failures WHERE ts >= ? AND ip IS ?", (since, ip))[0]["n"]

    def clear_failures(self, ip: str | None = None) -> None:
        if ip is None:
            self._x("DELETE FROM auth_failures")
        else:
            self._x("DELETE FROM auth_failures WHERE ip IS ?", (ip,))

    def set_lock(self, key: str, until: float, reason: str) -> None:
        self._x("INSERT INTO lockouts(key, until, reason, created_at) VALUES (?, ?, ?, ?) ON CONFLICT(key) "
                "DO UPDATE SET until=excluded.until, reason=excluded.reason, created_at=excluded.created_at",
                (key, until, reason, time.time()))

    def lock_until(self, key: str) -> float | None:
        rows = self._q("SELECT until FROM lockouts WHERE key=? AND until > ?", (key, time.time()))
        return rows[0]["until"] if rows else None

    def active_locks(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM lockouts WHERE until > ? ORDER BY until", (time.time(),))]

    def clear_locks(self) -> int:
        n = self._x("DELETE FROM lockouts")
        self.clear_failures()
        return n

    # ------------------------------------------------------------------ refused (non-Anthropic) IPs
    def add_refused(self, ip: str, group: str) -> None:
        now = time.time()
        self._x("INSERT INTO refused(ip, path_group, count, first_ts, last_ts) VALUES (?, ?, 1, ?, ?) "
                "ON CONFLICT(ip, path_group) DO UPDATE SET count=count+1, last_ts=excluded.last_ts",
                (ip, group, now, now))

    def refused_summary(self, since: float | None = None) -> dict:
        where, args = ("WHERE last_ts >= ?", (since,)) if since else ("", ())
        rows = [dict(r) for r in self._q(f"SELECT * FROM refused {where} ORDER BY count DESC", args)]
        total = self._q("SELECT coalesce(sum(count), 0) AS n FROM refused")[0]["n"]
        return {"total": total, "ips": len({r["ip"] for r in rows}), "rows": rows[:20]}

"""Clean-room durable agent workspace, egress policy, and tiered runtime router for OneCore V3.

Original pure-Python (stdlib-only) design inspired by virtual-filesystem agent runtimes:
- Content-addressed SQLite VFS (SHA-256 chunks, monotonic revisions, atomic snapshot/fork).
- Unified fail-closed EgressPolicy (none / allowlist / all) with audit logging.
- Single runtime router (`exec`) choosing between lightweight VFS ops, restricted code mode,
  and an honest host-container boundary when native Linux execution is requested.
"""
from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

CHUNK_SIZE = 512 * 1024  # 512 KiB content-addressed chunks


def _norm_path(path: str) -> str:
    raw = (path or "/").replace("\\", "/").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    parts: list[str] = []
    for part in raw.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts)


@dataclass(frozen=True)
class EgressPolicy:
    """Unified outbound network policy enforced across workspace tools and runtimes."""

    mode: str = "none"  # "none" | "allowlist" | "all"
    allowlist: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.mode not in ("none", "allowlist", "all"):
            raise ValueError(f"Invalid egress mode: {self.mode!r}")

    def check_url(self, url: str) -> dict[str, Any]:
        parsed = urlparse((url or "").strip())
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if scheme not in ("http", "https") or not host:
            return {"allowed": False, "url": url, "host": host, "reason": "invalid_scheme_or_host"}
        if self.mode == "none":
            return {"allowed": False, "url": url, "host": host, "reason": "egress_mode_none"}
        if self.mode == "allowlist":
            if _is_private_or_loopback(host):
                return {"allowed": False, "url": url, "host": host, "reason": "private_or_loopback_blocked"}
            matched = any(fnmatch.fnmatch(host, pat.lower().strip()) for pat in self.allowlist if pat.strip())
            return {
                "allowed": matched,
                "url": url,
                "host": host,
                "reason": "allowlist_match" if matched else "not_in_allowlist",
            }
        return {"allowed": True, "url": url, "host": host, "reason": "egress_mode_all"}


def _is_private_or_loopback(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    except ValueError:
        return False


class AgentWorkspace:
    """Durable SQLite-backed content-addressed virtual filesystem with audit & snapshot/fork."""

    def __init__(self, db_path: str | Path = ":memory:", *, egress_policy: EgressPolicy | None = None) -> None:
        self.db_path = str(db_path)
        self.egress_policy = egress_policy or EgressPolicy(mode="none")
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ws_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ws_nodes (
                    path TEXT PRIMARY KEY,
                    is_dir INTEGER NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ws_blobs (
                    sha256 TEXT PRIMARY KEY,
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ws_chunks (
                    path TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (path, chunk_index),
                    FOREIGN KEY (sha256) REFERENCES ws_blobs(sha256)
                );
                CREATE TABLE IF NOT EXISTS ws_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                INSERT OR IGNORE INTO ws_meta (key, value) VALUES ('revision', '0');
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO ws_nodes (path, is_dir, size_bytes, revision, deleted, updated_at) VALUES ('/', 1, 0, 0, 0, ?)",
                (time.time(),),
            )

    def _next_rev(self) -> int:
        row = self._conn.execute("SELECT value FROM ws_meta WHERE key='revision'").fetchone()
        rev = (int(row["value"]) if row else 0) + 1
        self._conn.execute("UPDATE ws_meta SET value=? WHERE key='revision'", (str(rev),))
        return rev

    def _log(self, action: str, target: str, detail: dict[str, Any] | str = "") -> None:
        payload = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, sort_keys=True)
        self._conn.execute(
            "INSERT INTO ws_audit (ts, action, target, detail) VALUES (?, ?, ?, ?)",
            (time.time(), action, target, payload),
        )

    @property
    def revision(self) -> int:
        row = self._conn.execute("SELECT value FROM ws_meta WHERE key='revision'").fetchone()
        return int(row["value"]) if row else 0

    def mkdir(self, path: str) -> str:
        norm = _norm_path(path)
        with self._conn:
            parts = [p for p in norm.split("/") if p]
            cur = ""
            for p in parts:
                cur += "/" + p
                rev = self._next_rev()
                self._conn.execute(
                    """
                    INSERT INTO ws_nodes (path, is_dir, size_bytes, revision, deleted, updated_at)
                    VALUES (?, 1, 0, ?, 0, ?)
                    ON CONFLICT(path) DO UPDATE SET is_dir=1, deleted=0, revision=excluded.revision, updated_at=excluded.updated_at
                    """,
                    (cur, rev, time.time()),
                )
            self._log("mkdir", norm)
        return norm

    def write_bytes(self, path: str, data: bytes) -> dict[str, Any]:
        norm = _norm_path(path)
        if norm == "/":
            raise ValueError("Cannot overwrite root directory '/' with bytes.")
        parent = "/" + "/".join(norm.strip("/").split("/")[:-1])
        if parent != "/":
            self.mkdir(parent)
        raw = bytes(data)
        chunk_hashes: list[str] = []
        with self._conn:
            self._conn.execute("DELETE FROM ws_chunks WHERE path=?", (norm,))
            for idx in range(0, max(1, len(raw)), CHUNK_SIZE):
                piece = raw[idx : idx + CHUNK_SIZE] if raw else b""
                digest = hashlib.sha256(piece).hexdigest()
                self._conn.execute(
                    "INSERT OR IGNORE INTO ws_blobs (sha256, data) VALUES (?, ?)",
                    (digest, piece),
                )
                self._conn.execute(
                    "INSERT INTO ws_chunks (path, chunk_index, sha256) VALUES (?, ?, ?)",
                    (norm, len(chunk_hashes), digest),
                )
                chunk_hashes.append(digest)
            rev = self._next_rev()
            self._conn.execute(
                """
                INSERT INTO ws_nodes (path, is_dir, size_bytes, revision, deleted, updated_at)
                VALUES (?, 0, ?, ?, 0, ?)
                ON CONFLICT(path) DO UPDATE SET is_dir=0, size_bytes=excluded.size_bytes, revision=excluded.revision, deleted=0, updated_at=excluded.updated_at
                """,
                (norm, len(raw), rev, time.time()),
            )
            self._log("write", norm, {"bytes": len(raw), "chunks": len(chunk_hashes), "rev": rev})
        return {"path": norm, "bytes": len(raw), "chunks": len(chunk_hashes), "revision": rev}

    def write_text(self, path: str, text: str, encoding: str = "utf-8") -> dict[str, Any]:
        return self.write_bytes(path, text.encode(encoding))

    def read_bytes(self, path: str) -> bytes:
        norm = _norm_path(path)
        node = self._conn.execute("SELECT is_dir, deleted FROM ws_nodes WHERE path=?", (norm,)).fetchone()
        if node is None or node["deleted"]:
            raise FileNotFoundError(norm)
        if node["is_dir"]:
            raise IsADirectoryError(norm)
        rows = self._conn.execute(
            """
            SELECT b.data FROM ws_chunks c
            JOIN ws_blobs b ON b.sha256 = c.sha256
            WHERE c.path=?
            ORDER BY c.chunk_index ASC
            """,
            (norm,),
        ).fetchall()
        return b"".join(bytes(r["data"]) for r in rows)

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read_bytes(path).decode(encoding)

    def exists(self, path: str) -> bool:
        norm = _norm_path(path)
        row = self._conn.execute("SELECT deleted FROM ws_nodes WHERE path=?", (norm,)).fetchone()
        return row is not None and not bool(row["deleted"])

    def listdir(self, path: str = "/") -> list[str]:
        norm = _norm_path(path)
        prefix = "/" if norm == "/" else norm + "/"
        rows = self._conn.execute(
            "SELECT path FROM ws_nodes WHERE deleted=0 AND path LIKE ?",
            (prefix + "%",),
        ).fetchall()
        names: set[str] = set()
        for r in rows:
            rest = r["path"][len(prefix) :]
            if rest:
                names.add(rest.split("/", 1)[0])
        return sorted(names)

    def remove(self, path: str) -> dict[str, Any]:
        norm = _norm_path(path)
        if norm == "/":
            raise ValueError("Cannot remove root directory '/'.")
        with self._conn:
            rev = self._next_rev()
            cur = self._conn.execute(
                "UPDATE ws_nodes SET deleted=1, revision=?, updated_at=? WHERE path=? OR path LIKE ?",
                (rev, time.time(), norm, norm + "/%"),
            )
            self._conn.execute("DELETE FROM ws_chunks WHERE path=? OR path LIKE ?", (norm, norm + "/%"))
            self._log("remove", norm, {"affected": cur.rowcount, "rev": rev})
        return {"path": norm, "removed": cur.rowcount, "revision": rev}

    def grep(self, pattern: str, path_prefix: str = "/") -> list[dict[str, Any]]:
        norm = _norm_path(path_prefix)
        like_pat = "/%" if norm == "/" else norm + "%"
        regex = re.compile(pattern)
        rows = self._conn.execute(
            "SELECT path FROM ws_nodes WHERE deleted=0 AND is_dir=0 AND path LIKE ?",
            (like_pat,),
        ).fetchall()
        hits: list[dict[str, Any]] = []
        for r in rows:
            p = r["path"]
            try:
                text = self.read_text(p)
            except UnicodeDecodeError:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    hits.append({"path": p, "line": lineno, "text": line})
        return hits

    def changed_since(self, since_revision: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT path, is_dir, size_bytes, revision, deleted FROM ws_nodes WHERE revision > ? ORDER BY revision ASC",
            (int(since_revision),),
        ).fetchall()
        return [dict(r) for r in rows]

    def check_egress(self, url: str) -> dict[str, Any]:
        res = self.egress_policy.check_url(url)
        with self._conn:
            self._log("egress_check", url, res)
        return res

    def audit_log(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, ts, action, target, detail FROM ws_audit ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]

    def snapshot_to(self, dest_db_path: str | Path) -> str:
        """Atomically snapshot the authoritative workspace DB for evals or backups."""
        dest = Path(dest_db_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(str(dest))
        try:
            self._conn.backup(target)
        finally:
            target.close()
        with self._conn:
            self._log("snapshot", str(dest), {"revision": self.revision})
        return str(dest)

    def fork(self, dest_db_path: str | Path) -> "AgentWorkspace":
        """Create an isolated writable fork from the current workspace snapshot."""
        snap = self.snapshot_to(dest_db_path)
        return AgentWorkspace(snap, egress_policy=self.egress_policy)

    def close(self) -> None:
        self._conn.close()


class WorkspaceRuntimeRouter:
    """Single pluggable execution surface: light VFS ops, restricted code, or container boundary."""

    def __init__(self, workspace: AgentWorkspace) -> None:
        self.workspace = workspace

    def exec(self, command: str | dict[str, Any], *, backend: str = "auto") -> dict[str, Any]:
        selected = (backend or "auto").strip().lower()
        if selected == "auto":
            if isinstance(command, dict):
                selected = "light"
            elif isinstance(command, str) and command.strip().startswith("container:"):
                selected = "container"
            elif isinstance(command, str) and command.strip().startswith(("ls ", "cat ", "grep ", "stat ")):
                selected = "light"
            else:
                selected = "code"

        if selected == "light":
            return self._exec_light(command)
        if selected == "code":
            if not isinstance(command, str):
                return {"ok": False, "backend": "code", "error": "code backend requires a string script"}
            return self._exec_code(command)
        if selected == "container":
            return {
                "ok": False,
                "backend": "container",
                "host_driver_required": True,
                "error": "No Linux container backend is attached on this host runtime.",
            }
        return {"ok": False, "backend": selected, "error": f"Unknown backend: {selected!r}"}

    def _exec_light(self, command: str | dict[str, Any]) -> dict[str, Any]:
        if isinstance(command, dict):
            op = str(command.get("op") or "").strip().lower()
            path = str(command.get("path") or "/")
            if op == "write":
                return {"ok": True, "backend": "light", "result": self.workspace.write_text(path, str(command.get("text") or ""))}
            if op == "read":
                return {"ok": True, "backend": "light", "result": self.workspace.read_text(path)}
            if op == "ls":
                return {"ok": True, "backend": "light", "result": self.workspace.listdir(path)}
            if op == "rm":
                return {"ok": True, "backend": "light", "result": self.workspace.remove(path)}
            if op == "grep":
                return {"ok": True, "backend": "light", "result": self.workspace.grep(str(command.get("pattern") or ""), path)}
            return {"ok": False, "backend": "light", "error": f"Unsupported light op: {op!r}"}

        parts = command.strip().split(maxsplit=2)
        op = parts[0].lower() if parts else ""
        if op == "ls":
            return {"ok": True, "backend": "light", "result": self.workspace.listdir(parts[1] if len(parts) > 1 else "/")}
        if op == "cat" and len(parts) > 1:
            return {"ok": True, "backend": "light", "result": self.workspace.read_text(parts[1])}
        if op == "grep" and len(parts) > 1:
            return {"ok": True, "backend": "light", "result": self.workspace.grep(parts[1], parts[2] if len(parts) > 2 else "/")}
        if op == "stat":
            target = parts[1] if len(parts) > 1 else "/"
            return {"ok": True, "backend": "light", "result": {"path": _norm_path(target), "exists": self.workspace.exists(target), "revision": self.workspace.revision}}
        return {"ok": False, "backend": "light", "error": f"Unsupported light command: {command!r}"}

    def _exec_code(self, script: str) -> dict[str, Any]:
        safe_builtins = {
            "len": len, "sum": sum, "min": min, "max": max, "sorted": sorted,
            "list": list, "dict": dict, "set": set, "str": str, "int": int,
            "float": float, "bool": bool, "range": range, "enumerate": enumerate,
            "zip": zip, "abs": abs, "round": round,
        }
        ns: dict[str, Any] = {"__builtins__": safe_builtins, "workspace": self.workspace, "result": None}
        try:
            exec(compile(script, "<workspace_code>", "exec"), ns, ns)
            return {"ok": True, "backend": "code", "result": ns.get("result")}
        except Exception as exc:
            return {"ok": False, "backend": "code", "error": f"{type(exc).__name__}: {exc}"}

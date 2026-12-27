"""Opt-in, bounded local recall. The recovery journal is deliberately independent."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from skynet_agent.audit import resolve_audit_path
from skynet_agent.observe import ObservationPacket
from skynet_agent.recovery import scene_fingerprint
from skynet_agent.redact import SecretDetector
from skynet_agent.verify import Expect, TitleContains

MAX_RECORDS = 512
MAX_TEXT = 512
MAX_CONTEXT = 4
DAY = 86400
DEFAULT_RETENTION = 30
SHORTCUTS = (("ctrl", "f"), ("ctrl", "shift", "f"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL, retention_days INTEGER NOT NULL
);
INSERT OR IGNORE INTO settings VALUES (1, 0, 30);
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    key TEXT NOT NULL,
    text TEXT NOT NULL,
    app TEXT NOT NULL,
    task TEXT NOT NULL,
    scope TEXT NOT NULL,
    provenance TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    UNIQUE(category, app, task, key)
);
CREATE INDEX IF NOT EXISTS expiry ON records(expires_at);
"""


def default_memory_path() -> Path:
    return resolve_audit_path().parent / "memory" / "memory.sqlite3"


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold()))


def _safe_text(value: str, *, limit: int = MAX_TEXT) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or not value.isprintable()
        or SecretDetector().classify(value, target=value) != "allow"
        or re.search(r"[A-Za-z0-9+/=_-]{80,}", value)
        or re.search(r"(?i)\b(?:credential|token|api.key|authorization|cookie)\b", value)
    ):
        raise ValueError("memory accepts only short, non-sensitive text")
    return value.strip()


class MemoryStore:
    """Every operation has its own connection and consistent transaction."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_memory_path()

    def _check_private(self, path: Path, *, directory: bool) -> None:
        info = path.lstat()
        kind = stat.S_ISDIR if directory else stat.S_ISREG
        if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("memory storage must be private and owned by the current user")

    @contextmanager
    def _db(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        if create:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_private(self.path.parent, directory=True)
        if create:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        self._check_private(self.path, directory=False)
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA synchronous=FULL")
            if create:
                db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM records WHERE expires_at <= ?", (time.time(),))
            yield db
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.close()

    @staticmethod
    def _settings(db: sqlite3.Connection) -> tuple[bool, int]:
        row = db.execute("SELECT enabled, retention_days FROM settings").fetchone()
        return bool(row[0]), int(row[1])

    def settings(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"enabled": False, "retention_days": DEFAULT_RETENTION}
        with self._db() as db:
            enabled, days = self._settings(db)
            return {"enabled": enabled, "retention_days": days}

    def enabled(self) -> bool:
        return bool(self.settings()["enabled"])

    def configure(
        self, *, enabled: bool | None = None, retention_days: int | None = None
    ) -> dict[str, Any]:
        if retention_days is not None and not 1 <= retention_days <= 365:
            raise ValueError("retention must be between 1 and 365 days")
        with self._db(create=True) as db:
            active, days = self._settings(db)
            active = active if enabled is None else enabled
            days = days if retention_days is None else retention_days
            db.execute("UPDATE settings SET enabled=?, retention_days=?", (int(active), days))
            db.execute(
                "UPDATE records SET expires_at=min(expires_at, updated_at + ?)", (days * DAY,)
            )
            db.execute("DELETE FROM records WHERE expires_at <= ?", (time.time(),))
        return {"enabled": active, "retention_days": days}

    def _put(
        self,
        db: sqlite3.Connection,
        category: str,
        key: str,
        text: str,
        app: str,
        task: str,
        provenance: str,
        status: str,
    ) -> str:
        enabled, days = self._settings(db)
        if not enabled:
            raise ValueError("memory is disabled")
        now = time.time()
        prior = db.execute(
            "SELECT id, text, status FROM records WHERE category=? AND app=? AND task=? AND key=?",
            (category, app, task, key),
        ).fetchone()
        if prior:
            if prior["text"] != text:
                db.execute(
                    "UPDATE records SET status='conflict', updated_at=? WHERE id=?",
                    (now, prior["id"]),
                )
            elif prior["status"] == "stale" and status == "verified":
                db.execute(
                    "UPDATE records SET status='verified', updated_at=?, expires_at=? WHERE id=?",
                    (now, now + days * DAY, prior["id"]),
                )
            return str(prior["id"])
        record_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id,
                category,
                key,
                text,
                app,
                task,
                "local_user",
                provenance,
                status,
                now,
                now,
                now + days * DAY,
            ),
        )
        db.execute(
            "DELETE FROM records WHERE id IN (SELECT id FROM records "
            "ORDER BY updated_at DESC, id DESC LIMIT -1 OFFSET ?)",
            (MAX_RECORDS,),
        )
        return record_id

    def remember(self, category: str, key: str, text: str, *, app: str = "", task: str = "") -> str:
        if category not in {"preference", "knowledge"}:
            raise ValueError("only explicit preferences and user-verified knowledge can be added")
        key, text = _safe_text(key, limit=80).casefold(), _safe_text(text)
        app = _safe_text(app, limit=100).casefold() if app else ""
        task = _safe_text(task, limit=120).casefold() if task else ""
        if category == "knowledge" and not app:
            raise ValueError("verified knowledge requires an application scope")
        with self._db(create=True) as db:
            return self._put(
                db,
                category,
                key,
                text,
                app,
                task,
                "user",
                ("explicit" if category == "preference" else "user_verified"),
            )

    def correct(self, record_id: str, text: str) -> None:
        text = _safe_text(text)
        with self._db() as db:
            row = db.execute("SELECT category FROM records WHERE id=?", (record_id,)).fetchone()
            if row is None or row["category"] not in {"preference", "knowledge"}:
                raise ValueError("select an existing preference or knowledge record")
            now = time.time()
            db.execute(
                "UPDATE records SET text=?, status=?, updated_at=?, expires_at=? WHERE id=?",
                (
                    text,
                    "explicit" if row["category"] == "preference" else "user_verified",
                    now,
                    now + self._settings(db)[1] * DAY,
                    record_id,
                ),
            )

    def inspect(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._db() as db:
            return [
                dict(row) for row in db.execute("SELECT * FROM records ORDER BY updated_at DESC")
            ]

    def delete(self, record_id: str) -> bool:
        if not self.path.exists():
            return False
        with self._db() as db:
            return db.execute("DELETE FROM records WHERE id=?", (record_id,)).rowcount > 0

    def retrieve(self, instruction: str, app: str) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        query = _words(instruction)
        with self._db() as db:
            if not self._settings(db)[0]:
                return []
            rows = db.execute(
                "SELECT * FROM records WHERE category IN ('preference','knowledge') "
                "AND status IN ('explicit','user_verified') AND app IN ('', ?)",
                (app.casefold(),),
            ).fetchall()
        ranked = []
        now = time.time()
        for row in rows:
            task_words = _words(row["task"])
            if task_words and not task_words <= query:
                continue
            overlap = len(query & _words(row["key"] + " " + row["text"] + " " + row["task"]))
            if overlap == 0:
                continue
            age_days = max(0, now - row["updated_at"]) / DAY
            score = overlap + bool(row["app"]) + 1 / (1 + age_days)
            ranked.append((score, row["id"], dict(row)))
        result: list[dict[str, Any]] = []
        seen = set()
        for _, _, record in sorted(ranked, reverse=True):
            text = record["text"].casefold()
            if text not in seen:
                seen.add(text)
                result.append(record)
            if len(result) == MAX_CONTEXT:
                break
        return result

    def learn_workflow(self, app: str, task: str, scene: str, keys: tuple[str, ...]) -> None:
        if (
            keys not in SHORTCUTS
            or _safe_text(app, limit=100) != app
            or not re.fullmatch(r"[0-9a-f]{64}", task)
            or not re.fullmatch(r"[0-9a-f]{64}", scene)
        ):
            raise ValueError("unsupported workflow shortcut or identity")
        if not self.path.exists():
            return
        with self._db() as db:
            if self._settings(db)[0]:
                self._put(
                    db,
                    "workflow",
                    scene,
                    json.dumps({"keys": keys}),
                    app,
                    task,
                    "verified_action",
                    "verified",
                )
                self._put(
                    db,
                    "episode",
                    scene,
                    "Verified navigation shortcut completed",
                    app,
                    task,
                    "verified_action",
                    "verified",
                )

    def invalidate_workflow(self, app: str, task: str, scene: str) -> None:
        if self.path.exists():
            with self._db() as db:
                db.execute(
                    "UPDATE records SET status='stale' WHERE category='workflow' "
                    "AND app=? AND task=? AND key=? AND status='verified'",
                    (app, task, scene),
                )

    def workflow(self, app: str, task: str, scene: str) -> tuple[str, ...] | None:
        if not self.path.exists():
            return None
        with self._db() as db:
            if not self._settings(db)[0]:
                return None
            row = db.execute(
                "SELECT text FROM records WHERE category='workflow' AND app=? AND task=? "
                "AND key=? AND status='verified'",
                (app, task, scene),
            ).fetchone()
            if row:
                procedure = json.loads(row["text"])
                if isinstance(procedure, dict) and isinstance(procedure.get("keys"), list):
                    keys = tuple(procedure["keys"])
                    if keys in SHORTCUTS:
                        return keys
        return None


def application(packet: ObservationPacket) -> str:
    active = packet.context.get("active")
    if isinstance(active, Mapping) and isinstance(active.get("class"), str):
        return str(active["class"]).casefold()
    return ""


def active_pid(context: Mapping[str, Any]) -> int | None:
    """Resolve the active window's process from the daemon's client inventory."""
    active, clients = context.get("active"), context.get("clients")
    if not isinstance(active, Mapping) or not isinstance(clients, list):
        return None
    matches = [
        client.get("pid")
        for client in clients
        if isinstance(client, Mapping)
        and client.get("address") == active.get("address")
        and client.get("class") == active.get("class")
    ]
    if len(matches) == 1 and type(matches[0]) is int and matches[0] > 0:
        return matches[0]
    return None


def workflow_identity(
    packet: ObservationPacket, instruction: str, expects: Sequence[Expect]
) -> tuple[str, str, str] | None:
    """Exact task and live process/scene fence for one verified navigation step."""
    active = packet.context.get("active")
    pid = active_pid(packet.context)
    if (
        not isinstance(active, Mapping)
        or packet.target.kind != "window"
        or active.get("address") != packet.target.address
        or pid is None
        or len(expects) != 1
        or not isinstance(expects[0], TitleContains)
        or not isinstance(active.get("title"), str)
        or expects[0].value in active["title"]
    ):
        return None
    try:
        app = _safe_text(application(packet), limit=100)
        _safe_text(instruction, limit=512)
        _safe_text(expects[0].value)
        _safe_text(active["title"])
        proc = Path(f"/proc/{pid}")
        process = proc.stat()
        executable = (proc / "exe").stat()
        identity = (
            pid,
            process.st_ino,
            process.st_ctime_ns,
            executable.st_ino,
            executable.st_mtime_ns,
            executable.st_size,
        )
        task = hashlib.sha256(json.dumps([instruction, expects[0].value]).encode()).hexdigest()
        scene = hashlib.sha256(
            json.dumps([1, identity, scene_fingerprint(packet)]).encode()
        ).hexdigest()
        return app, task, scene
    except OSError, ValueError, TypeError:
        return None

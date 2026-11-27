"""Transactional SQLite store. Integer accounts and double-entry transfers are authoritative."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

MAX_CREDITS = (1 << 63) - 1


class Conflict(ValueError):
    pass


class RateLimited(ValueError):
    def __init__(self, retry_after):
        super().__init__("registration rate limit reached")
        self.retry_after = max(1, int(retry_after))


class Forbidden(PermissionError):
    pass


class NotFound(LookupError):
    pass


class Store:
    def __init__(self, path: str):
        self.path = str(Path(path).expanduser())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.read() as c:
            c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS registration_limits(
                subject TEXT NOT NULL, window INTEGER NOT NULL, count INTEGER NOT NULL,
                PRIMARY KEY(subject,window));
            CREATE INDEX IF NOT EXISTS registration_window ON registration_limits(window);
            CREATE TABLE IF NOT EXISTS actors(
                id TEXT PRIMARY KEY, name TEXT NOT NULL, roles TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL, active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS records(
                kind TEXT NOT NULL,id TEXT NOT NULL,data TEXT NOT NULL,
                PRIMARY KEY(kind,id));
            CREATE TABLE IF NOT EXISTS accounts(
                id TEXT PRIMARY KEY,balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0));
            CREATE TABLE IF NOT EXISTS transfers(
                id TEXT PRIMARY KEY,source TEXT NOT NULL,target TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount>0),reason TEXT NOT NULL,
                task_id TEXT,at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT,
                actor_id TEXT NOT NULL,action TEXT NOT NULL,data TEXT NOT NULL,at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS idempotency(
                actor_id TEXT NOT NULL,action TEXT NOT NULL,key TEXT NOT NULL,
                digest TEXT NOT NULL,result TEXT NOT NULL,
                PRIMARY KEY(actor_id,action,key));
            """)
            c.execute("INSERT OR IGNORE INTO accounts(id) VALUES ('platform')")
            c.execute("INSERT OR IGNORE INTO accounts(id) VALUES ('development')")

    def connect(self):
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=15000")
        return c

    @contextmanager
    def read(self):
        """SQLite's connection context manager commits but does not close."""
        c = self.connect()
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def transaction(self):
        c = self.connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def get(c, kind, ident):
        row = c.execute("SELECT data FROM records WHERE kind=? AND id=?", (kind, ident)).fetchone()
        if row is None:
            raise NotFound(f"{kind} not found")
        return json.loads(row[0])

    @staticmethod
    def put(c, kind, data):
        c.execute(
            "INSERT INTO records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
            (kind, data["id"], json.dumps(data, allow_nan=False, separators=(",", ":"))),
        )
        return data

    @staticmethod
    def all(c, kind):
        return [
            json.loads(r[0])
            for r in c.execute("SELECT data FROM records WHERE kind=? ORDER BY rowid", (kind,))
        ]

    @staticmethod
    def balance(c, account):
        row = c.execute("SELECT balance FROM accounts WHERE id=?", (account,)).fetchone()
        if row and type(row[0]) is not int:
            raise Conflict("account balance is not an exact integer")
        return row[0] if row else 0

    @staticmethod
    def transfer(c, ident, source, target, amount, reason, task_id, at):
        if isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= MAX_CREDITS:
            raise ValueError("amount must be a nonnegative integer number of credits")
        if amount == 0:
            return
        if source == target:
            raise ValueError("transfer accounts must differ")
        existing = c.execute("SELECT * FROM transfers WHERE id=?", (ident,)).fetchone()
        if existing:
            if (
                existing["source"],
                existing["target"],
                existing["amount"],
                existing["reason"],
                existing["task_id"],
            ) != (source, target, amount, reason, task_id):
                raise Conflict("transfer identifier reused with different terms")
            return
        if Store.balance(c, target) > MAX_CREDITS - amount:
            raise Conflict("target balance exceeds exact integer credit limit")
        c.execute("INSERT OR IGNORE INTO accounts(id) VALUES (?)", (target,))
        if source != "issuance":
            changed = c.execute(
                "UPDATE accounts SET balance=balance-? WHERE id=? AND balance>=?", (amount, source, amount)
            ).rowcount
            if not changed:
                raise Conflict("insufficient available credits")
        c.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount, target))
        c.execute(
            "INSERT INTO transfers VALUES (?,?,?,?,?,?,?)",
            (ident, source, target, amount, reason, task_id, at),
        )

    @staticmethod
    def event(c, task_id, actor, action, data, at):
        c.execute(
            "INSERT INTO events(task_id,actor_id,action,data,at) VALUES (?,?,?,?,?)",
            (task_id, actor, action, json.dumps(data, allow_nan=False), at),
        )

"""Versioned, finite-retention moderation metadata. No user-authored text."""
from __future__ import annotations

import asyncio
from contextlib import closing
import logging
import sqlite3
import time


def retention_days(raw):
    try:
        days = int(raw)
        if 1 <= days <= 365:
            return days
    except (ValueError, TypeError):
        pass
    return 30


class ManagementStore:
    def __init__(self, path, days=30):
        self.path = path
        self.days = retention_days(days)
        self._lock = asyncio.Lock()

    def _run(self, operation, args):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete=ON")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("unsupported_schema")
            if not version:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS events (
                      guild INTEGER NOT NULL, key TEXT NOT NULL, at INTEGER NOT NULL,
                      action TEXT NOT NULL, result TEXT NOT NULL, target INTEGER, actor INTEGER,
                      channel INTEGER, message INTEGER, requester INTEGER, kind TEXT, evidence TEXT,
                      reason TEXT, destination INTEGER, card INTEGER, PRIMARY KEY(guild,key));
                    CREATE INDEX IF NOT EXISTS events_time ON events(guild,at);
                    CREATE TABLE IF NOT EXISTS locks (
                      guild INTEGER, channel INTEGER, previous INTEGER, active INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild,channel));
                    PRAGMA user_version=1;
                """)
            db.execute("DELETE FROM events WHERE at < ?", (int(time.time()) - self.days * 86400,))
            return operation(db, *args)

    async def run(self, operation, *args):
        async with self._lock:
            try:
                return await asyncio.to_thread(self._run, operation, args)
            except (ValueError, OSError, sqlite3.Error, OverflowError) as error:
                logging.warning("event=management_store result=failed error_type=%s", type(error).__name__)
                return None

    async def record(self, guild, key, action, result, *, target=None, actor=None, channel=None,
                     message=None, requester=None, kind=None, evidence=None, reason=None,
                     destination=None, card=None, at=None):
        values = (guild, key, int(time.time()) if at is None else at, action, result, target, actor,
                  channel, message, requester, kind, evidence, reason, destination, card)
        def insert(db):
            db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
            return True
        return await self.run(insert)

    async def deletion(self, snapshot, outcome, destination, card, at):
        # Only fields disclosed on the delivered card may enter management history.
        if outcome not in ("sent_full", "sent_metadata_only"):
            return False
        full = outcome == "sent_full"
        attr = snapshot.attribution
        return await self.record(snapshot.guild_id, f"message/{snapshot.message_id}", "delete", outcome,
            target=snapshot.author_id or None, actor=attr.executor_id if full else None,
            channel=snapshot.channel_id, message=snapshot.message_id, requester=attr.requested_by_id if full else None,
            kind=attr.kind if full else None, evidence=attr.status if full else None,
            reason=snapshot.reason_code if snapshot.reason_code in {"profanity","link","link+profanity",
                "blocked_media","spam","moderation","admin_cleanup"} else None,
            destination=destination, card=card, at=int(at.timestamp()))

    async def warning_count(self, guild, target):
        return await self.run(lambda db: db.execute(
            "SELECT COUNT(*) FROM events WHERE guild=? AND target=? AND action='warn' AND result='success'",
            (guild, target)).fetchone()[0])

    async def history(self, guild, readable, *, target=None, actor=None, group=None, offset=0, edit_routes=()):
        where = ["guild=?"]
        args = [guild]
        readable = tuple(readable)
        marks = ",".join("?" for _ in readable) or "NULL"
        where += [f"(channel IS NULL OR channel IN ({marks}))",
                  f"(destination IS NULL OR destination IN ({marks}))"]
        args.extend((*readable, *readable))
        # Apply revocations before filtering and pagination, including the "all" view.
        pairs = tuple(edit_routes)
        if pairs:
            checks = " OR ".join("(channel=? AND destination=?)" for _ in pairs)
            where.append(f"(action!='edit' OR ({checks}))")
            for source, destination in pairs:
                args.extend((source, destination))
        else:
            where.append("action!='edit'")
        if target is not None:
            where.append("target=?")
            args.append(target)
        if actor is not None:
            where.append("(actor=? OR requester=?)")
            args.extend((actor, actor))
        if group == "delete":
            where.append("action='delete'")
        elif group == "auto":
            where.append("action='delete' AND kind='bot_automated'")
        elif group == "edit":
            where.append("action='edit'")
        elif group == "admin":
            where.append("action NOT IN ('delete','edit')")
        args.append(offset)
        query = "SELECT * FROM events WHERE " + " AND ".join(where) + " ORDER BY at DESC,rowid DESC LIMIT 9 OFFSET ?"
        return await self.run(lambda db: [dict(row) for row in db.execute(query, args)])

    async def lock_state(self, guild, channel):
        # A single-row result distinguishes saved inheritance from no saved value.
        return await self.run(lambda db: db.execute(
            "SELECT previous,active FROM locks WHERE guild=? AND channel=?", (guild, channel)).fetchall())

    async def remember_lock(self, guild, channel, previous):
        def reserve(db):
            return db.execute("INSERT OR IGNORE INTO locks(guild,channel,previous) VALUES (?,?,?)", (guild, channel, previous)).rowcount == 1
        return await self.run(reserve)

    async def activate_lock(self, guild, channel):
        def activate(db):
            return db.execute("UPDATE locks SET active=1 WHERE guild=? AND channel=? AND active=0",
                              (guild, channel)).rowcount == 1
        return await self.run(activate)

    async def forget_lock(self, guild, channel):
        def remove(db):
            db.execute("DELETE FROM locks WHERE guild=? AND channel=?", (guild, channel))
            return True
        return await self.run(remove)

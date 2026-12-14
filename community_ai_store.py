"""Metadata-only community AI ledger. Runtime connections never create a database."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


class Unavailable(Exception):
    """A safe, user-facing reason to stop a community job."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


SCHEMA = """
CREATE TABLE consent(guild TEXT, member TEXT, scope TEXT, granted REAL NOT NULL,
                     PRIMARY KEY(guild, member, scope));
CREATE TABLE activation(guild TEXT PRIMARY KEY, since REAL NOT NULL);
CREATE TABLE publication(guild TEXT, period TEXT, channel TEXT NOT NULL,
    status TEXT NOT NULL, ai_attempts INTEGER NOT NULL DEFAULT 0,
    message TEXT, updated REAL NOT NULL, error TEXT, PRIMARY KEY(guild, period));
CREATE TABLE preview(guild TEXT, period TEXT, PRIMARY KEY(guild, period));
CREATE TABLE usage(guild TEXT, kind TEXT, subject TEXT, stamp REAL NOT NULL,
                   count INTEGER NOT NULL, PRIMARY KEY(guild, kind, subject));
CREATE INDEX usage_age ON usage(stamp);
CREATE TABLE post(guild TEXT, target TEXT, channel TEXT, message TEXT, stamp REAL NOT NULL,
                  PRIMARY KEY(guild, target, channel, message));
CREATE INDEX post_age ON post(stamp);
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, path):
        self.path = Path(path).absolute()

    def initialize(self):
        # Exclusive creation also protects damaged/zero-byte and future-version ledgers.
        self.path.touch(exist_ok=False)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0.1)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise sqlite3.DatabaseError("unsupported_schema")
            yield db

    def consents(self, guild, scope, target=None):
        with self.transaction() as db:
            sql = "SELECT member, granted FROM consent WHERE guild=? AND scope=?"
            args = [str(guild), scope]
            if target is not None:
                sql += " AND member=?"
                args.append(str(target))
            return {int(r[0]): r[1] for r in db.execute(sql, args)}

    def consent(self, guild, member, scopes, now, enable):
        with self.transaction() as db:
            for scope in scopes:
                key = (str(guild), str(member), scope)
                if enable:
                    db.execute("INSERT OR IGNORE INTO consent VALUES (?,?,?,?)", (*key, now))
                else:
                    db.execute("DELETE FROM consent WHERE guild=? AND member=? AND scope=?", key)

    def activate(self, guild, now):
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO activation VALUES (?,?)", (str(guild), now))
            return db.execute("SELECT since FROM activation WHERE guild=?", (str(guild),)).fetchone()[0]

    def retain(self, now):
        with self.transaction() as db:
            db.execute("DELETE FROM usage WHERE stamp<=?", (now - 120 * 86400,))
            db.execute("DELETE FROM post WHERE stamp<=?", (now - 90 * 86400,))

    def news(self, guild, period=None):
        with self.transaction() as db:
            if period is None:
                return db.execute("SELECT * FROM publication WHERE guild=? ORDER BY updated DESC LIMIT 1",
                                  (str(guild),)).fetchone()
            return db.execute("SELECT * FROM publication WHERE guild=? AND period=?",
                              (str(guild), period)).fetchone()

    def latest_published(self, guild):
        with self.transaction() as db:
            return db.execute("SELECT MAX(period) FROM publication WHERE guild=? AND status='published'",
                              (str(guild),)).fetchone()[0]

    def reserve_news(self, guild, period, channel, now, *, preview, manual):
        key = (str(guild), period)
        with self.transaction() as db:
            if preview:
                inserted = db.execute("INSERT OR IGNORE INTO preview VALUES (?,?)", key).rowcount
            else:
                inserted = db.execute("""INSERT OR IGNORE INTO publication
                    (guild,period,channel,status,updated) VALUES (?,?,?,'reserved',?)""",
                    (*key, str(channel), now)).rowcount
                if not inserted and manual:
                    inserted = db.execute("""UPDATE publication SET status='reserved', updated=?, channel=?, error=NULL
                        WHERE guild=? AND period=? AND status='held'""",
                        (now, str(channel), *key)).rowcount
            if not inserted:
                raise Unavailable("duplicate", "이미 처리한 호예요. !신문 상태에서 확인해 주세요.")

    def use_news_ai(self, guild, period):
        with self.transaction() as db:
            return bool(db.execute("""UPDATE publication SET ai_attempts=1 WHERE guild=? AND period=?
                AND status='reserved' AND ai_attempts=0""", (str(guild), period)).rowcount)

    def transition(self, guild, period, old, new, now, *, message=None, error=None):
        with self.transaction() as db:
            if not db.execute("""UPDATE publication SET status=?, updated=?, message=?, error=?
                    WHERE guild=? AND period=? AND status=?""",
                    (new, now, str(message) if message else None, error, str(guild), period, old)).rowcount:
                raise Unavailable("state_changed", "발행 상태가 바뀌어 작업을 중단했어요.")

    def recover(self, guild, now):
        with self.transaction() as db:
            db.execute("""UPDATE publication SET status='held',error='interrupted',updated=?
                          WHERE guild=? AND status='reserved'""", (now, str(guild)))
            db.execute("""UPDATE publication SET status='uncertain',error='send_unknown'
                          WHERE guild=? AND status='sending'""", (str(guild),))
            return db.execute("SELECT * FROM publication WHERE guild=? AND status='uncertain'",
                              (str(guild),)).fetchall()

    def gate(self, guild, keys, now):
        """Atomically test successful-card cooldowns and reserve the short lookup cooldowns."""
        with self.transaction() as db:
            for kind, subject, seconds in keys:
                row = db.execute("SELECT stamp FROM usage WHERE guild=? AND kind=? AND subject=?",
                                 (str(guild), kind, str(subject))).fetchone()
                if row and now - row[0] < seconds:
                    raise Unavailable("quota_denied", "최근 요청이 있어요. 제한 시간이 지난 뒤 다시 시도해 주세요.")
            for kind, subject, _ in keys:
                if kind.startswith("lookup"):
                    db.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?,?,1)",
                               (str(guild), kind, str(subject), now))

    def daily_attempt(self, guild, day, now, limit):
        with self.transaction() as db:
            if not db.execute("""INSERT INTO usage VALUES (?,'daily',?,?,1)
                ON CONFLICT(guild,kind,subject) DO UPDATE SET count=count+1,stamp=excluded.stamp
                WHERE count<?""", (str(guild), day, now, limit)).rowcount:
                raise Unavailable("quota_denied", "오늘의 서버 분석 한도를 모두 사용했어요.")

    def finish_lookup(self, guild, requester, target, now):
        with self.transaction() as db:
            for kind, user in (("lookup_request", requester), ("lookup_target", target)):
                db.execute("UPDATE usage SET stamp=? WHERE guild=? AND kind=? AND subject=?",
                           (now, str(guild), kind, str(user)))

    def record_post(self, guild, target, requester, channel, message, now, success):
        with self.transaction() as db:
            db.execute("INSERT INTO post VALUES (?,?,?,?,?)",
                       (str(guild), str(target), str(channel), str(message), now))
            if success:
                for kind, subject in (("target", target), ("requester", requester)):
                    db.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?,?,1)",
                               (str(guild), kind, str(subject), now))

    def posts(self, guild, target):
        with self.transaction() as db:
            return db.execute("SELECT channel,message FROM post WHERE guild=? AND target=?",
                              (str(guild), str(target))).fetchall()

    def forget_post(self, guild, target, channel, message):
        with self.transaction() as db:
            db.execute("DELETE FROM post WHERE guild=? AND target=? AND channel=? AND message=?",
                       tuple(map(str, (guild, target, channel, message))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="새 영속 볼륨에 커뮤니티 AI 원장을 최초 1회 생성")
    parser.add_argument("--init", type=Path, required=True)
    Store(parser.parse_args().init).initialize()

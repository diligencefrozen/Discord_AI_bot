"""Correlate bounded deletion bursts with Discord's aggregate audit entries."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic

import discord


@dataclass(frozen=True)
class DeletionAttribution:
    kind: str = "unknown"
    status: str = "unavailable"
    executor_id: int | None = None
    requested_by_id: int | None = None
    entry_id: int | None = None


UNKNOWN = DeletionAttribution()
AMBIGUOUS = DeletionAttribution(status="ambiguous")


@dataclass
class Batch:
    requests: list = field(default_factory=list)
    gateway: dict = field(default_factory=dict)
    incomplete: bool = False
    truncated: bool = False
    final_read: bool = False


class DeletionMatcher:
    """Two shared REST reads per guild/action burst. Gateway entries supplement REST."""
    def __init__(self, *, delay=1.25, clock=monotonic):
        self.delay = delay
        self.clock = clock
        self.pending = {}
        self.counts = OrderedDict()
        self.cooldown = {}
        self.resume_after = 0
        self.early = OrderedDict()
        self.unidentified = OrderedDict()

    def reset(self):
        for batch in self.pending.values():
            batch.incomplete = True
        self.counts.clear()
        self.cooldown.clear()
        self.early.clear()
        self.unidentified.clear()
        self.resume_after = self.clock() + 5

    def observe(self, entry):
        if entry.action not in (discord.AuditLogAction.message_delete, discord.AuditLogAction.message_bulk_delete):
            return
        key = (entry.guild.id, entry.action)
        batch = self.pending.get(key)
        if batch is None:
            self.early[key, entry.id] = (self.clock(), entry)
            while len(self.early) > 128:
                self.early.popitem(last=False)
        else:
            if len(batch.gateway) < 32:
                batch.gateway[entry.id] = entry
            else:
                batch.incomplete = True

    async def match(self, guild, channel, author, ids, when, *, bulk=False):
        if (not ids or not getattr(getattr(getattr(guild, "me", None), "guild_permissions", None), "view_audit_log", False)):
            return UNKNOWN
        if not bulk and (type(author) is not int or author <= 0):
            # A simultaneous uncached deletion could be the actual audit target.
            self.unidentified[guild.id, channel] = self.clock()
            self.unidentified.move_to_end((guild.id, channel))
            while len(self.unidentified) > 256:
                self.unidentified.popitem(last=False)
            return UNKNOWN
        action = discord.AuditLogAction.message_bulk_delete if bulk else discord.AuditLogAction.message_delete
        key = (guild.id, action)
        if max(self.resume_after, self.cooldown.get(key, 0)) > self.clock():
            return UNKNOWN
        batch = self.pending.get(key)
        if batch is None:
            batch = self.pending[key] = Batch()
            for token, (received, entry) in list(self.early.items()):
                if self.clock() - received > 5:
                    del self.early[token]
                elif token[0] == key:
                    batch.gateway[entry.id] = entry
                    del self.early[token]
            asyncio.create_task(self._resolve(guild, action, batch))
        if batch.final_read:
            batch.incomplete = True
            return UNKNOWN
        if len(batch.requests) >= 64:
            batch.incomplete = True
            return UNKNOWN
        result = asyncio.get_running_loop().create_future()
        batch.requests.append((channel, author, ids, when, result))
        return await result

    async def _resolve(self, guild, action, batch):
        key = (guild.id, action)
        evidence = {}
        try:
            async with asyncio.timeout(4):
                for read in range(2):
                    if read:
                        await asyncio.sleep(self.delay)
                        batch.final_read = True
                    entries = [e async for e in guild.audit_logs(action=action, limit=32)]
                    if len(entries) == 32:
                        batch.truncated = True
                        if (datetime.now(timezone.utc) - entries[-1].created_at).total_seconds() <= 5:
                            batch.incomplete = True
                    merged = dict(batch.gateway)
                    merged.update({e.id: e for e in entries})
                    for entry in merged.values():
                        self._sample(guild, action, entry, evidence)
            if not batch.incomplete and guild.me.guild_permissions.view_audit_log:
                self._assign(guild, action, batch, evidence)
        except Exception:
            self.cooldown[key] = self.clock() + 10
        finally:
            for *_, future in batch.requests:
                if not future.done():
                    future.set_result(UNKNOWN)
            self.pending.pop(key, None)

    def _sample(self, guild, action, entry, evidence):
        if entry.guild.id != guild.id or entry.action != action:
            raise ValueError("audit_scope")
        bulk = action == discord.AuditLogAction.message_bulk_delete
        target = entry.target
        channel = target.id if bulk else entry.extra.channel.id
        author = None if bulk else target.id
        count = entry.extra.count
        if type(count) is not int or count <= 0:
            raise ValueError("audit_count")
        now = datetime.now(timezone.utc)
        previous = self.counts.get((guild.id, entry.id))
        if previous and count < previous[0]:
            raise ValueError("audit_regression")
        # New entries have a creation time. Only a recent *observation* of
        # the previous count can date an increment on an older entry.
        if previous is None:
            delta = count
            start = entry.created_at
            uncertain = (now - start).total_seconds() > 5
        else:
            delta = count - previous[0]
            start = previous[1]
            uncertain = delta > 0 and (now - start).total_seconds() > 5
        if delta:
            old = evidence.get(entry.id)
            evidence[entry.id] = (entry, channel, author, delta + (old[3] if old else 0),
                                  old[4] if old else start, uncertain or bool(old and old[5]))
        self.counts[guild.id, entry.id] = (count, now)
        self.counts.move_to_end((guild.id, entry.id))
        while len(self.counts) > 4096:
            self.counts.popitem(last=False)

    def _assign(self, guild, action, batch, evidence):
        requests = batch.requests
        bulk = action == discord.AuditLogAction.message_bulk_delete
        now = datetime.now(timezone.utc)
        for channel, author, ids, when, future in requests:
            if future.done():
                continue
            competition = sum(c == channel and (bulk or a == author or not a)
                              for c, a, *_ in requests)
            candidates = [row for row in evidence.values()
                          if row[1] == channel and (bulk or row[2] == author)]
            value = UNKNOWN
            unknown_at = self.unidentified.get((guild.id, channel))
            concurrent_unknown = not bulk and unknown_at is not None and self.clock() - unknown_at <= 5
            if concurrent_unknown or competition != 1 or len(candidates) > 1:
                value = AMBIGUOUS
            elif abs((now - when).total_seconds()) <= 5:
                if not candidates and not bulk and not batch.truncated:
                    value = DeletionAttribution("self_deleted_likely", "inferred", author)
                elif candidates:
                    entry, _, _, delta, start, uncertain = candidates[0]
                    actor = entry.user
                    if (not uncertain and delta == len(ids) and abs((start - when).total_seconds()) <= 5
                            and actor and actor.id != guild.me.id and isinstance(getattr(actor, "bot", None), bool)):
                        kind = "external_bot" if actor.bot else "moderator_direct"
                        value = DeletionAttribution(kind, "audit_match", actor.id, entry_id=entry.id)
            future.set_result(value)

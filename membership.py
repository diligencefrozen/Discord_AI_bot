"""Public greetings. All event correlation is short-lived and process-local."""
import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import logging
import os
from time import monotonic

import discord


def greeting_channels(raw):
    result = {}
    try:
        for pair in raw.split(",") if raw.strip() else ():
            ids = pair.strip().split(":")
            if len(ids) != 2 or not all(s.isascii() and s.isdecimal() and 0 < int(s) < 2**64 for s in ids):
                raise ValueError
            guild, channel = map(int, ids)
            if guild in result:
                raise ValueError
            result[guild] = channel
    except ValueError:
        logging.warning("event=greeting_config result=invalid")
        return {}
    return result


class MembershipGreetings:
    def __init__(self, channels, excluded, *, delay=1.5, clock=monotonic):
        self.channels = channels
        self.excluded = set(excluded)
        self.delay, self.clock = delay, clock
        self.events = OrderedDict()
        self.forced = OrderedDict()
        self.join_times = OrderedDict()
        self.lookups = asyncio.Semaphore(4)
        self._expires = None
        self._sending = {}
        self._departures = {}

    def _expire(self):
        self._expires = None
        now = self.clock()
        for table in (self.events, self.forced, self.join_times):
            while table and now - next(iter(table.values()))[0] >= 30:
                table.popitem(last=False)
        if self.events or self.forced or self.join_times:
            self._expires = asyncio.get_running_loop().call_later(5, self._expire)

    def _put(self, table, key, value):
        now = self.clock()
        if self._expires is None:
            self._expires = asyncio.get_running_loop().call_later(30, self._expire)
        table[key] = (now, value)
        table.move_to_end(key)
        while len(table) > 4096 or now - next(iter(table.values()))[0] > 30:
            table.popitem(last=False)

    def _recent(self, table, key):
        item = table.get(key)
        return item[1] if item and self.clock() - item[0] <= 30 else None

    def force(self, guild_id, user_id, at=None):
        key = (guild_id, user_id)
        if guild_id in self.channels:
            timestamp = at or datetime.now(timezone.utc)
            joined = self._recent(self.join_times, key)
            if not joined or timestamp >= joined:
                self._put(self.forced, key, timestamp)
                if key in self._departures:
                    self._departures[key].set()

    def destination(self, guild):
        channel_id = self.channels.get(guild.id)
        if not channel_id:
            return None
        channel = guild.get_channel(channel_id)
        if (channel_id in self.excluded or str(channel_id) == os.getenv("MOD_LOG_CHANNEL_ID", "").strip()
                or not isinstance(channel, discord.TextChannel) or channel.id != channel_id or channel.guild.id != guild.id or not guild.me
                or not channel.permissions_for(guild.default_role).view_channel
                or any(override.view_channel is False for role, override in channel.overwrites.items()
                       if role != guild.default_role)):
            return None
        perms = channel.permissions_for(guild.me)
        return channel if perms.view_channel and perms.send_messages else None

    async def _departure(self, guild, key, when, joined):
        await asyncio.sleep(self.delay)
        if not getattr(getattr(guild.me, "guild_permissions", None), "view_audit_log", False):
            return "님이 서버를 나가셨습니다."
        try:
            async with asyncio.timeout(2.5), self.lookups:
                since = max(when - timedelta(seconds=6), joined) if joined else when - timedelta(seconds=6)
                entries = [e async for e in guild.audit_logs(after=since, oldest_first=False, limit=24)]
                for entry in entries:
                    if entry.action in (discord.AuditLogAction.kick, discord.AuditLogAction.ban):
                        if getattr(entry.target, "id", None) == key[1]:
                            return None
                        if entry.target is None:
                            return "님이 서버를 나가셨습니다."
                if len(entries) < 24 and all(e.action != discord.AuditLogAction.member_prune for e in entries):
                    return "님, 다음에 또 뵈어요."
        except Exception:
            logging.info("event=greeting_audit result=unavailable guild_id=%s", guild.id)
        return "님이 서버를 나가셨습니다."

    async def event(self, guild, user, *, joining):
        if not guild or guild.id not in self.channels or user.bot or user.id == getattr(guild.me, "id", None):
            return
        key = (guild.id, user.id)
        previous = self._recent(self.events, key)
        if previous and previous[0] == joining:
            return
        when = datetime.now(timezone.utc)
        self._put(self.events, key, (joining, when))
        if joining:
            self.forced.pop(key, None)
            self._departures.pop(key, None)
            self._put(self.join_times, key, when)
        if not self.destination(guild):
            logging.info("event=greeting result=channel_unavailable guild_id=%s", guild.id)
            return
        joined = self._recent(self.join_times, key)
        suppressed = asyncio.Event()
        if not joining:
            if self._recent(self.forced, key):
                return
            self._departures[key] = suppressed
        previous_send = self._sending.get(key)
        done = self._sending[key] = asyncio.Event()
        try:
            if previous_send:
                await previous_send.wait()
            suffix = "님, 환영합니다!" if joining else await self._departure(guild, key, when, joined)
            channel = self.destination(guild)
            if not channel or suffix is None or suppressed.is_set():
                return
            name = discord.utils.escape_markdown(discord.utils.escape_mentions(user.display_name), ignore_links=False)
            await channel.send(name + suffix, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logging.warning("event=greeting result=send_failed guild_id=%s", guild.id)
        finally:
            done.set()
            if self._sending.get(key) is done:
                self._sending.pop(key)
            if self._departures.get(key) is suppressed:
                self._departures.pop(key)

"""Explicitly approved private edit cards, independent of edit moderation."""
from collections import OrderedDict
from datetime import datetime, timezone
import logging

import discord

from deletion_audit import _text, evaluate_public_destination, private_destination_reason


def approved_edits(raw, excluded):
    routes = {}
    try:
        for item in raw.split(",") if raw.strip() else ():
            parts = item.strip().split(":")
            if len(parts) != 3 or not all(s.isascii() and s.isdecimal() and 0 < int(s) < 2**63 for s in parts):
                raise ValueError
            guild, source, destination = map(int, parts)
            if (guild, source) in routes or source == destination or source in excluded or destination in excluded:
                raise ValueError
            routes[guild, source] = destination
    except ValueError:
        logging.warning("event=edit_record_config result=invalid")
        return {}
    return routes


class EditRecords:
    def __init__(self, routes, store):
        self.routes = routes
        self.store = store
        self.seen = OrderedDict()

    def destination(self, guild, source_id):
        destination_id = self.routes.get((guild.id, source_id))
        if not destination_id:
            return None
        source = guild.get_channel(source_id)
        destination = guild.get_channel(destination_id)
        if (not source or source.id != source_id or not destination or destination.id != destination_id
                or private_destination_reason(destination, guild.id)
                or not evaluate_public_destination(source, destination, guild.id).allowed):
            return None
        return destination

    async def raw(self, guild, payload):
        # discord.py dispatches raw for both paths with the pre-edit copy, if cached.
        if not guild or guild.id != payload.guild_id or (guild.id, payload.channel_id) not in self.routes:
            return
        data, before = payload.data, payload.cached_message
        after = payload.message
        edited = after.edited_at
        if (not data.get("edited_timestamp") or not isinstance(data.get("content"), str)
                or not edited or after.id != payload.message_id or after.channel.id != payload.channel_id
                or getattr(after.guild, "id", None) != guild.id or after.author.bot or after.webhook_id
                or after.content != data["content"] or not after.author.id):
            return
        if before and (before.id != after.id or before.channel.id != after.channel.id
                       or before.author.id != after.author.id or before.content == after.content
                       or (before.edited_at and before.edited_at >= edited)):
            return
        # An uncached preview refresh can carry a stale edited_timestamp.
        if not before and abs((datetime.now(timezone.utc) - edited).total_seconds()) > 5:
            return
        key = (guild.id, after.id, edited)
        if key in self.seen:
            return
        destination = self.destination(guild, payload.channel_id)
        if not destination:
            return
        self.seen[key] = None
        while len(self.seen) > 2048:
            self.seen.popitem(last=False)
        embed = discord.Embed(title="메시지 수정 기록",
            description=f"작성자 <@{after.author.id}> · <#{after.channel.id}>", timestamp=edited)
        original = (_text(before.content) or "본문 없음") if before else "수정 전 내용을 확인할 수 없습니다."
        embed.add_field(name="수정 전", value=original, inline=False)
        embed.add_field(name="수정 후", value=_text(after.content) or "본문 없음", inline=False)
        try:
            card = await destination.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            await self.store.record(guild.id, f"edit/{after.id}/{edited.isoformat()}", "edit", "success",
                target=after.author.id, channel=after.channel.id, message=after.id,
                destination=destination.id, card=card.id, at=int(edited.timestamp()))
        except Exception:
            logging.warning("event=edit_record result=failed guild_id=%s", guild.id)

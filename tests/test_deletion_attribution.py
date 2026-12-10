import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest

import discord
from deletion_attribution import DeletionMatcher
from deletion_audit import DeletionAuditService
from test_deletion_audit import message, reader_pair, raw


class MatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.matcher = DeletionMatcher(delay=0.001)
        self.now = datetime.now(timezone.utc)
        self.entries = []
        self.reads = 0
        async def logs(**kwargs):
            self.reads += 1
            for entry in self.entries:
                yield entry
        self.guild = NS(id=1, me=NS(id=99, guild_permissions=NS(view_audit_log=True)), audit_logs=logs)

    def entry(self, *, actor=5, bot=False, count=1, age=0, bulk=False, entry_id=50):
        return NS(id=entry_id, guild=self.guild, created_at=self.now-timedelta(seconds=age),
                  action=discord.AuditLogAction.message_bulk_delete if bulk else discord.AuditLogAction.message_delete,
                  target=NS(id=9 if bulk else 7), user=NS(id=actor, bot=bot), extra=NS(count=count, channel=NS(id=9)))

    async def match(self, ids=(8,), author=7, bulk=False):
        return await self.matcher.match(self.guild, 9, author, ids, self.now, bulk=bulk)

    async def test_empty_complete_reads_only_infer_self(self):
        self.assertEqual((await self.match()).kind, "self_deleted_likely")
        self.assertEqual(self.reads, 2)
        self.guild.me.guild_permissions.view_audit_log = False
        self.assertEqual((await self.match()).kind, "unknown")
        self.assertEqual((await self.match(author=0)).kind, "unknown")

    async def test_late_external_bot_and_no_invented_requester(self):
        entry = self.entry(bot=True)
        async def delayed(**kwargs):
            self.reads += 1
            if self.reads == 2:
                yield entry
        self.guild.audit_logs = delayed
        result = await self.match()
        self.assertEqual((result.kind, result.executor_id, result.requested_by_id), ("external_bot", 5, None))

    async def test_old_entry_needs_observed_increment(self):
        entry = self.entry(age=3600, count=24)
        self.entries = [entry]
        self.assertEqual((await self.match()).kind, "unknown")
        entry.extra.count += 1
        self.assertEqual((await self.match((9,))).kind, "moderator_direct")
        self.assertNotEqual((await self.match((10,))).executor_id, 5)

    async def test_competing_events_entries_and_bulk_count(self):
        self.entries = [self.entry()]
        pair = await asyncio.gather(self.match((1,)), self.match((2,)))
        self.assertTrue(all(r.status == "ambiguous" for r in pair))
        self.entries = [self.entry(entry_id=51), self.entry(entry_id=52, actor=6)]
        self.assertEqual((await self.match()).status, "ambiguous")
        self.entries = [self.entry(entry_id=54, bulk=True, count=2)]
        self.assertEqual((await self.match((4, 5), bulk=True)).kind, "moderator_direct")
        self.entries = [self.entry(entry_id=55, bulk=True, count=4)]
        self.assertIsNone((await self.match((6, 7), bulk=True)).executor_id)

    async def test_read_error_backs_off(self):
        async def limited(**kwargs):
            self.reads += 1
            raise RuntimeError("429")
            yield
        self.guild.audit_logs = limited
        for _ in range(2):
            self.assertEqual((await self.match()).kind, "unknown")
        self.assertEqual(self.reads, 1)

    async def test_gateway_before_matching_and_disconnect(self):
        self.matcher.observe(self.entry())
        self.assertEqual((await self.match()).executor_id, 5)
        self.matcher.reset()
        self.assertEqual((await self.match()).kind, "unknown")

    async def test_authenticated_cleanup_records_bot_only_after_http_success(self):
        source, destination, _ = reader_pair()
        audit = DeletionAuditService({11: 20}, {11: source, 20: destination}.get)
        msg = message()
        msg.guild, msg.channel = source.guild, source

        async def gateway_first():
            await audit.on_message_delete(msg)
            destination.send.assert_not_awaited()

        msg.delete.side_effect = gateway_first
        await audit.delete(msg, reason="admin_cleanup", requested_by_id=77)
        await audit.on_raw_message_delete(raw())
        destination.send.assert_awaited_once()
        card = destination.send.call_args.kwargs["embed"]
        self.assertIn("**작성자:** <@50>", card.description)
        self.assertIn("**삭제자:** <@99>", card.description)
        self.assertIn("**삭제 요청:** <@77>", card.description)
        self.assertEqual(audit.cache.get(1, msg.id).attribution.kind, "moderator_via_bot")

    async def test_cached_raw_race_matches_once_and_real_bulk_uses_one_batch(self):
        source, dest, _ = reader_pair()
        guild = source.guild
        guild.me.guild_permissions.view_audit_log = True
        guild.audit_logs = self.guild.audit_logs
        audit = DeletionAuditService({11:20}, {11:source, 20:dest}.get, guild_resolver=lambda _: guild)
        audit.matcher = self.matcher
        msg = message()
        msg.guild, msg.channel = guild, source
        entry = self.entry()
        entry.target.id, entry.extra.channel.id = 50, 11
        self.entries = [entry]
        await asyncio.gather(audit.on_message_delete(msg), audit.on_raw_message_delete(raw(cached_message=msg)))
        dest.send.assert_awaited_once()
        self.assertIn("<@5> (감사 로그 확인)", dest.send.call_args.kwargs["embed"].description)
        bulk = self.entry(bulk=True, count=2, entry_id=51)
        bulk.target.id = 11
        self.entries = [bulk]
        await audit.on_raw_bulk_message_delete(NS(guild_id=1, channel_id=11, message_ids={101, 102}, cached_messages=[]))
        self.assertEqual(dest.send.await_count, 3)
        self.assertEqual(self.reads, 4)
        for call in dest.send.call_args_list[1:]:
            self.assertIn("<@5> (감사 로그 확인)", call.kwargs["embed"].description)

    async def test_mismatched_cached_identity_never_reuses_another_payload(self):
        source, destination, _ = reader_pair()
        audit = DeletionAuditService({11: 20}, {11: source, 20: destination}.get)
        msg = message()
        msg.guild, msg.channel = source.guild, source
        for change in ({"guild_id": 7}, {"channel_id": 12}, {"message_id": msg.id+1}):
            await audit.on_raw_message_delete(raw(cached_message=msg, **change))
        destination.send.assert_not_awaited()

    async def test_missing_author_competes_with_known_author_in_same_channel(self):
        self.entries = [self.entry()]
        known, missing = await asyncio.gather(self.match((8,)), self.match((9,), author=None))
        self.assertEqual(known.status, "ambiguous")
        self.assertEqual(missing.kind, "unknown")

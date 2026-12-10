import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord
from membership import MembershipGreetings, greeting_channels


class GreetingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = MembershipGreetings({1: 8}, {10}, delay=0)
        self.channel = MagicMock(spec=discord.TextChannel, id=8)
        self.channel.send = AsyncMock()
        self.channel.overwrites = {}
        self.perms = NS(view_channel=True, send_messages=True)
        self.channel.permissions_for.return_value = self.perms
        async def empty(**kwargs):
            for item in self.entries:
                yield item
        self.entries = []
        self.guild = NS(id=1, me=NS(id=99, guild_permissions=NS(view_audit_log=True)),
                        get_channel=lambda _: self.channel, default_role=object(), audit_logs=empty)
        self.channel.guild = self.guild
        self.user = NS(id=3, bot=False, display_name="**별명** @everyone")

    async def emit(self, joining):
        await self.svc.event(self.guild, self.user, joining=joining)

    async def test_join_leave_and_real_rejoin(self):
        for state in (True, True, False, False, True, False):
            await self.emit(state)
        calls = self.channel.send.await_args_list
        self.assertEqual(len(calls), 4)
        self.assertIn("환영합니다", calls[0].args[0])
        self.assertIn("다음에 또", calls[-1].args[0])
        self.assertNotIn("@everyone", calls[0].args[0])
        self.assertEqual(calls[0].kwargs["allowed_mentions"].to_dict()["parse"], [])

    async def test_neutral_without_permissions_and_forced_removal(self):
        self.guild.me.guild_permissions.view_audit_log = False
        await self.emit(False)
        self.assertIn("나가셨습니다", self.channel.send.call_args.args[0])
        await self.emit(True)
        self.svc.force(1, 3)
        await self.emit(False)
        self.assertEqual(self.channel.send.await_count, 2)
        self.guild.me.guild_permissions.view_audit_log = True
        await self.emit(True)
        self.entries = [NS(action=discord.AuditLogAction.kick, target=self.user)]
        await self.emit(False)
        self.assertEqual(self.channel.send.await_count, 3)

    async def test_destinations_and_bot_exclusions(self):
        self.assertEqual(greeting_channels("1:8,2:9"), {1:8, 2:9})
        self.assertEqual(greeting_channels("1:8,1:9"), {})
        self.user.bot = True
        await self.emit(True)
        self.user.bot = False
        for mode in ("private", "no_send", "foreign", "log", "unset"):
            self.perms.view_channel = mode != "private"
            self.perms.send_messages = mode != "no_send"
            self.channel.guild = NS(id=2) if mode == "foreign" else self.guild
            self.svc.channels = {} if mode == "unset" else {1:10 if mode == "log" else 8}
            self.svc.events.clear()
            await self.emit(True)
        self.channel.send.assert_not_awaited()

    async def test_ban_during_departure_send_failure_and_no_replay(self):
        leaving = asyncio.create_task(self.emit(False))
        await asyncio.sleep(0)
        self.svc.force(1, 3)
        await leaving
        self.channel.send.assert_not_awaited()
        self.channel.send.side_effect = RuntimeError("untrusted payload")
        with self.assertLogs(level="WARNING") as logs:
            await self.emit(True)
        self.assertNotIn("untrusted payload", str(logs.output))
        await self.emit(True)
        self.channel.send.assert_awaited_once()

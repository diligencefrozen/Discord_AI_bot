import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from admin_context import register_context_menus
from admin_service import AdminActionError, AdminService, HistoryView, send_member_actions
from bot_ui import AdminPanelView
from deletion_attribution import DeletionAttribution
from deletion_audit import build_deletion_embed, build_metadata_deletion_embed
from edit_records import EditRecords, approved_edits
from management_store import ManagementStore
from test_admin_service import context
from test_deletion_ui import snapshot


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "management.sqlite3"
        self.service = AdminService()
        self.store = self.service.store = ManagementStore(self.path)
        self.interaction, self.target, self.members = context()
        self.guild = self.interaction.guild
        self.channel = self.interaction.channel
        self.guild.channels = [self.channel]
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)

    async def test_warning_restart_retention_no_reason_and_server_isolation(self):
        request = await self.service.prepare(self.interaction, "warn", target_id=20, reason="SECRET")
        await self.service.execute(self.interaction, request)
        second = ManagementStore(self.path)
        await second.record(100, "expired", "warn", "success", target=20, actor=10, at=int(time.time())-31*86400)
        self.assertEqual(await second.warning_count(100, 20), 1)
        self.assertEqual(await second.warning_count(101, 20), 0)
        self.assertNotIn(b"SECRET", self.path.read_bytes())
        records = await second.history(100, [], target=20, actor=10)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["action"], "warn")
        self.assertEqual(await second.history(100, [], actor=99), [])

    async def test_private_metadata_and_full_card_disclosure(self):
        attr = DeletionAttribution("moderator_via_bot", "internal_success", 999, 888)
        item = replace(snapshot(), attribution=attr, content="SECRET")
        full = build_deletion_embed(item).description
        self.assertIn("**삭제자:** <@999>", full)
        self.assertIn("**삭제 요청:** <@888>", full)
        limited = str(build_metadata_deletion_embed(item).to_dict())
        for token in ("<@999>", "<@888>", "SECRET"):
            self.assertNotIn(token, limited)
        await self.store.deletion(item, "sent_metadata_only", 123, 77, datetime.now(timezone.utc))
        self.assertEqual(await self.store.history(item.guild_id, [123]), [])
        row, = await self.store.history(item.guild_id, [123, item.channel_id])
        self.assertIsNone(row["actor"])
        self.assertIsNone(row["requester"])
        self.assertNotIn(b"SECRET", self.path.read_bytes())

    async def test_direct_actions_deduplicate_and_ignore_self_echo(self):
        event = NS(id=456, guild=self.guild, action=discord.AuditLogAction.kick, user_id=10,
                   target=self.target, reason="SECRET", created_at=datetime.now(timezone.utc))
        await asyncio.gather(self.service.discord_action(event), self.service.discord_action(event))
        event.id, event.user_id, event.reason = 457, 99, "Doribot kick; actor=10"
        await self.service.discord_action(event)
        self.assertEqual(len(await self.store.history(100, [])), 1)
        self.assertNotIn(b"SECRET", self.path.read_bytes())

    async def test_restore_each_previous_state_and_keep_other_fields(self):
        for prior in (None, True, False):
            current = self.channel.overwrites_for.return_value
            current.send_messages = prior
            lock = await self.service.prepare(self.interaction, "lock")
            await self.service.execute(self.interaction, lock)
            current.send_messages = False
            current.attach_files = False
            self.service.store = ManagementStore(self.path)
            restore = await self.service.prepare(self.interaction, "restore")
            await self.service.execute(self.interaction, restore)
            applied = self.channel.set_permissions.call_args.kwargs["overwrite"]
            self.assertIs(applied.send_messages, prior)
            self.assertIs(applied.attach_files, False)
            self.assertEqual(await self.store.lock_state(100, 200), [])

    async def test_conflict_and_permission_recheck(self):
        await self.store.remember_lock(100, 200, True)
        await self.store.activate_lock(100, 200)
        current = self.channel.overwrites_for.return_value
        current.send_messages = False
        restore = await self.service.prepare(self.interaction, "restore")
        current.send_messages = None
        with self.assertRaises(AdminActionError) as failure:
            await self.service.execute(self.interaction, restore)
        self.assertEqual(failure.exception.code, "permission_changed")
        self.members[99].guild_permissions.manage_roles = False
        with self.assertRaises(AdminActionError) as failure:
            await self.service.prepare(self.interaction, "restore")
        self.assertEqual(failure.exception.code, "bot_permission_missing")
        self.channel.set_permissions.assert_not_awaited()

    async def test_failed_storage_cannot_confirm_warning_or_lock(self):
        self.service.store = ManagementStore(self.path.parent)
        for action, target in (("warn", 20), ("lock", None)):
            request = await self.service.prepare(self.interaction, action, target_id=target)
            with self.assertRaises(AdminActionError):
                await self.service.execute(self.interaction, request)
        self.channel.set_permissions.assert_not_awaited()

    async def test_screen_back_and_private_history(self):
        interaction = self.interaction
        interaction.extras = {}
        interaction.message = NS(flags=NS(ephemeral=True), content="서버 관리")
        interaction.data = {"custom_id": "admin:config"}
        view = AdminPanelView(action_service=AsyncMock(), actor_id=10, guild_id=100)
        await view._button_callback(interaction)
        page = interaction.response.edit_message.call_args.kwargs["view"]
        self.assertEqual(page.children[-1].label, "뒤로")
        await page.children[-1].callback(interaction)
        self.assertIs(interaction.response.edit_message.call_args.kwargs["view"], view)
        await HistoryView(interaction, self.service).show(interaction)
        interaction.response.send_message.assert_not_awaited()

    async def test_guild_context_registration_skips_unmanaged_commands(self):
        tree = NS(get_commands=Mock(return_value=[]), add_command=Mock(), sync=AsyncMock(),
                  fetch_commands=AsyncMock(return_value=[NS(application_id=99, name="other", type=discord.AppCommandType.user)]))
        bot = NS(application_id=99, user=NS(id=99), tree=tree, get_guild=lambda _: self.guild)
        await register_context_menus(bot, "100", "auto")
        tree.sync.assert_not_awaited()
        tree.fetch_commands.return_value = []
        await register_context_menus(bot, "100", "auto")
        tree.sync.assert_awaited_once_with(guild=self.guild)
        self.assertEqual(tree.add_command.call_count, 3)
        for call in tree.add_command.call_args_list:
            self.assertEqual(call.args[0].default_permissions.value, 0)

    async def test_edits_require_consent_private_destination_and_actual_change(self):
        self.assertEqual(approved_edits("", set()), {})
        self.assertEqual(approved_edits("100:200:300", {300}), {})
        records = EditRecords(approved_edits("100:200:300", set()), self.store)
        dest = NS(id=300, send=AsyncMock(return_value=NS(id=77)))
        self.guild.get_channel = {200:self.channel, 300:dest}.get
        now = datetime.now(timezone.utc)
        author = NS(id=20, bot=False)
        message = NS(id=55, edited_at=now, channel=self.channel, author=author, guild=self.guild,
                     content="SECRET", webhook_id=None)
        before = NS(id=55, edited_at=None, channel=self.channel, author=author, content="SECRET")
        payload = NS(data={"content":"SECRET", "edited_timestamp":now.isoformat()},
                     guild_id=100, channel_id=200, message_id=55, cached_message=before, message=message)
        with patch("edit_records.private_destination_reason", return_value="destination_public") as private, \
             patch("edit_records.evaluate_public_destination", return_value=NS(allowed=True)):
            await records.raw(self.guild, payload)
            before.content = "BEFORE"
            await records.raw(self.guild, payload)
            dest.send.assert_not_awaited()
            private.return_value = None
            await records.raw(self.guild, payload)
            await records.raw(self.guild, payload)
            dest.send.assert_awaited_once()
            self.assertEqual(dest.send.call_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
            self.assertNotIn(b"SECRET", self.path.read_bytes())

    async def test_changed_then_denied_again_does_not_restore_stale_value(self):
        await self.store.remember_lock(100, 200, True)
        await self.store.activate_lock(100, 200)
        self.channel.overwrites_for.return_value.send_messages = False
        after = context()[0].channel
        after.overwrites_for.return_value.send_messages = None
        await self.service.observe_channel_change(self.channel, after)
        request = await self.service.prepare(self.interaction, "restore")
        with self.assertRaises(AdminActionError) as error:
            await self.service.execute(self.interaction, request)
        self.assertEqual(error.exception.code, "restore_conflict")
        self.channel.set_permissions.assert_not_awaited()

    async def test_protected_member_and_missing_permissions_hide_actions(self):
        await send_member_actions(self.interaction, 10, self.service)
        view = self.interaction.response.send_message.call_args.kwargs["view"]
        self.assertEqual([item.label for item in view.children], ["관리 내역"])
        self.guild.me.guild_permissions.ban_members = False
        await send_member_actions(self.interaction, 20, self.service)
        view = self.interaction.response.send_message.call_args.kwargs["view"]
        labels = [item.label for item in view.children]
        self.assertIn("경고", labels)
        self.assertNotIn("서버 차단", labels)
        self.assertNotIn("채팅 금지 해제", labels)

    async def test_revoked_edits_hidden_before_paging_and_restricted_cards_not_indexed(self):
        await self.store.record(100, "edit/55", "edit", "success", channel=200, destination=300, target=20)
        self.assertEqual(await self.store.history(100, [200, 300]), [])
        self.assertEqual(len(await self.store.history(100, [200, 300], edit_routes=[(200, 300)])), 1)
        self.assertEqual(await self.store.history(100, [200, 300], edit_routes=[(200, 301)]), [])
        self.assertFalse(await self.store.deletion(snapshot(), "sent_restricted", 300, 77, datetime.now(timezone.utc)))

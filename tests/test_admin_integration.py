"""Exercise real main adapters without a token, gateway or production state."""
import ast
import datetime
import logging
import os
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
import bot_ui


def adapters():
    source = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8"))
    names = {"_admin_action_service", "_plain_admin_message_hint"}
    nodes = [node for node in source.body if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
    namespace = {
        "discord": discord, "datetime": datetime, "logging": logging, "os": os, "time": time,
        "log_admin_access": bot_ui.log_admin_access,
        "_interaction_send": AsyncMock(), "send_active_rules_response": AsyncMock(),
        "_interaction_defer": AsyncMock(),
        "active_bad_roots": lambda: ("rule",), "find_badroot": lambda value: None,
        "handle_admin_action": AsyncMock(return_value=True),
        "XP_DATA_FILE": Path(__file__),
        "bot": SimpleNamespace(tree=SimpleNamespace(get_commands=lambda: [1] * 5)),
        "_slash_registration_state": SimpleNamespace(synced=False),
        "DELETION_AUDIT": SimpleNamespace(include_content=True, refresh_diagnostics=AsyncMock(return_value={
            "reason": "ready", "eligible_source_count": 3, "excluded_source_count": 2,
            "destination_ids": (1064823080100306995,), "destination_count": 1,
            "sent_full": 8, "sent_metadata_only": 2,
            "sent_restricted": 3, "failed": 1, "skipped": 4, "dropped": 0,
            "last_full": datetime.datetime(2026, 10, 22, tzinfo=datetime.timezone.utc)})),
        "EDIT_MODERATION": SimpleNamespace(status_text=lambda _guild: "검열 상태: 72시간 / 96시간"),
        "_slash_visibility_audit": SimpleNamespace(status_text=lambda: "전역 게시 진단"),
        "_admin_text_hint_cooldowns": {},
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "main.py", "exec"), namespace)
    return namespace


def target(user_id=491239880005910538):
    return SimpleNamespace(user=SimpleNamespace(id=user_id), guild=SimpleNamespace(id=8, owner_id=77))


class AdminAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = patch.dict(os.environ, {
            "SPECIAL_ADMIN_USER_ID": "855749166764654653",
            "SPECIAL_ADMIN_USER_IDS": "855749166764654653,491239880005910538",
            "SPECIAL_ADMIN_GUILD_IDS": "",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    async def test_actual_service_adapters_reject_unknown_dm_and_scoped_admin(self):
        for interaction in (target(12), SimpleNamespace(user=target().user, guild=None)):
            ns = adapters()
            await ns["_admin_action_service"](interaction, "admin:members")
            ns["handle_admin_action"].assert_not_awaited()
            ns["_interaction_send"].assert_awaited_once()
        ns = adapters()
        with patch.dict(os.environ, {"SPECIAL_ADMIN_GUILD_IDS": "9"}):
            await ns["_admin_action_service"](target(), "admin:members")
        ns["handle_admin_action"].assert_not_awaited()

    async def test_both_ids_and_owner_route_to_real_tools(self):
        for user_id in (855749166764654653, 491239880005910538, 77):
            ns = adapters()
            await ns["_admin_action_service"](target(user_id), "admin:settings")
            ns["handle_admin_action"].assert_awaited_once()
            text = ns["handle_admin_action"].call_args.kwargs["status_text"]
            self.assertIn("등록 확인 필요", text)
            self.assertIn("삭제 기록 3개 채널 → <#1064823080100306995>", text)
            self.assertIn("재시작 후 13건 중 원문 포함 8건", text)
            self.assertIn("마지막 전송 <t:", text)
            self.assertIn("⚠️ 전송 실패 1건", text)
            self.assertNotIn("누락", text)
            self.assertNotIn("테스트", text)
            self.assertLessEqual(len(text.splitlines()), 5)

    async def test_quiet_status_and_permission_hint(self):
        ns = adapters()
        ns["_slash_registration_state"].synced = True
        status = ns["DELETION_AUDIT"].refresh_diagnostics.return_value
        status.update(sent_full=0, sent_metadata_only=0, sent_restricted=0, failed=0, last_full=None)
        await ns["_admin_action_service"](target(), "admin:settings")
        text = ns["handle_admin_action"].await_args.kwargs["status_text"]
        self.assertEqual(len(text.splitlines()), 3)
        self.assertNotIn("0건", text)
        self.assertNotIn("등록 확인 필요", text)
        status.update(reason="destination_bot_embed_links")
        await ns["_admin_action_service"](target(), "admin:settings")
        text = ns["handle_admin_action"].await_args.kwargs["status_text"]
        self.assertIn("<#1064823080100306995> · 봇에 링크 첨부 권한이 필요해요.", text)
        self.assertNotIn("destination_bot", text)

    async def test_member_tools_do_not_wait_for_deletion_rest_diagnostics(self):
        ns = adapters()
        await ns["_admin_action_service"](target(), "admin:members")
        ns["handle_admin_action"].assert_awaited_once_with(target(), "admin:members")
        ns["DELETION_AUDIT"].refresh_diagnostics.assert_not_awaited()

    async def test_rules_and_edit_status_are_private_read_only_routes(self):
        ns = adapters()
        await ns["_admin_action_service"](target(), "admin:rules")
        ns["send_active_rules_response"].assert_awaited_once_with(target(), ("rule",))
        await ns["_admin_action_service"](target(), "admin:edit-status")
        self.assertIn("72시간 / 96시간", ns["_interaction_send"].call_args.args[1])
        ns["DELETION_AUDIT"].refresh_diagnostics.assert_not_awaited()
        ns["handle_admin_action"].assert_not_awaited()
        for action in ("admin:edit-status", "admin:rules", "admin:settings"):
            denied = adapters()
            await denied["_admin_action_service"](target(12), action)
            denied["send_active_rules_response"].assert_not_awaited()
            denied["_interaction_defer"].assert_not_awaited()
            denied["handle_admin_action"].assert_not_awaited()


class PlainAdminHintTests(unittest.IsolatedAsyncioTestCase):
    def message(self, content="/관리", user_id=42, guild_id=8):
        return SimpleNamespace(content=content, author=SimpleNamespace(id=user_id, bot=False),
                               guild=SimpleNamespace(id=guild_id), channel=SimpleNamespace(send=AsyncMock()))

    async def test_literal_text_only_hints_once_and_never_opens_tools(self):
        ns, message = adapters(), self.message()
        self.assertTrue(await ns["_plain_admin_message_hint"](message))
        self.assertTrue(await ns["_plain_admin_message_hint"](message))
        message.channel.send.assert_awaited_once()
        ns["handle_admin_action"].assert_not_awaited()
        self.assertEqual(message.channel.send.call_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertFalse(await ns["_plain_admin_message_hint"](self.message("/관리 이야기")))

    async def test_all_five_literal_commands_offer_diagnostics_without_execution(self):
        for name in ("시작", "질문", "그림", "내정보", "관리"):
            ns, target_message = adapters(), self.message(f"/{name}")
            self.assertTrue(await ns["_plain_admin_message_hint"](target_message))
            text = target_message.channel.send.call_args.args[0]
            self.assertIn(f"`/{name}`", text)
            self.assertIn("!명령진단", text)
            ns["handle_admin_action"].assert_not_awaited()
        for text in ("/foreign", "/질문 질문내용", "/관리 이야기"):
            ns, target_message = adapters(), self.message(text)
            self.assertFalse(await ns["_plain_admin_message_hint"](target_message))
            target_message.channel.send.assert_not_awaited()

    async def test_failure_can_retry_and_members_are_independent(self):
        ns, message = adapters(), self.message()
        message.channel.send.side_effect = [PermissionError("private data"), None]
        with self.assertLogs(level="WARNING") as captured:
            await ns["_plain_admin_message_hint"](message)
        self.assertNotIn("private data", "\n".join(captured.output))
        await ns["_plain_admin_message_hint"](message)
        self.assertEqual(message.channel.send.await_count, 2)
        other = self.message(user_id=43)
        await ns["_plain_admin_message_hint"](other)
        other.channel.send.assert_awaited_once()

    async def test_bot_and_dm_have_no_hint(self):
        for mode in ("bot", "dm"):
            ns, message = adapters(), self.message()
            if mode == "bot":
                message.author.bot = True
            else:
                message.guild = None
            self.assertFalse(await ns["_plain_admin_message_hint"](message))
            message.channel.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

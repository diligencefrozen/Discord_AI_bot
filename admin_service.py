"""Private Discord moderation tools with a second, authoritative service boundary.

Discord retains timeout/nickname/ban/slowmode state. Confirmation nonces expire
on restart. The runtime stores limited metadata in SQLite. No message body,
nickname, free-form reason, token or API exception is written to the audit trail.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
import os
import secrets
import re
from time import monotonic
from typing import Any

import discord

from bot_ui import (
    UNAUTHORIZED_ADMIN_MESSAGE, admin_screen, remember_panel, _ephemeral, _no_mentions, _parse_snowflake,
    admin_authorization_reason, configured_special_admin_ids, log_admin_access,
)

TIMEOUT_MINUTES = (1, 5, 10, 60, 1440, 10080, 40320)
ACTION_LABELS = {
    "timeout": "채팅 금지", "untimeout": "채팅 금지 해제", "nickname": "닉네임 변경",
    "reset_nickname": "닉네임 초기화", "ban": "서버 차단", "unban": "차단 해제",
    "kick": "추방", "cleanup": "최근 메시지 정리", "slowmode": "채널 슬로우모드",
    "lock": "채팅 막기", "unlock": "기본 권한 적용", "restore": "이전 채팅 권한 복원", "warn": "경고",
}
CHANNEL_AUDIT_ACTIONS = {"channel_create", "channel_update", "channel_delete", "overwrite_create",
                         "overwrite_update", "overwrite_delete", "slowmode"}
DIRECT_ACTIONS = CHANNEL_AUDIT_ACTIONS | {"kick", "ban", "unban", "nickname_change", "timeout_change",
    "member_role_update", "role_create", "role_update", "role_delete"}
DIRECT_LABELS = {"channel_create":"채널 생성", "channel_update":"채널 변경", "channel_delete":"채널 삭제",
    "overwrite_create":"채널 권한 추가", "overwrite_update":"채널 권한 변경", "overwrite_delete":"채널 권한 삭제",
    "nickname_change":"닉네임 변경", "timeout_change":"채팅 금지 변경", "member_role_update":"멤버 역할 변경",
    "role_create":"역할 생성", "role_update":"역할 변경", "role_delete":"역할 삭제", "delete":"메시지 삭제", "edit":"메시지 수정"}
PERMISSIONS = {
    "timeout": "moderate_members", "untimeout": "moderate_members",
    "nickname": "manage_nicknames", "reset_nickname": "manage_nicknames",
    "ban": "ban_members", "unban": "ban_members", "kick": "kick_members",
    "cleanup": "manage_messages", "slowmode": "manage_channels",
    "lock": "manage_roles", "unlock": "manage_roles", "restore": "manage_roles", "warn": None,
}


class AdminActionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code, self.message = code, message


def _api_error(error: Exception) -> AdminActionError:
    if isinstance(error, discord.Forbidden):
        return AdminActionError("discord_forbidden", "Discord에서 작업을 거부했습니다. 봇 권한과 역할 순서를 확인해 주세요.")
    if isinstance(error, discord.NotFound):
        return AdminActionError("target_missing", "대상이 사라졌거나 이미 처리되었습니다. 대상을 다시 선택해 주세요.")
    if isinstance(error, discord.HTTPException):
        return AdminActionError("discord_http_error", "Discord 요청에 실패했습니다. 잠시 후 새 확인 화면에서 다시 시도해 주세요.")
    return AdminActionError("internal_error", "관리 작업을 처리하지 못했습니다. 잠시 후 다시 시도해 주세요.")


def _safe_text(value: Any) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))


async def _defer(interaction: Any) -> None:
    response = interaction.response
    if not response.is_done() and hasattr(response, "defer"):
        await response.defer(ephemeral=True, thinking=not bool(getattr(interaction, "message", None)))


async def _guard(interaction: Any, actor_id: int | None = None, guild_id: int | None = None,
                 channel_id: int | None = None) -> bool:
    denied = log_admin_access(interaction, source="component", event="admin_action") is not None
    denied = denied or (actor_id is not None and getattr(interaction.user, "id", None) != actor_id)
    denied = denied or (guild_id is not None and getattr(getattr(interaction, "guild", None), "id", None) != guild_id)
    denied = denied or (channel_id is not None and getattr(getattr(interaction, "channel", None), "id", None) != channel_id)
    if denied:
        await _ephemeral(interaction, UNAUTHORIZED_ADMIN_MESSAGE, allowed_mentions=_no_mentions())
    return not denied


@dataclass(frozen=True)
class AdminRequest:
    action: str
    actor_id: int
    guild_id: int
    channel_id: int | None
    target_id: int | None
    value: str | int | None
    reason: str
    nonce: str
    created: float
    before_value: str | bool | None = None

    @property
    def preview(self) -> str:
        target = f"사용자 ID `{self.target_id}`" if self.target_id else f"채널 ID `{self.channel_id}`"
        value = ""
        if self.action == "timeout":
            value = f"\n기한: {self.value}분"
        elif self.action in ("nickname", "reset_nickname"):
            value = (f"\n변경 전 닉네임: {_safe_text(self.before_value) if self.before_value else '설정 없음'}"
                     f"\n변경 후 닉네임: {_safe_text(self.value) if self.value else '기본 계정 표시명 사용'}")
        elif self.action == "cleanup":
            value = f"\n범위: 이 채널 최근 100개 중 대상의 메시지 최대 {self.value}개"
        elif self.action == "slowmode":
            value = f"\n변경 전: {self.before_value}초\n변경 후: {self.value}초 (0초는 해제)"
        elif self.action in ("lock", "unlock", "restore"):
            value = ("\n저장된 채팅 권한으로 되돌릴까요?" if self.action == "restore" else
                     "\n일반 멤버의 채팅을 막을까요? 별도 채팅 권한이 있는 역할은 계속 채팅할 수 있습니다."
                     if self.action == "lock" else "\n일반 멤버의 채팅에 서버 기본 권한을 적용할까요?")
        elif self.action == "warn":
            value = "\n이 서버에 경고 1회를 기록합니다. 자동 제재 없음."
        elif self.action == "ban":
            value = "\n기한: 영구 · 자동 해제 없음 · 기존 메시지는 보존"
        return (f"**{ACTION_LABELS[self.action]} 확인**\n대상: {target}{value}\n"
                f"사유: {_safe_text(self.reason)}\n\n2분 안에 실행해 주세요.")


class AdminService:
    """Resolve current guild state and revalidate at prepare AND commit."""

    def __init__(self, *, audit_limit: int = 200, delete_service: Any = None, warning_limit: int = 1000):
        self.audit: deque[dict[str, Any]] = deque(maxlen=audit_limit)
        self._pending: OrderedDict[str, AdminRequest] = OrderedDict()
        self._claim_lock = asyncio.Lock()
        self._warnings: OrderedDict[tuple[int, int], dict[str, Any]] = OrderedDict()
        self._warning_limit = max(1, warning_limit)
        # Production injects the shared deletion audit coordinator. Lightweight
        # standalone adapters may continue using Discord's individual purge.
        self.delete_service = delete_service
        self.forced_removal = None
        self.store = None
        self.edit_records = None
        self.changing = set()

    async def _member(self, guild: Any, member_id: int) -> Any:
        fetch = getattr(guild, "fetch_member", None)
        member = await fetch(member_id) if fetch else guild.get_member(member_id)
        if member is None or getattr(getattr(member, "guild", None), "id", None) != guild.id:
            raise AdminActionError("member_missing", "이 서버의 멤버를 선택해 주세요.")
        return member

    def _authorized(self, interaction: Any) -> None:
        reason = admin_authorization_reason(getattr(interaction, "user", None), getattr(interaction, "guild", None))
        if reason is not None:
            raise AdminActionError(reason, UNAUTHORIZED_ADMIN_MESSAGE)

    async def visible_current_channel(self, interaction: Any) -> Any:
        """Do not reveal or manage a channel the delegated actor cannot read."""
        self._authorized(interaction)
        guild, channel = interaction.guild, getattr(interaction, "channel", None)
        if (channel is None or getattr(getattr(channel, "guild", None), "id", None) != guild.id
                or not isinstance(channel, (discord.TextChannel, discord.Thread))):
            raise AdminActionError("unsupported_channel", "현재 서버의 텍스트 채널에서 실행해 주세요.")
        actor = await self._member(guild, interaction.user.id)
        if not self._has_permission(channel.permissions_for(actor), "view_channel"):
            raise AdminActionError("actor_channel_hidden", "직접 볼 수 있는 현재 채널에서만 실행할 수 있습니다.")
        return channel

    async def warning_text(self, interaction: Any, target_id: int) -> str:
        await self.member(interaction, target_id)
        if self.store:
            count = await self.store.warning_count(interaction.guild.id, target_id)
            if count is None:
                return "경고 기록을 불러오지 못했습니다."
            return f"경고 {count}회 · 최근 {self.store.days}일"
        entry = self._warnings.get((interaction.guild.id, target_id))
        lines = ["**⚠️ 이 서버 경고**", f"대상 ID `{target_id}` · 경고 {entry['count'] if entry else 0}회",
                 "인메모리 기록 · 봇 재시작 시 초기화 · 자동 제재 없음",
                 f"전체 서버 합계 최근 {self._warning_limit}명 보관 · 초과 시 오래된 대상 기록 삭제"]
        if entry:
            lines.append(f"최근 시각: {entry['at']} · 조치자 ID `{entry['actor_id']}`")
        return "\n".join(lines)

    async def member(self, interaction: Any, target_id: int) -> Any:
        self._authorized(interaction)
        try:
            return await self._member(interaction.guild, target_id)
        except AdminActionError:
            raise
        except Exception as error:
            raise _api_error(error) from None

    @staticmethod
    def _has_permission(permissions: Any, name: str) -> bool:
        return bool(getattr(permissions, "administrator", False) or getattr(permissions, name, False))

    async def _validate(self, interaction: Any, request: AdminRequest) -> tuple[Any, Any]:
        self._authorized(interaction)
        guild = interaction.guild
        if guild.id != request.guild_id or interaction.user.id != request.actor_id:
            raise AdminActionError("context_mismatch", UNAUTHORIZED_ADMIN_MESSAGE)
        if request.action not in PERMISSIONS:
            raise AdminActionError("invalid_action", "지원하지 않는 관리 작업입니다.")
        if not request.reason or len(request.reason) > 200:
            raise AdminActionError("invalid_reason", "사유는 1~200자로 입력해 주세요.")
        action = request.action
        if action == "timeout" and (type(request.value) is not int or request.value not in TIMEOUT_MINUTES):
            raise AdminActionError("invalid_duration", "타임아웃은 제공된 1분~28일 항목에서 선택해 주세요.")
        if action == "nickname" and (not isinstance(request.value, str) or not 1 <= len(request.value) <= 32):
            raise AdminActionError("invalid_nickname", "닉네임은 1~32자로 입력해 주세요.")
        if action == "cleanup" and (type(request.value) is not int or not 1 <= request.value <= 50):
            raise AdminActionError("invalid_count", "삭제 수는 1~50개로 입력해 주세요.")
        if action == "slowmode" and (type(request.value) is not int or not 0 <= request.value <= 21600):
            raise AdminActionError("invalid_slowmode", "슬로우모드는 0~21600초로 입력해 주세요.")

        actor = await self._member(guild, request.actor_id)
        bot_id = getattr(getattr(guild, "me", None), "id", None)
        if bot_id is None:
            raise AdminActionError("bot_member_missing", "봇의 서버 멤버 정보를 확인할 수 없습니다.")
        bot_member = await self._member(guild, bot_id)
        channel = getattr(interaction, "channel", None)
        if action in ("cleanup", "slowmode", "lock", "unlock", "restore"):
            if (channel is None or getattr(channel, "id", None) != request.channel_id
                    or getattr(getattr(channel, "guild", None), "id", None) != guild.id):
                raise AdminActionError("channel_mismatch", "원래 서버 채널에서 다시 실행해 주세요.")
            if action == "slowmode" and not isinstance(channel, (discord.TextChannel, discord.Thread)):
                raise AdminActionError("unsupported_channel", "텍스트 채널 또는 스레드에서 실행해 주세요.")
            if action in ("lock", "unlock", "restore") and not isinstance(channel, discord.TextChannel):
                raise AdminActionError("unsupported_channel", "일반 텍스트 채널에서만 채팅 권한을 바꿀 수 있습니다.")
            bot_permissions = channel.permissions_for(bot_member)
            actor_permissions = channel.permissions_for(actor)
            if not self._has_permission(actor_permissions, "view_channel"):
                raise AdminActionError("actor_channel_hidden", "직접 볼 수 있는 현재 채널에서만 실행할 수 있습니다.")
            if not self._has_permission(bot_permissions, "view_channel"):
                raise AdminActionError("bot_channel_hidden", "봇이 현재 채널을 볼 수 없습니다.")
        else:
            bot_permissions, actor_permissions = bot_member.guild_permissions, actor.guild_permissions
        permission = PERMISSIONS[action]
        if action == "slowmode" and isinstance(channel, discord.Thread):
            permission = "manage_threads"
        if permission is not None and not self._has_permission(bot_permissions, permission):
            raise AdminActionError("bot_permission_missing", "봇에 이 작업의 Discord 권한이 없습니다.")
        # Delegated ID administrators use the BOT's native capabilities. Keep
        # the hidden cleanup service's existing actor gate intact for reuse.
        if action == "cleanup" and request.actor_id != guild.owner_id and not self._has_permission(actor_permissions, permission):
            raise AdminActionError("actor_permission_missing", "도리봇 관리 인증 외에 이 작업의 Discord 권한도 필요합니다.")
        if action == "cleanup" and not all(self._has_permission(bot_permissions, name) for name in ("view_channel", "read_message_history")):
            raise AdminActionError("bot_history_permission_missing", "봇에 채널 보기와 메시지 기록 보기 권한이 필요합니다.")
        if action in ("slowmode", "lock", "unlock", "restore"):
            return None, channel
        protected = {request.actor_id, bot_id, guild.owner_id, *configured_special_admin_ids()}
        if request.target_id is None or request.target_id in protected:
            raise AdminActionError("protected_target", "본인·봇·서버 소유자·도리봇 파딱은 이 작업의 대상이 될 수 없습니다.")
        if action == "unban":
            await guild.fetch_ban(discord.Object(id=request.target_id))
            return discord.Object(id=request.target_id), channel
        target = await self._member(guild, request.target_id)
        if self._has_permission(target.guild_permissions, "administrator"):
            raise AdminActionError("protected_administrator", "Discord 관리자 권한을 가진 멤버는 보호 대상입니다.")
        try:
            bot_above = bot_member.top_role > target.top_role
        except (AttributeError, TypeError):
            bot_above = False
        try:
            actor_above = request.actor_id == guild.owner_id or actor.top_role > target.top_role
        except (AttributeError, TypeError):
            actor_above = False
        if not bot_above or (action == "cleanup" and not actor_above):
            raise AdminActionError("role_hierarchy", "봇의 역할 우위가 필요합니다. 메시지 정리는 실행자의 역할 우위도 필요합니다.")
        return target, channel

    async def prepare(self, interaction: Any, action: str, *, target_id: int | None = None,
                      value: str | int | None = None, reason: str = "운영 정책에 따른 조치") -> AdminRequest:
        self._authorized(interaction)
        request = AdminRequest(action, interaction.user.id, interaction.guild.id,
                               getattr(getattr(interaction, "channel", None), "id", None),
                               target_id, value, reason.strip(), secrets.token_hex(16), monotonic())
        try:
            target, channel = await self._validate(interaction, request)
            if action in ("nickname", "reset_nickname"):
                request = replace(request, before_value=getattr(target, "nick", None))
            elif action == "slowmode":
                request = replace(request, before_value=str(channel.slowmode_delay))
            elif action in ("lock", "unlock", "restore"):
                previous = channel.overwrites_for(interaction.guild.default_role).send_messages
                request = replace(request, before_value=previous)
        except AdminActionError:
            raise
        except Exception as error:
            raise _api_error(error) from None
        async with self._claim_lock:
            now = monotonic()
            self._pending = OrderedDict((key, item) for key, item in self._pending.items() if now - item.created <= 120)
            self._pending[request.nonce] = request
            while len(self._pending) > 1000:
                self._pending.popitem(last=False)
        return request

    async def _record(self, interaction: Any, request: AdminRequest, code: str) -> bool:
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "actor_id": request.actor_id,
                 "guild_id": request.guild_id, "target_id": request.target_id or request.channel_id,
                 "action": request.action, "result": code}
        saved = True
        if self.store:
            saved = await self.store.record(request.guild_id, "admin/" + request.nonce, request.action, code,
                target=request.target_id or request.channel_id, actor=request.actor_id,
                channel=request.channel_id if request.action in ("lock","unlock","restore","slowmode","cleanup") else None)

        if request.action == "warn" and code == "success" and not saved:
            return False
        self.audit.append(entry)
        logging.info("event=admin_execution guild_id=%s action=%s result=%s", request.guild_id, request.action, code)
        raw_id = os.getenv("MOD_LOG_CHANNEL_ID", "").strip()
        if not raw_id:
            return saved
        try:
            log_id = _parse_snowflake(raw_id)
            log_channel = interaction.guild.get_channel(log_id)
            if log_channel is not None:
                result = {"success": "완료", "partial_failure": "일부 실패"}.get(code, "실패")
                await log_channel.send(f"{ACTION_LABELS[request.action]} {result} · 담당 {request.actor_id} · 대상 {entry['target_id']}",
                                       allowed_mentions=_no_mentions())
        except Exception:
            logging.warning("event=admin_audit_delivery result=failed reason=log_channel_unavailable")

        return saved

    async def discord_action(self, entry):
        if not self.store:
            return
        action = entry.action.name
        if action == "member_update":
            changes = dict(entry.after)
            action = "timeout_change" if "timed_out_until" in changes else "nickname_change" if "nick" in changes else None
        elif action == "channel_update" and hasattr(entry.after, "slowmode_delay"):
            action = "slowmode"
        if action not in DIRECT_ACTIONS:
            return
        actor, target = entry.user_id, getattr(entry.target, "id", None)
        # Only this bot can originate its own API audit reason.
        if actor and actor == getattr(entry.guild.me, "id", None) and re.fullmatch(
                r"Doribot (?:timeout|untimeout|nickname|reset_nickname|ban|unban|kick|slowmode|lock|unlock|restore); actor=\d+",
                entry.reason or ""):
            return
        await self.store.record(entry.guild.id, f"audit/{entry.id}", action, "success", target=target,
            actor=actor, channel=target if action in CHANNEL_AUDIT_ACTIONS else None,
            at=int(entry.created_at.timestamp()))

    async def observe_channel_change(self, before, after):
        if not self.store or not isinstance(after, discord.TextChannel):
            return
        role = after.guild.default_role
        if (before.overwrites_for(role).send_messages is False
                and after.overwrites_for(role).send_messages is not False):
            # A later change back to deny must not resurrect an obsolete restore point.
            await self.store.forget_lock(after.guild.id, after.id)

    async def _channel_permission(self, guild, channel, request, reason):
        key = (guild.id, channel.id)
        if key in self.changing:
            raise AdminActionError("permission_busy", "이 채널의 권한을 변경하고 있습니다.")
        self.changing.add(key)
        try:
            if self.store:
                channel = await guild.fetch_channel(channel.id)
                if channel.id != request.channel_id or channel.guild.id != guild.id or not isinstance(channel, discord.TextChannel):
                    raise AdminActionError("channel_mismatch", "대상 채널을 다시 선택해 주세요.")
                actor = await self._member(guild, request.actor_id)
                if not self._has_permission(channel.permissions_for(actor), "view_channel"):
                    raise AdminActionError("actor_channel_hidden", "이 채널을 볼 수 없습니다.")
                if not self._has_permission(channel.permissions_for(guild.me), "manage_roles"):
                    raise AdminActionError("bot_permission_missing", "봇에 채널 권한을 변경할 권한이 없습니다.")
            current = channel.overwrites_for(guild.default_role)
            if current.send_messages is not request.before_value:
                raise AdminActionError("permission_changed", "채팅 권한이 변경됐습니다. 채널 상태를 다시 확인해 주세요.")
            value = False if request.action == "lock" else None
            reserved = False
            if self.store:
                rows = await self.store.lock_state(*key)
                if rows is None:
                    raise AdminActionError("storage_error", "권한 기록을 열 수 없습니다.")
                if request.action == "restore":
                    if not rows or not rows[0][1] or current.send_messages is not False:
                        raise AdminActionError("restore_conflict", "잠금 뒤 권한이 바뀌었거나 복원할 기록이 없습니다.")
                    value = rows[0][0]
                    value = None if value is None else bool(value)
                elif request.action == "lock":
                    if rows:
                        raise AdminActionError("lock_exists", "이 채널에는 이미 잠금 기록이 있습니다. 현재 권한을 확인해 주세요.")
                    reserved = await self.store.remember_lock(*key, current.send_messages)
                    if not reserved:
                        raise AdminActionError("storage_error", "이전 권한을 저장하지 못했습니다.")
            elif request.action == "restore":
                raise AdminActionError("no_lock", "복원할 기록이 없습니다.")
            overwrite = discord.PermissionOverwrite.from_pair(*current.pair())
            overwrite.send_messages = value
            try:
                await channel.set_permissions(guild.default_role, overwrite=overwrite, reason=reason)
            except Exception:
                if reserved:
                    await self.store.forget_lock(*key)
                raise
            if reserved:
                if not await self.store.activate_lock(*key):
                    raise AdminActionError("restore_unavailable", "채팅을 막았지만 복원 기록을 확정하지 못했습니다.")
            elif self.store:
                await self.store.forget_lock(*key)
        finally:
            self.changing.discard(key)

    async def execute(self, interaction: Any, request: AdminRequest) -> str:
        self._authorized(interaction)
        if interaction.guild.id != request.guild_id or interaction.user.id != request.actor_id:
            raise AdminActionError("context_mismatch", UNAUTHORIZED_ADMIN_MESSAGE)
        if request.channel_id != getattr(getattr(interaction, "channel", None), "id", None):
            raise AdminActionError("channel_mismatch", "처음 선택한 채널에서 실행해 주세요.")
        async with self._claim_lock:
            pending = self._pending.get(request.nonce)
            if pending is not request:
                raise AdminActionError("confirmation_used", "이미 처리되었거나 만료된 확인입니다. 새로 작업을 선택해 주세요.")
            self._pending.pop(request.nonce)
        try:
            if monotonic() - request.created > 120:
                raise AdminActionError("confirmation_expired", "확인 시간이 만료되었습니다. 새로 작업을 선택해 주세요.")
            target, channel = await self._validate(interaction, request)
            # Do not forward free-form reasons/nicknames to Discord's audit log.
            audit_reason = f"Doribot {request.action}; actor={request.actor_id}"
            action = request.action
            if action in ("timeout", "untimeout"):
                until = timedelta(minutes=request.value) if action == "timeout" else None
                await target.timeout(until, reason=audit_reason)
            elif action in ("nickname", "reset_nickname"):
                await target.edit(nick=request.value if action == "nickname" else None, reason=audit_reason)
            elif action == "ban":
                await interaction.guild.ban(target, reason=audit_reason, delete_message_seconds=0)
            elif action == "unban":
                await interaction.guild.unban(target, reason=audit_reason)
            elif action == "kick":
                await target.kick(reason=audit_reason)
            elif action == "cleanup":
                if self.delete_service is not None:
                    deleted_count, failed_count, matched_count = 0, 0, 0
                    async for message in channel.history(limit=100):
                        if getattr(message.author, "id", None) != request.target_id:
                            continue
                        matched_count += 1
                        if await self.delete_service(message, reason="admin_cleanup", requested_by_id=request.actor_id):
                            deleted_count += 1
                        else:
                            failed_count += 1
                        if matched_count >= request.value:
                            break
                    await self._record(interaction, request, "partial_failure" if failed_count else "success")
                    suffix = f" 실패/이미 삭제 {failed_count}개." if failed_count else ""
                    return f"최근 메시지 {deleted_count}개를 삭제했습니다.{suffix}"
                matched = 0

                def check(message: Any) -> bool:
                    nonlocal matched
                    if getattr(message.author, "id", None) == request.target_id and matched < request.value:
                        matched += 1
                        return True
                    return False

                # Individual deletion also supports messages older than 14 days.
                deleted = await channel.purge(limit=100, check=check, bulk=False, reason=audit_reason)
                await self._record(interaction, request, "success")
                return f"최근 메시지 {len(deleted)}개를 삭제했습니다."
            elif action == "slowmode":
                await channel.edit(slowmode_delay=request.value, reason=audit_reason)
            elif action in ("lock", "unlock", "restore"):
                await self._channel_permission(interaction.guild, channel, request, audit_reason)
            elif action == "warn":
                if self.store:
                    if not await self._record(interaction, request, "success"):
                        raise AdminActionError("storage_error", "경고를 저장하지 못했습니다.")
                    count = await self.store.warning_count(request.guild_id, request.target_id)
                    return f"경고를 기록했습니다. 현재 {count}회입니다." if count is not None else "경고를 기록했습니다."
                key = (request.guild_id, request.target_id)
                old = self._warnings.get(key)
                self._warnings[key] = {"count": (old["count"] if old else 0) + 1,
                                       "actor_id": request.actor_id,
                                       "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                self._warnings.move_to_end(key)
                while len(self._warnings) > self._warning_limit:
                    self._warnings.popitem(last=False)
                count = self._warnings[key]['count']
                await self._record(interaction, request, "success")
                return f"경고 {count}회 · 자동 제재 없음 · 봇 재시작 시 초기화"
            if action in ("kick", "ban") and self.forced_removal:
                self.forced_removal(request.guild_id, request.target_id)
            await self._record(interaction, request, "success")
            if action == "timeout":
                return f"채팅을 {request.value}분간 금지했습니다."
            return f"{ACTION_LABELS[action]} 완료"
        except Exception as error:
            safe = error if isinstance(error, AdminActionError) else _api_error(error)
            await self._record(interaction, request, safe.code)
            raise safe from None

    def recent_log_text(self, guild_id: int) -> str:
        entries = [entry for entry in self.audit if entry["guild_id"] == guild_id][-15:]
        lines = ["**📋 최근 관리 작업**", "최근 15건 · 인메모리 최대 200건 · 봇 재시작 시 초기화"]
        for entry in entries:
            lines.append(f"{entry['at']} · 관리자 `{entry['actor_id']}` · 대상 `{entry['target_id']}` · {ACTION_LABELS[entry['action']]} · {entry['result']}")
        while len("\n".join(lines)) > 1900 and len(lines) > 2:
            lines.pop(2)
        return "\n".join(lines) if entries else "\n".join(lines) + "\n아직 관리 작업이 없습니다."


ADMIN_SERVICE = AdminService()


class _BoundView(discord.ui.View):
    def __init__(self, interaction: Any, service: AdminService):
        super().__init__(timeout=120)
        self.actor_id, self.guild_id = interaction.user.id, interaction.guild.id
        self.channel_id = getattr(getattr(interaction, "channel", None), "id", None)
        self.service = service

    async def interaction_check(self, interaction: Any) -> bool:
        if await _guard(interaction, self.actor_id, self.guild_id, self.channel_id):
            remember_panel(interaction, self)
            return True
        return False

    async def on_error(self, interaction: Any, error: Exception, item: Any) -> None:
        safe = _api_error(error)
        logging.warning("event=admin_component result=failed reason=%s", safe.code)
        await _ephemeral(interaction, safe.message, allowed_mentions=_no_mentions())

    def button(self, label: str, custom_id: str, callback: Any, *, danger: bool = False) -> None:
        button = discord.ui.Button(label=label, custom_id=custom_id,
                                   style=discord.ButtonStyle.danger if danger else discord.ButtonStyle.secondary)
        button.callback = callback
        self.add_item(button)


class AdminConfirmView(_BoundView):
    def __init__(self, interaction: Any, service: AdminService, request: AdminRequest):
        super().__init__(interaction, service)
        self.request = request
        self.parent = getattr(interaction, "extras", {}).get("admin_parent")
        self.button("실행", "admin:confirm", self.confirm, danger=request.action in ("ban", "kick", "cleanup", "lock", "timeout"))
        self.button("취소", "admin:cancel", self.cancel)

    async def confirm(self, interaction: Any) -> None:
        if not await self.interaction_check(interaction):
            return
        await _defer(interaction)
        try:
            text = await self.service.execute(interaction, self.request)
        except AdminActionError as error:
            text = error.message
        for item in self.children:
            item.disabled = True
        if self.parent:
            interaction.extras["admin_parent"] = self.parent
        await admin_screen(interaction, text, allowed_mentions=_no_mentions())
        self.stop()

    async def cancel(self, interaction: Any) -> None:
        if not await self.interaction_check(interaction):
            return
        async with self.service._claim_lock:
            self.service._pending.pop(self.request.nonce, None)
        for item in self.children:
            item.disabled = True
        if self.parent:
            content, view = self.parent
            await interaction.response.edit_message(content=content, view=view, allowed_mentions=_no_mentions())
        else:
            await interaction.response.edit_message(content="취소했습니다.", view=None, allowed_mentions=_no_mentions())
        self.stop()


class AdminActionModal(discord.ui.Modal):
    def __init__(self, interaction: Any, service: AdminService, action: str,
                 *, target_id: int | None = None, value: int | None = None):
        super().__init__(title=ACTION_LABELS.get(action, "사용자 선택"), timeout=120)
        self.actor_id, self.guild_id = interaction.user.id, interaction.guild.id
        self.channel_id = getattr(getattr(interaction, "channel", None), "id", None)
        self.parent = getattr(interaction, "extras", {}).get("admin_parent")
        self.service, self.action, self.target_id, self.action_value = service, action, target_id, value
        self.value_input = None
        if action in ("select", "unban", "nickname", "cleanup", "slowmode"):
            labels = {"select": "이 서버의 사용자 ID", "unban": "차단 해제할 사용자 ID", "nickname": "변경할 닉네임 (1~32자)",
                      "cleanup": "삭제할 최대 개수 (1~50)", "slowmode": "슬로우모드 초 (0~21600, 0은 해제)"}
            self.value_input = discord.ui.TextInput(label=labels[action], max_length=32 if action == "nickname" else 20, required=True)
            self.add_item(self.value_input)
        self.reason_input = None
        if action != "select":
            self.reason_input = discord.ui.TextInput(label="조치 사유 (관리 확인에만 표시)", max_length=200,
                                                     default="운영 정책에 따른 조치", required=True)
            self.add_item(self.reason_input)

    async def on_submit(self, interaction: Any) -> None:
        if not await _guard(interaction, self.actor_id, self.guild_id, self.channel_id):
            return
        if self.parent:
            interaction.extras["admin_parent"] = self.parent
        await _defer(interaction)
        try:
            raw = str(self.value_input.value).strip() if self.value_input is not None else ""
            if self.action == "select":
                await send_member_actions(interaction, _parse_snowflake(raw), self.service)
                return
            target_id, value = self.target_id, self.action_value
            if self.action == "unban":
                target_id = _parse_snowflake(raw)
            elif self.action in ("cleanup", "slowmode"):
                if not raw.isascii() or not raw.isdecimal():
                    raise ValueError
                value = int(raw)
            elif self.action == "nickname":
                value = raw
            request = await self.service.prepare(interaction, self.action, target_id=target_id,
                                                 value=value, reason=str(self.reason_input.value))
            await admin_screen(interaction, request.preview, view=AdminConfirmView(interaction, self.service, request),
                             allowed_mentions=_no_mentions())
        except ValueError:
            await _ephemeral(interaction, "올바른 사용자 ID 또는 숫자를 입력해 주세요.")
        except AdminActionError as error:
            await _ephemeral(interaction, error.message, allowed_mentions=_no_mentions())

    async def on_error(self, interaction: Any, error: Exception) -> None:
        logging.warning("event=admin_modal result=failed reason=%s", _api_error(error).code)
        await _ephemeral(interaction, _api_error(error).message, allowed_mentions=_no_mentions())


def readable_channels(interaction):
    result = []
    for channel in interaction.guild.channels:
        permissions = channel.permissions_for(interaction.user)
        if permissions.view_channel and permissions.read_message_history:
            result.append(channel.id)
    return result


def visible_edit_routes(service, interaction):
    records = service.edit_records
    if not records:
        return []
    guild = interaction.guild
    readable = set(readable_channels(interaction))
    return [(source, dest) for (gid, source), dest in records.routes.items()
            if gid == guild.id and source in readable and dest in readable
            and records.destination(guild, source)]


def history_line(row):
    action = row["action"]
    label = ACTION_LABELS.get(action) or DIRECT_LABELS.get(action, "관리 조치")
    if action in ("delete", "edit"):
        label = "자동 검열" if row["kind"] == "bot_automated" else label
        url = f"https://discord.com/channels/{row['guild']}/{row['destination']}/{row['card']}"
        return f"<t:{row['at']}:f> · [{label}]({url}) · 작성자 {row['target'] or '확인 불가'}"
    result = "완료" if row["result"] == "success" else "일부 실패" if row["result"] == "partial_failure" else "실패"
    return f"<t:{row['at']}:f> · {label} {result} · 대상 {row['target'] or '미상'} · 담당 {row['actor'] or '미상'}"


class HistoryFilter(discord.ui.Modal):
    def __init__(self, page):
        super().__init__(title="관리 기록 검색", timeout=120)
        self.page = page
        self.target = discord.ui.TextInput(label="대상 ID", required=False, max_length=20)
        self.actor = discord.ui.TextInput(label="관리자 또는 실행자 ID", required=False, max_length=20)
        self.add_item(self.target)
        self.add_item(self.actor)

    async def on_submit(self, interaction):
        if not await self.page.interaction_check(interaction):
            return
        try:
            target, actor = (_parse_snowflake(field.value.strip()) if field.value.strip() else None
                             for field in (self.target, self.actor))
        except ValueError:
            await _ephemeral(interaction, "숫자로 된 ID를 입력해 주세요.")
            return
        self.page.target, self.page.actor, self.page.offset = target, actor, 0
        await self.page.show(interaction)


class HistoryView(_BoundView):
    def __init__(self, interaction, service, target=None):
        super().__init__(interaction, service)
        self.target, self.actor, self.group, self.offset = target, None, "all", 0
        self.groups = {"all": "전체", "admin": "관리자 조치", "delete": "메시지 삭제", "auto": "자동 검열"}
        if visible_edit_routes(service, interaction):
            self.groups["edit"] = "메시지 수정"
        select = discord.ui.Select(placeholder="기록 종류", custom_id="history:group",
            options=[discord.SelectOption(label=label, value=key) for key, label in self.groups.items()])
        select.callback = self.change
        self.add_item(select)
        self.button("대상·관리자 검색", "history:filter", self.search)
        self.button("이전", "history:prev", self.change)
        self.button("다음", "history:next", self.change)
        self.page_lock = asyncio.Lock()

    async def search(self, interaction):
        await interaction.response.send_modal(HistoryFilter(self))

    async def change(self, interaction):
        if not await self.interaction_check(interaction):
            return
        action = interaction.data["custom_id"]
        if action == "history:group":
            self.group = interaction.data["values"][0]
            self.offset = 0
        else:
            self.offset = max(0, self.offset + (8 if action == "history:next" else -8))
        await self.show(interaction)

    async def show(self, interaction):
        if not await _guard(interaction, self.actor_id, self.guild_id, self.channel_id):
            return
        await _defer(interaction)
        async with self.page_lock:
            rows = await self.service.store.history(self.guild_id, readable_channels(interaction),
                target=self.target, actor=self.actor, group=self.group, offset=self.offset,
                edit_routes=visible_edit_routes(self.service, interaction))
            if rows is None:
                await _ephemeral(interaction, "관리 기록을 불러오지 못했습니다.")
                return
            self.children[2].disabled = self.offset == 0
            self.children[3].disabled = len(rows) <= 8
            lines = [f"관리 기록 · {self.groups[self.group]} · {self.offset // 8 + 1}페이지"]
            if self.target or self.actor:
                lines.append(f"대상 {self.target or '전체'} · 담당 {self.actor or '전체'}")
            for row in rows[:8]:
                if row["action"] == "edit":
                    records = self.service.edit_records
                    destination = records.destination(interaction.guild, row["channel"]) if records else None
                    if not destination or destination.id != row["destination"]:
                        continue
                lines.append(history_line(row))
            if not rows:
                lines.append("조건에 맞는 기록이 없습니다.")
            await admin_screen(interaction, "\n".join(lines), view=self, allowed_mentions=_no_mentions())


class AdminMemberSelectView(_BoundView):
    def __init__(self, interaction: Any, service: AdminService):
        super().__init__(interaction, service)
        self.select = discord.ui.UserSelect(custom_id="admin:member-select", placeholder="서버 멤버를 선택하세요", max_values=1)
        self.select.callback = self.select_member
        self.add_item(self.select)
        self.button("사용자 ID로 선택", "admin:member-id", self.manual)
        self.button("차단 해제 · ID 입력", "admin:unban", self.unban)

    async def select_member(self, interaction: Any) -> None:
        if not await self.interaction_check(interaction):
            return
        data = getattr(interaction, "data", {}) or {}
        try:
            member_id = _parse_snowflake(str(data.get("values", [""])[0]))
        except (ValueError, IndexError):
            await _ephemeral(interaction, "서버 멤버를 다시 선택해 주세요.")
            return
        await _defer(interaction)
        await send_member_actions(interaction, member_id, self.service)

    async def manual(self, interaction: Any) -> None:
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, "select"))

    async def unban(self, interaction: Any) -> None:
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, "unban"))


class AdminMemberActionsView(_BoundView):
    def __init__(self, interaction: Any, service: AdminService, target_id: int):
        super().__init__(interaction, service)
        self.target_id = target_id
        self.previous_panel = getattr(interaction, "extras", {}).get("admin_parent")
        for action in ("warn", "timeout", "untimeout", "nickname", "reset_nickname", "kick", "ban"):
            self.button(ACTION_LABELS[action], "admin:member:" + action, self.select_action)
        if service.store:
            self.button("관리 내역", "admin:member-history", self.history)
        else:
            self.button("경고 조회", "admin:member-warnings", self.warnings)

    async def refresh_panel(self, interaction):
        await _defer(interaction)
        if self.previous_panel:
            interaction.extras["admin_parent"] = self.previous_panel
        await send_member_actions(interaction, self.target_id, self.service)

    async def history(self, interaction):
        if not await self.interaction_check(interaction):
            return
        await HistoryView(interaction, self.service, self.target_id).show(interaction)

    async def select_action(self, interaction: Any) -> None:
        if not await self.interaction_check(interaction):
            return
        values = (getattr(interaction, "data", {}) or {}).get("values", [])
        action = values[0] if values else interaction.data.get("custom_id", "").removeprefix("admin:member:")
        if action == "cleanup":
            # UI-only policy. Keep the service, validation, modal and legacy
            # branch below intact for an explicitly approved future UI patch.
            await _ephemeral(interaction, "메시지 정리는 현재 관리자 선택 메뉴에서 제공하지 않습니다.", allowed_mentions=_no_mentions())
            return
        if action == "timeout":
            await admin_screen(interaction, "채팅 금지 기간",
                             view=AdminTimeoutView(interaction, self.service, self.target_id))
        elif action in ("untimeout", "nickname", "reset_nickname", "ban", "kick", "cleanup", "warn"):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, action, target_id=self.target_id))
        else:
            await _ephemeral(interaction, "작업을 다시 선택해 주세요.")

    async def warnings(self, interaction: Any) -> None:
        if not await self.interaction_check(interaction):
            return
        await _defer(interaction)
        try:
            text = await self.service.warning_text(interaction, self.target_id)
            await admin_screen(interaction, text, allowed_mentions=_no_mentions())
        except AdminActionError as error:
            await _ephemeral(interaction, error.message, allowed_mentions=_no_mentions())


class AdminTimeoutView(_BoundView):
    def __init__(self, interaction: Any, service: AdminService, target_id: int):
        super().__init__(interaction, service)
        self.target_id = target_id
        select = discord.ui.Select(custom_id="admin:timeout-duration", placeholder="채팅 금지 기간",
                                   options=[discord.SelectOption(label=label, value=str(minutes)) for label, minutes in
                                            zip(("1분", "5분", "10분", "1시간", "1일", "7일", "28일"), TIMEOUT_MINUTES)])
        select.callback = self.select_duration
        self.add_item(select)

    async def select_duration(self, interaction: Any) -> None:
        if not await self.interaction_check(interaction):
            return
        values = (getattr(interaction, "data", {}) or {}).get("values", [])
        try:
            value = int(values[0])
            if value not in TIMEOUT_MINUTES:
                raise ValueError
        except (ValueError, IndexError, TypeError):
            await _ephemeral(interaction, "제공된 기간 중 하나를 선택해 주세요.")
            return
        await interaction.response.send_modal(AdminActionModal(interaction, self.service, "timeout", target_id=self.target_id, value=value))


class AdminChannelView(_BoundView):
    def __init__(self, interaction: Any, service: AdminService, *, saved=False):
        super().__init__(interaction, service)
        self.previous_panel = getattr(interaction, "extras", {}).get("admin_parent")
        self.button("슬로우모드 설정", "admin:slowmode", self.slowmode)
        if isinstance(interaction.channel, discord.TextChannel):
            if saved:
                self.button("이전 채팅 권한 복원", "admin:restore", self.restore)
            elif interaction.channel.overwrites_for(interaction.guild.default_role).send_messages is not False:
                self.button("채팅 막기", "admin:lock", self.lock)
            self.button("기본 권한 적용", "admin:unlock", self.unlock)

    async def interaction_check(self, interaction: Any) -> bool:
        if not await super().interaction_check(interaction):
            return False
        # A modal must be the first response. REST revalidation happens on submit and confirm.
        channel = interaction.channel
        if (isinstance(channel, (discord.TextChannel, discord.Thread))
                and channel.guild.id == self.guild_id and channel.permissions_for(interaction.user).view_channel):
            return True
        await _ephemeral(interaction, "현재 채널을 볼 수 없습니다.", allowed_mentions=_no_mentions())
        return False

    async def refresh_panel(self, interaction):
        if self.previous_panel:
            interaction.extras["admin_parent"] = self.previous_panel
        await handle_admin_action(interaction, "admin:channel")

    async def slowmode(self, interaction: Any) -> None:
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, "slowmode"))

    async def lock(self, interaction: Any) -> None:
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, "lock"))

    async def restore(self, interaction):
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, "restore"))

    async def unlock(self, interaction: Any) -> None:
        if await self.interaction_check(interaction):
            await interaction.response.send_modal(AdminActionModal(interaction, self.service, "unlock"))


async def send_member_actions(interaction: Any, target_id: int, service: AdminService = ADMIN_SERVICE) -> None:
    if not await _guard(interaction):
        return
    try:
        member = await service.member(interaction, target_id)
        until = getattr(member, "timed_out_until", None)
        timeout = discord.utils.format_dt(until, style="f") if until and until > datetime.now(timezone.utc) else "없음"
        display = _safe_text(getattr(member, "display_name", target_id))
        text = f"**{display}** · {target_id}\n채팅 금지: {timeout}"
        if service.store:
            text += "\n" + await service.warning_text(interaction, target_id)
            rows = await service.store.history(interaction.guild.id, readable_channels(interaction),
                                               target=target_id, group="admin")
            if rows:
                text += "\n최근 조치: " + history_line(rows[0])
        view = AdminMemberActionsView(interaction, service, target_id)
        if service.store:
            guild = interaction.guild
            protected = (target_id in {interaction.user.id, guild.me.id, guild.owner_id, *configured_special_admin_ids()}
                         or member.guild_permissions.administrator or not guild.me.top_role > member.top_role)
            for item in list(view.children):
                if not item.custom_id.startswith("admin:member:"):
                    continue
                action = item.custom_id.rsplit(":", 1)[1]
                permission = PERMISSIONS[action]
                if (protected or (permission and not service._has_permission(guild.me.guild_permissions, permission))
                        or (action == "untimeout" and timeout == "없음")
                        or (action == "reset_nickname" and not member.nick)):
                    view.remove_item(item)
            if protected:
                text += "\n보호 대상이거나 도리봇보다 역할이 높아 관리 내역만 볼 수 있습니다."
        await admin_screen(interaction, text, view=view, allowed_mentions=_no_mentions())
    except AdminActionError as error:
        if service.store and error.code in ("member_missing", "target_missing"):
            await HistoryView(interaction, service, target_id).show(interaction)
            return
        await _ephemeral(interaction, error.message, allowed_mentions=_no_mentions())


async def handle_admin_action(interaction: Any, action_id: str, *, status_text: str | None = None) -> bool:
    """Return whether a main.py admin route was handled; always reauthenticate."""
    if not await _guard(interaction):
        return True
    if action_id == "admin:members":
        await admin_screen(interaction, "**멤버 관리**\n이 서버 멤버를 선택하거나 사용자 ID를 입력하세요.",
                         view=AdminMemberSelectView(interaction, ADMIN_SERVICE), allowed_mentions=_no_mentions())
    elif action_id == "admin:channel":
        await _defer(interaction)
        try:
            await ADMIN_SERVICE.visible_current_channel(interaction)
        except AdminActionError as error:
            await _ephemeral(interaction, error.message, allowed_mentions=_no_mentions())
            return True
        channel = interaction.channel
        saved = await ADMIN_SERVICE.store.lock_state(interaction.guild.id, channel.id) if ADMIN_SERVICE.store else []
        delay = channel.slowmode_delay
        permissions = channel.permissions_for(interaction.guild.default_role)
        can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
        status = "가능" if can_send else "제한"
        await admin_screen(interaction, f"{channel.mention} 채널 관리\n슬로우모드: {str(delay) + '초' if delay else '꺼짐'}\n일반 멤버 채팅: {status}",
                         view=AdminChannelView(interaction, ADMIN_SERVICE, saved=bool(saved and saved[0][1])), allowed_mentions=_no_mentions())
    elif action_id == "admin:logs":
        if ADMIN_SERVICE.store:
            await HistoryView(interaction, ADMIN_SERVICE).show(interaction)
        else:
            await admin_screen(interaction, ADMIN_SERVICE.recent_log_text(interaction.guild.id), allowed_mentions=_no_mentions())
    elif action_id == "admin:settings" and status_text is not None:
        await admin_screen(interaction, status_text, allowed_mentions=_no_mentions())
    else:
        return False
    return True

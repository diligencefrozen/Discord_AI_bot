"""Prefix command handlers and single-replica monthly publishing lifecycle."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import re

import discord

from ai_providers import AIProviderError
from bot_ui import is_admin_authorized
from community_ai import (KST, NEWS_PROMPT, PROFILE_PROMPT, collect, digest, month, next_schedule,
                          parse_output, payload, public_channel, scheduled)
from community_ai_store import Unavailable
from community_ai_views import NO_PINGS, confirmation, issue_key, newspaper, profile_card

LOG = logging.getLogger(__name__)
SCOPE = {"신문": ("news",), "분석": ("profile",), "전체": ("news", "profile")}
MENTION = re.compile(r"<@!?(\d{1,20})>")
USAGE = "지정 채널에서 !분석 @회원처럼 실제 회원 한 명을 멘션해 주세요."
NEWS_HELP = "!신문 상태 · !신문 미리보기 [YYYY-MM] · !신문 발행 [YYYY-MM]"
CHANGED = "동의, 메시지 또는 채널 상태가 바뀌어 작업을 중단했어요."


def now():
    return datetime.now(KST)


def failure(error):
    if isinstance(error, Unavailable):
        return error.code, str(error)
    if isinstance(error, discord.Forbidden):
        return "forbidden", "Discord 접근 권한을 확인해 주세요."
    if isinstance(error, discord.NotFound):
        return "not_found", "회원, 채널 또는 메시지를 더 이상 확인할 수 없어요."
    if isinstance(error, TimeoutError):
        return "timeout", "조회 또는 전송 시간이 초과되었어요."
    if isinstance(error, discord.HTTPException):
        return "discord_http", "Discord 요청을 완료하지 못했어요."
    return "internal", "작업을 완료하지 못했어요. 운영자에게 알려 주세요."


async def reply(ctx, content=None, **kwargs):
    return await ctx.reply(content, mention_author=False, allowed_mentions=NO_PINGS, **kwargs)


@dataclass(eq=False)
class Job:
    guild: int
    channels: set
    key: tuple
    invalid: bool = False

    def check(self):
        if self.invalid:
            raise Unavailable("changed", CHANGED)


class CommunityAI:
    def __init__(self, bot, config, store, generate, metric, forbidden):
        self.bot = bot
        self.config = config
        self.store = store
        self.generate = generate
        self.metric = metric
        self.forbidden = forbidden
        self.jobs = set()
        self.generating = False
        self.history_slots = asyncio.Semaphore(2)
        self.news_lock = asyncio.Lock()
        self.scheduler = None
        self.retained = None

    def channels(self, guild, scope):
        cfg = self.config.guilds.get(getattr(guild, "id", None))
        if not cfg or not getattr(self.config, scope) or not (cfg.news if scope == "news" else cfg.profiles):
            raise Unavailable("disabled", "이 서버에서 해당 AI 기능을 사용할 수 없어요.")
        return cfg

    def routes(self, guild, cfg, actor, dest):
        if guild.unavailable or not self.bot.is_ready():
            raise Unavailable("guild_unavailable", "서버 연결을 확인한 후 다시 시도해 주세요.")
        channels = [public_channel(guild, i, actor, self.forbidden) for i in cfg.sources]
        out = public_channel(guild, dest, actor, self.forbidden, output=True) if dest is not None else None
        return channels, out

    async def history(self, channels, start, end, grants, target):
        async with asyncio.timeout(self.config.history_timeout), self.history_slots:
            return await collect(channels, start, end, grants, target, self.config)

    @contextmanager
    def job(self, guild, cfg, dest, key):
        if any(j.guild == guild.id and j.key == key for j in self.jobs):
            raise Unavailable("busy", "같은 요청을 처리 중이에요.")
        job = Job(guild.id, set(cfg.sources), key)
        if dest is not None:
            job.channels.add(dest)
        self.jobs.add(job)
        try:
            yield job
        finally:
            self.jobs.discard(job)

    def invalidate(self, guild=None, channel=None):
        for job in self.jobs:
            if (guild is None or job.guild == guild) and (channel is None or channel in job.channels):
                job.invalid = True

    async def validate(self, job, guild, cfg, actor, dest, grants, target, samples, *, verify):
        job.check()
        sources, _ = self.routes(guild, cfg, actor, dest)
        if verify:
            by_id = {channel.id: channel for channel in sources}
            async with asyncio.timeout(self.config.history_timeout), self.history_slots:
                for sample in samples:
                    job.check()
                    current = await by_id[sample.channel].fetch_message(sample.message)
                    if (current.author.id != sample.author or digest(current.content) != sample.revision
                            or current.id != sample.message):
                        raise Unavailable("changed", CHANGED)
        if target is not None:
            member = await guild.fetch_member(target)
            if member.bot or member.guild.id != guild.id:
                raise Unavailable("invalid_member", USAGE)
        if actor:
            actor = await guild.fetch_member(actor.id)
            if job.key[0] == "news":
                self.admin(actor, guild)
        # Repeat after the final await. Discord objects/consents may have changed during verification.
        _, out = self.routes(guild, cfg, actor, dest)
        current_grants = self.store.consents(guild.id, "profile" if target is not None else "news", target)
        if grants != current_grants:
            raise Unavailable("changed", CHANGED)
        job.check()
        return out

    async def summary(self, encoded, profile, actor):
        self.generating = True
        try:
            async with asyncio.timeout(self.config.generation_timeout):
                raw = await self.generate(encoded, system_prompt=PROFILE_PROMPT if profile else NEWS_PROMPT,
                                          max_tokens=800 if profile else 1200,
                                          requester_id=actor.id if actor else None)
            return parse_output(raw, profile)
        except (ValueError, RecursionError):
            self.metric("community_ai_invalid_response")
        except (AIProviderError, TimeoutError) as error:
            reason = getattr(error, "code", None)
            if reason not in {"authentication", "quota", "timeout", "model_unavailable", "network", "server",
                              "minute_limit", "user_cooldown", "daily_limit", "blocked", "configuration"}:
                reason = "timeout" if isinstance(error, TimeoutError) else "provider"
            LOG.info("event=community_ai_generation_failed reason=%s", reason)
            self.metric("community_ai_generation_failed")
        finally:
            self.generating = False
        return None

    def idle_ai(self):
        if self.generating:
            raise Unavailable("busy", "다른 AI 리포트를 생성 중이에요. 잠시 후 시도해 주세요.")

    def maintenance(self):
        today = now().date()
        if self.retained != today:
            self.store.retain(now().timestamp())
            self.retained = today

    async def profile(self, ctx, raw):
        guild, actor = ctx.guild, ctx.author
        cfg = self.channels(guild, "profile")
        dest = ctx.channel.id
        if dest not in cfg.profiles:
            raise Unavailable("wrong_channel", USAGE)
        channels, _ = self.routes(guild, cfg, actor, dest)
        end = now()
        match = MENTION.fullmatch(raw.strip())
        mentions = ctx.message.mentions
        if not match or len(mentions) != 1 or int(match[1]) != mentions[0].id or mentions[0].bot:
            self.store.gate(guild.id, [("lookup_request", actor.id, 60)], end.timestamp())
            raise Unavailable("invalid_mention", USAGE)
        target = mentions[0].id
        self.maintenance()
        with self.job(guild, cfg, dest, ("profile", target)) as job:
            self.store.gate(guild.id, [("lookup_request", actor.id, 60), ("lookup_target", target, 60),
                                       ("requester", actor.id, self.config.requester),
                                       ("target", target, self.config.target)], end.timestamp())
            grants = self.store.consents(guild.id, "profile", target)
            if target not in grants:
                raise Unavailable("consent_denied", "해당 회원이 직접 !AI동의 분석을 입력해 주세요. 봇을 재시작하면 다시 동의해야 해요.")
            member = await guild.fetch_member(target)
            if member.guild.id != guild.id or member.bot:
                raise Unavailable("invalid_member", USAGE)
            start = max(end - timedelta(days=self.config.days), datetime.fromtimestamp(grants[target], KST))
            async with ctx.typing():
                stats = await self.history(channels, start, end, grants, target)
                encoded, samples = payload(stats, f"{start:%Y-%m-%d}~{end:%Y-%m-%d}", True)
                await self.validate(job, guild, cfg, actor, dest, grants, target, samples, verify=False)
                if len(samples) < 8 or len(stats.days) < 2:
                    self.store.finish_lookup(guild.id, actor.id, target, now().timestamp())
                    self.metric("community_profile_insufficient")
                    await reply(ctx, f"아직 분석할 대화가 충분하지 않아요 (적격 메시지 {stats.total}개 / 활동일 {len(stats.days)}일).")
                    return
                self.idle_ai()
                self.store.daily_attempt(guild.id, now().date().isoformat(), now().timestamp(), self.config.daily)
                try:
                    ai = await self.summary(encoded, True, actor)
                    await self.validate(job, guild, cfg, actor, dest, grants, target, samples, verify=True)
                finally:
                    self.store.finish_lookup(guild.id, actor.id, target, now().timestamp())
                card = profile_card(member, start, end, stats, ai, len(samples), self.config.show_hours)
                sent = await reply(ctx, embed=card)
                try:
                    job.check()
                    self.store.record_post(guild.id, target, actor.id, dest, sent.id, now().timestamp(), bool(ai))
                except Exception:
                    await sent.delete()
                    raise
                self.metric("community_profile_success" if ai else "community_profile_stats_only")

    async def consent(self, ctx, raw, enable):
        guild = ctx.guild
        scopes = SCOPE.get(raw.strip())
        if not guild or not scopes:
            raise Unavailable("usage", "서버에서 !AI동의 또는 !AI철회 뒤에 분석, 신문, 전체 중 하나를 입력해 주세요.")
        if enable:
            cfg = self.config.guilds.get(guild.id)
            if not cfg:
                raise Unavailable("disabled", "설정된 기능 채널에서 동의해 주세요.")
            scopes = tuple(s for s in scopes if getattr(self.config, s)
                           and (cfg.profiles if s == "profile" else cfg.news))
            if not scopes or ("news" not in scopes and ctx.channel.id not in {*cfg.sources, *cfg.profiles}):
                raise Unavailable("disabled", "활성화된 기능의 지정 공개 채널에서 동의해 주세요.")
            public_channel(guild, ctx.channel.id, ctx.author, self.forbidden, output=True)
            selected = "·".join("회원 분석" if s == "profile" else "월간 신문" for s in scopes)
            notice = (f"**{selected} 참여 동의**\n동의 후 지정 공개 채널에 쓴 대화 일부를 가려 Google Gemini에 보냅니다. "
                      "개인정보가 모두 가려지지 않을 수 있어요. ")
            if "news" in scopes:
                notice += "지난달 이야기로 만든 도리일보는 이 서버의 모든 공개 대화방에 올라가요. "
            if "profile" in scopes:
                notice += f"최근 {self.config.days}일의 회원 카드는 다른 회원도 요청할 수 있고 지정 채널에 공개돼요. "
            notice += "봇을 재시작하면 동의가 풀려요. !AI철회 분석/신문/전체로 철회할 수 있어요. 60초 안에 확인해 주세요."
            if not await confirmation(ctx, notice):
                return
            public_channel(guild, ctx.channel.id, ctx.author, self.forbidden, output=True)
        self.store.consent(guild.id, ctx.author.id, scopes, now().timestamp(), enable)
        self.invalidate(guild.id)
        if enable:
            await reply(ctx, "참여에 동의했어요. 봇을 재시작하면 다시 동의해 주세요.")
            return
        remaining = 0
        if "profile" in scopes:
            for channel_id, message_id in self.store.posts(guild.id, ctx.author.id):
                try:
                    channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
                    if channel.guild.id != guild.id:
                        raise Unavailable("channel_access", CHANGED)
                    await channel.get_partial_message(message_id).delete()
                except discord.NotFound:
                    pass
                except (discord.HTTPException, TimeoutError, Unavailable):
                    remaining += 1
                    continue
                self.store.forget_post(guild.id, ctx.author.id, channel_id, message_id)
        await reply(ctx, f"철회했어요. 삭제를 확인하지 못한 최근 카드 {remaining}개. 남은 카드나 재시작 전 카드는 운영자에게 "
                    "삭제를 요청해 주세요. 이미 전송된 외부 요청과 캡처는 회수할 수 없어요.")

    @staticmethod
    def admin(actor, guild):
        if not guild or not is_admin_authorized(actor, guild):
            raise Unavailable("admin_only", "서버 소유자 또는 등록된 파딱만 신문을 운영할 수 있어요.")

    def news_destinations(self, guild, actor):
        """Keep Discord's channel order. Only configured sources are read for articles."""
        destinations = []
        for channel in guild.text_channels:
            try:
                public_channel(guild, channel.id, actor, self.forbidden, output=True)
            except Unavailable:
                continue
            destinations.append(channel.id)
        return tuple(destinations)

    async def existing_issue(self, channel, period):
        # Also recognize the footer used before the multi-channel rollout.
        keys = {issue_key(period), f"도리일보 · {period}"}
        async with asyncio.timeout(self.config.history_timeout), self.history_slots:
            async for message in channel.history(limit=200):
                if message.author.id != self.bot.user.id:
                    continue
                for embed in message.embeds:
                    if (embed.footer.text or "").split("\n")[-1] in keys:
                        return message.id
        return None

    async def prepare_issue(self, job, guild, cfg, actor, period, preview):
        start, end = month(now(), period)
        channels, _ = self.routes(guild, cfg, actor, None)
        grants = self.store.consents(guild.id, "news")
        stats = await self.history(channels, start, end, grants, None)
        encoded, samples = payload(stats, period, False)
        await self.validate(job, guild, cfg, actor, None, grants, None, samples, verify=False)
        ai, used = None, []
        voices = Counter(s.author for s in samples)
        if len(samples) >= 10 and max(voices.values()) <= len(samples) * 0.8:
            self.idle_ai()
            if preview or self.store.use_news_ai(guild.id, period):
                used = samples
                ai = await self.summary(encoded, False, actor)
        await self.validate(job, guild, cfg, actor, None, grants, None, used, verify=True)
        return newspaper(guild.name, period, stats, ai), grants, bool(ai)

    async def pending_channels(self, job, guild, actor, period):
        row = self.store.news(guild.id, period)
        pending = []
        for cid in row["destinations"]:
            job.check()
            if cid in row["messages"] or cid in row["uncertain"]:
                continue
            try:
                channel = public_channel(guild, cid, actor, self.forbidden, output=True)
                existing = await self.existing_issue(channel, period)
            except (Unavailable, discord.HTTPException, OSError):
                self.metric("community_news_channel_held")
                continue
            if existing is None:
                pending.append(cid)
            else:
                self.store.delivery(guild.id, period, cid, existing)
        job.check()
        return pending

    async def send_issue(self, job, guild, cfg, actor, period, pending, embed, grants):
        for cid in pending:
            job.check()
            if actor:
                self.admin(actor, guild)
            self.routes(guild, cfg, actor, None)
            if grants != self.store.consents(guild.id, "news"):
                raise Unavailable("changed", CHANGED)
            try:
                channel = public_channel(guild, cid, actor, self.forbidden, output=True)
                nonce = digest(f"{guild.id}:{period}:{cid}").hex()[:24]
                sent = await channel.send(embed=embed, allowed_mentions=NO_PINGS, nonce=nonce)
            except (Unavailable, discord.Forbidden, discord.NotFound):
                self.metric("community_news_channel_held")
                continue
            except (discord.HTTPException, OSError):
                # A timeout may have occurred after Discord accepted this copy.
                self.store.delivery(guild.id, period, cid, None)
                self.metric("community_news_channel_uncertain")
                continue
            if job.invalid:
                await sent.delete()
                job.check()
            self.store.delivery(guild.id, period, cid, sent.id)

    async def publish(self, guild, period, actor=None, preview=False, *, confirmed=None):
        cfg = self.channels(guild, "news")
        if actor:
            self.admin(actor, guild)
        with self.job(guild, cfg, None, ("news", period)) as job:
            async with self.news_lock:
                job.check()
                destinations = () if preview else self.news_destinations(guild, actor)
                if confirmed is not None and confirmed != destinations:
                    raise Unavailable("changed", "대화방 목록이 바뀌었어요. 다시 확인해 주세요.")
                self.store.reserve_news(guild.id, period, destinations, now().timestamp(),
                                        preview=preview, manual=actor is not None)
                if preview:
                    embed, _, _ = await self.prepare_issue(job, guild, cfg, actor, period, True)
                    sent = await actor.send(embed=embed, allowed_mentions=NO_PINGS)
                    if job.invalid:
                        await sent.delete()
                        job.check()
                    return
                state = "reserved"
                try:
                    self.routes(guild, cfg, actor, None)
                    if not destinations:
                        raise Unavailable("channel_send", "신문을 올릴 수 있는 공개 대화방이 없어요.")
                    pending = await self.pending_channels(job, guild, actor, period)
                    if pending:
                        embed, grants, has_ai = await self.prepare_issue(job, guild, cfg, actor, period, False)
                        self.store.transition(guild.id, period, state, "sending", now().timestamp())
                        state = "sending"
                        await self.send_issue(job, guild, cfg, actor, period, pending, embed, grants)
                except Exception as error:
                    self.store.transition(guild.id, period, state, "held", now().timestamp(), error=failure(error)[0])
                    raise
                row = self.store.news(guild.id, period)
                missing = set(destinations) - row["messages"].keys()
                if not missing:
                    status = "published"
                elif missing <= row["uncertain"]:
                    status = "uncertain"
                else:
                    status = "partial" if row["messages"] else "held"
                self.store.transition(guild.id, period, state, status, now().timestamp())
                if status != "published":
                    self.metric("community_news_" + status)
                elif pending:
                    self.metric("community_news_published")
                    if not has_ai:
                        self.metric("community_news_stats_only")
                elif actor:
                    raise Unavailable("duplicate", "이미 모든 대화방에 발행된 호예요.")
                return self.store.news(guild.id, period)

    @staticmethod
    def issue_status(row):
        labels = {"reserved": "준비 중", "sending": "배달 중", "published": "발행 완료",
                  "held": "발행 보류", "partial": "일부 발행", "uncertain": "전송 확인 필요"}
        targets = set(row["destinations"])
        count = len(targets.intersection(row["messages"]))
        label = labels[row["status"]]
        text = f"{issue_key(row['period'])} · {label}"
        if targets:
            text += f" · {count}/{len(targets)}곳"
        uncertain = len(targets & row["uncertain"])
        if uncertain and row["status"] != "uncertain":
            text += f" · 전송 확인 필요 {uncertain}곳"
        if row["status"] == "partial":
            text += f"\n미발행분은 !신문 발행 {row['period']} 명령으로 다시 보낼 수 있어요."
        return text

    async def news_command(self, ctx, raw):
        guild, actor = ctx.guild, ctx.author
        self.admin(actor, guild)
        args = raw.split()
        if not args:
            await reply(ctx, NEWS_HELP)
            return
        cfg = self.config.guilds.get(guild.id)
        if args == ["상태"] and not (cfg and cfg.news and self.config.news):
            await reply(ctx, "이 서버의 도리일보는 꺼져 있어요.")
            return
        cfg = self.channels(guild, "news")
        if args == ["상태"]:
            row = self.store.news(guild.id)
            status = self.issue_status(row) if row else "아직 발행 기록이 없어요."
            await reply(ctx, f"📰 도리일보 · 공개 대화방 {len(self.news_destinations(guild, actor))}곳\n"
                        f"다음 발행 {next_schedule(now(), self.config):%Y-%m-%d %H:%M} (한국 시간)\n"
                        f"{status}\n봇을 재시작하면 동의와 발행 기록이 초기화돼요.")
            return
        if len(args) > 2 or args[0] not in ("미리보기", "발행"):
            raise Unavailable("usage", NEWS_HELP)
        start, _ = month(now(), args[1] if len(args) == 2 else None)
        period = start.strftime("%Y-%m")
        self.routes(guild, cfg, actor, None)
        if args[0] == "미리보기":
            await self.publish(guild, period, await guild.fetch_member(actor.id), preview=True)
            await reply(ctx, "미리보기를 DM으로 보냈어요.")
            return
        row = self.store.news(guild.id, period)
        if row and row["status"] not in ("held", "partial"):
            raise Unavailable("duplicate", "이미 처리된 호예요. !신문 상태를 확인해 주세요.")
        destinations = self.news_destinations(guild, actor)
        if not destinations:
            raise Unavailable("channel_send", "신문을 올릴 수 있는 공개 대화방이 없어요.")
        if not await confirmation(ctx, f"{issue_key(period)}를 이 서버의 공개 대화방 {len(destinations)}곳에 "
                                  "차례로 올릴까요? 이미 올린 곳은 건너뛰어요. (60초)"):
            return
        result = await self.publish(guild, period, await guild.fetch_member(actor.id), confirmed=destinations)
        await reply(ctx, self.issue_status(result))

    async def tick(self):
        self.maintenance()
        if not self.config.news:
            return
        for gid, cfg in self.config.guilds.items():
            guild = self.bot.get_guild(gid)
            if not guild or not cfg.news:
                continue
            try:
                at = now()
                activated = self.store.activate(gid, at.timestamp())
                period = month(at)[0].strftime("%Y-%m")
                if scheduled(at, activated, self.config) and not self.store.news(gid, period):
                    await self.publish(guild, period)
            except Exception as error:
                LOG.warning("event=community_news_held reason=%s", failure(error)[0])
                self.metric("community_news_held")

    async def loop(self):
        while True:
            await self.bot.wait_until_ready()
            await self.tick()
            await asyncio.sleep(600)

    def start(self):
        if (self.config.news or self.config.profile) and self.config.guilds and (not self.scheduler or self.scheduler.done()):
            self.scheduler = asyncio.create_task(self.loop())

    async def close(self):
        self.invalidate()
        if self.scheduler:
            self.scheduler.cancel()
            with suppress(asyncio.CancelledError):
                await self.scheduler
            self.scheduler = None

    async def dispatch(self, ctx, handler, *args):
        try:
            await handler(ctx, *args)
        except Exception as error:
            code, message = failure(error)
            LOG.info("event=community_command_stopped reason=%s", code)
            self.metric({"consent_denied": "community_profile_consent_denied",
                         "quota_denied": "community_ai_quota_denied"}.get(code, "community_command_stopped"))
            await reply(ctx, message)


def register(bot, service):
    @bot.command(name="분석")
    async def profile(ctx, *, member=""):
        await service.dispatch(ctx, service.profile, member)

    @bot.command(name="신문")
    async def news(ctx, *, action=""):
        await service.dispatch(ctx, service.news_command, action)

    @bot.command(name="AI동의")
    async def consent(ctx, *, scope=""):
        await service.dispatch(ctx, service.consent, scope, True)

    @bot.command(name="AI철회")
    async def withdraw(ctx, *, scope=""):
        await service.dispatch(ctx, service.consent, scope, False)

    # Independent listeners keep the existing moderation/deletion event handlers intact.
    async def raw(event):
        if event.guild_id:
            service.invalidate(event.guild_id, event.channel_id)

    async def channel_change(*args):
        ch = args[-1]
        service.invalidate(ch.guild.id)

    async def disconnect():
        service.invalidate()

    async def guild_change(*args):
        service.invalidate(args[-1].id)

    for event in ("on_raw_message_edit", "on_raw_message_delete", "on_raw_bulk_message_delete"):
        bot.add_listener(raw, event)
    for event in ("on_guild_channel_update", "on_guild_channel_delete", "on_guild_role_update",
                  "on_guild_role_create", "on_guild_role_delete"):
        bot.add_listener(channel_change, event)
    for event in ("on_guild_update", "on_guild_remove", "on_guild_unavailable"):
        bot.add_listener(guild_change, event)
    bot.add_listener(disconnect, "on_disconnect")
